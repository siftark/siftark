"""Wave-1 comprehensive offline tests for Search, Vector Cache, and Embeddings fixes."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import sys
import types
from pathlib import Path

import pytest

from siftark.catalog import connect, init_db
from siftark.jobs import new_ulid
from siftark.policy.network import NetworkForbidden
from siftark.search import embedder_factory, embeddings, scope, vecindex
from siftark.search.embedding_process import EmbeddingProcess, EmbeddingWorkerError
from siftark.search.embeddings import EMBEDDING_DIM, EmbeddingCaps, FastembedProvider
from siftark.search.hybrid import DEFAULT_VEC_TOP_K, MAX_VECTOR_L2_DISTANCE, search_hybrid
from siftark.search.keyword import _snippet_from_clean, search_keyword
from siftark.search.retrieval import search_scoped
from siftark.search.scope import selected_capture_ids
from siftark.search.vecindex import index_all, query_vec_in_memory

DIM = EMBEDDING_DIM


def _unit_vec(*coords: float) -> list[float]:
    vec = [0.0] * DIM
    for idx, val in enumerate(coords):
        vec[idx] = val
    norm = sum(x * x for x in vec) ** 0.5
    return [x / norm for x in vec] if norm > 0 else vec


class _UnitProvider:
    def __init__(self, mapping: dict[str, list[float]], default_vec: list[float]) -> None:
        self._mapping = mapping
        self._default = default_vec

    def caps(self) -> EmbeddingCaps:
        return EmbeddingCaps("unit-test", "unit-v1", DIM)

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        return [self._mapping.get(t, self._default) for t in texts]


def _seed_doc(
    conn: sqlite3.Connection,
    rid: str,
    cid: str,
    texts: list[str],
    *,
    title: str | None = None,
    author: str | None = None,
    kind: str | None = None,
    coverage_mode: str = "full_text",
) -> list[str]:
    conn.execute(
        "INSERT INTO resources (resource_id, platform, native_id, part_id,"
        " content_type, title, author)"
        " VALUES (?, 'web', ?, NULL, 'article', ?, ?)",
        (rid, f"https://example.com/{rid}", title, author),
    )
    conn.execute(
        "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at,"
        " access_state, coverage_mode, dir)"
        " VALUES (?, ?, ?, '2026-10-04T00:00:00Z', 'public', ?, 'articles/x')",
        (cid, rid, f"https://example.com/{rid}", coverage_mode),
    )
    doc_ids: list[str] = []
    for idx, text in enumerate(texts):
        did = new_ulid()
        conn.execute(
            "INSERT INTO documents (doc_id, capture_id, ord, text, kind) VALUES (?, ?, ?, ?, ?)",
            (did, cid, idx, text, kind),
        )
        doc_ids.append(did)
    return doc_ids


# ---------------------------------------------------------------------------
# P0: Hybrid RRF exact metadata ranking, KNN cap, and gibberish distance cutoff
# ---------------------------------------------------------------------------


def test_p0_exact_metadata_ranks_top3_above_many_vector_hits(tmp_path: Path) -> None:
    conn = init_db(tmp_path / "catalog.sqlite")
    try:
        # 80 vector-relevant background docs that do NOT contain the metadata terms
        for i in range(80):
            _seed_doc(
                conn,
                f"resBG{i:04d}",
                f"capBG{i:04d}",
                [f"背景语义相似段落编号 {i}"],
                title=f"背景文章 {i}",
            )
        # Metadata-only resources for exact title, title_override, user_note, tag, author
        _seed_doc(
            conn, "resTITLE", "capTITLE", [], title="纸燕核心架构", coverage_mode="metadata_only"
        )
        _seed_doc(conn, "resUTITLE", "capUTITLE", [], title="原标题", coverage_mode="metadata_only")
        conn.execute(
            "INSERT INTO resource_user_state (resource_id, title_override)"
            " VALUES ('resUTITLE', '我的架构图')"
        )
        _seed_doc(conn, "resNOTE", "capNOTE", [], title="普通文", coverage_mode="metadata_only")
        conn.execute(
            "INSERT INTO user_notes (note_id, resource_id, kind, author, status, body)"
            " VALUES ('nExact', 'resNOTE', 'note', 'user', 'active', '架构复盘备忘')"
        )
        _seed_doc(conn, "resTAG", "capTAG", [], title="普通标签文", coverage_mode="metadata_only")
        conn.execute(
            "INSERT INTO user_notes (note_id, resource_id, kind, author, status, body)"
            " VALUES ('tExact', 'resTAG', 'tag', 'user', 'active', '架构设计')"
        )
        _seed_doc(
            conn,
            "resAUTHOR",
            "capAUTHOR",
            [],
            title="作者文",
            author="张架构师",
            coverage_mode="metadata_only",
        )
        conn.commit()

        near = _unit_vec(1.0)
        provider = _UnitProvider(mapping={}, default_vec=near)
        index_all(conn, provider)

        for query, expected_rid in (
            ("纸燕核心架构", "resTITLE"),
            ("我的架构图", "resUTITLE"),
            ("架构复盘备忘", "resNOTE"),
            ("架构设计", "resTAG"),
            ("张架构师", "resAUTHOR"),
        ):
            outcome = search_scoped(conn, query, limit=20, embedder=provider)
            top3 = [h.resource_id for h in outcome.hits[:3]]
            assert expected_rid in top3, f"{query} expected {expected_rid} in top-3, got {top3}"
            matched = next(h for h in outcome.hits if h.resource_id == expected_rid)
            assert matched.final_score > 0.0
            # Page-1 vector candidates capped cleanly (not 80 or 2000!)
            assert outcome.total <= DEFAULT_VEC_TOP_K + 5
    finally:
        conn.close()


def test_p0_gibberish_query_returns_empty_beyond_distance_threshold(tmp_path: Path) -> None:
    conn = init_db(tmp_path / "catalog.sqlite")
    try:
        for i in range(15):
            _seed_doc(
                conn,
                f"resG{i:03d}",
                f"capG{i:03d}",
                [f"正常中文技术文章第 {i} 篇"],
                title=f"文{i}",
            )
        conn.commit()

        doc_vec = _unit_vec(1.0, 0.0)
        gibberish_vec = _unit_vec(0.0, 1.0)  # L2 = sqrt(2) ≈ 1.414 > MAX_VECTOR_L2_DISTANCE
        assert MAX_VECTOR_L2_DISTANCE < (2.0**0.5)
        provider = _UnitProvider({"zxqwkjhgf": gibberish_vec}, default_vec=doc_vec)
        index_all(conn, provider)

        outcome = search_scoped(conn, "zxqwkjhgf", limit=20, embedder=provider)
        assert outcome.hits == ()
        assert outcome.total == 0
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# P1: Post-slice redaction, CJK multi-word / unspaced / emoji / date skip / kind
# ---------------------------------------------------------------------------


def test_p1_snippet_from_clean_resanitizes_sliced_window() -> None:
    # Simulate a credential pattern exposed right at the sliced window boundary.
    prefix = "x" * 70
    # When sliced around "anchor", the window still contains a token assignment.
    raw = prefix + "anchor context api_key=sk-1234567890abcdef1234567890 tail"
    snippet = _snippet_from_clean(raw, ["anchor"])
    assert "sk-1234567890abcdef1234567890" not in snippet
    assert "<redacted>" in snippet


def test_p1_cjk_multiword_unspaced_emoji_metadata_date_skip_and_doc_kind(tmp_path: Path) -> None:
    conn = init_db(tmp_path / "catalog.sqlite")
    try:
        _seed_doc(
            conn,
            "resCJK1",
            "capCJK1",
            ["系统架构与软件设计实践指南"],
            title="主标题",
            kind="heading",
        )
        _seed_doc(
            conn,
            "resCJK2",
            "capCJK2",
            ["只有架构没有另一个词"],
            title="干扰项",
            kind="paragraph",
        )
        _seed_doc(
            conn,
            "resCJK3",
            "capCJK3",
            ["纸燕是一款支持离线本地语义搜索的工具"],
            title="纸燕说明",
            kind="transcript",
        )
        _seed_doc(
            conn,
            "resCJK4",
            "capCJK4",
            ["纸燕的个人知识库支持全文检索能力"],
            title="知识库说明",
            kind="paragraph",
        )
        _seed_doc(
            conn,
            "resEMOJI",
            "capEMOJI",
            ["发布火箭 🚀 里程碑"],
            title="发布",
            kind="paragraph",
        )
        # Metadata-only multi-token AND tests
        _seed_doc(
            conn,
            "resMTITLE",
            "capMTITLE",
            [],
            title="前端架构与交互设计",
            coverage_mode="metadata_only",
        )
        _seed_doc(conn, "resMNOTE", "capMNOTE", [], title="空", coverage_mode="metadata_only")
        conn.execute(
            "INSERT INTO user_notes (note_id, resource_id, kind, author, status, body)"
            " VALUES ('nMulti', 'resMNOTE', 'note', 'user', 'active', '深入分析后端架构和模块设计')"
        )
        _seed_doc(conn, "resMUTITLE", "capMUTITLE", [], title="空2", coverage_mode="metadata_only")
        conn.execute(
            "INSERT INTO resource_user_state (resource_id, title_override)"
            " VALUES ('resMUTITLE', '云端架构与存储设计')"
        )
        conn.commit()

        # 1. Multi-word short CJK splits tokens for AND-LIKE (body + metadata channels)
        res_multi = search_keyword(conn, "架构 设计")
        rids = {h.resource_id for h in res_multi.hits}
        assert "resCJK1" in rids
        assert "resCJK2" not in rids
        assert {"resMTITLE", "resMNOTE", "resMUTITLE"} <= rids

        # 2. Unspaced CJK len >= 5 fallback (even 6-char and odd 7-char with 3-char word boundary)
        res_unspaced6 = search_keyword(conn, "纸燕本地搜索")
        assert [h.resource_id for h in res_unspaced6.hits] == ["resCJK3"]
        assert res_unspaced6.hits[0].kind == "transcript"

        res_unspaced7 = search_keyword(conn, "纸燕知识库检索")
        assert [h.resource_id for h in res_unspaced7.hits] == ["resCJK4"]

        # Quoted phrase stays strictly exact (no unspaced fallback loosening)
        assert search_keyword(conn, '"纸燕本地搜索"').total == 0

        # 3. KeywordHit carries d.kind (body + vector_supplement)
        h_cjk1 = next(h for h in res_multi.hits if h.resource_id == "resCJK1")
        assert h_cjk1.kind == "heading"

        # 4. Emoji-only stays alive in hybrid search (not discarded by isalnum)
        provider = _UnitProvider({}, default_vec=_unit_vec(1.0))
        index_all(conn, provider)
        emoji_hyb = search_hybrid(conn, "🚀", embedder=provider)
        assert any(h.resource_id == "resEMOJI" for h in emoji_hyb.hits)
        vec_hit = next((h for h in emoji_hyb.hits if h.channel == "vector"), None)
        if vec_hit is not None:
            assert vec_hit.kind in ("heading", "paragraph", "transcript")

        # 5. _DATE_SQL skipped when query has zero digits
        executed_sql: list[str] = []
        conn.set_trace_callback(executed_sql.append)
        try:
            search_keyword(conn, "系统架构")
        finally:
            conn.set_trace_callback(None)
        assert not any("c.published_at LIKE" in sql for sql in executed_sql)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# P1: Zero-thrash cache invalidation for vecindex & scope
# ---------------------------------------------------------------------------


def test_p1_zero_thrash_vecindex_and_scope_cache_on_unrelated_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "cache.sqlite"
    conn = init_db(db_path)
    conn2 = connect(db_path)
    try:
        _seed_doc(conn, "resZ1", "capZ1", ["零抖动缓存测试正文"], title="缓存文")
        conn.commit()
        prov = _UnitProvider({}, default_vec=_unit_vec(1.0))
        assert index_all(conn, prov) == 1

        vec_loads = 0
        orig_load = vecindex._load_in_memory_index

        def count_vec_load(c, np_mod):
            nonlocal vec_loads
            vec_loads += 1
            return orig_load(c, np_mod)

        scope_dumps = 0
        orig_dumps = scope.json.dumps

        def count_scope_dumps(*args, **kwargs):
            nonlocal scope_dumps
            scope_dumps += 1
            return orig_dumps(*args, **kwargs)

        monkeypatch.setattr(vecindex, "_load_in_memory_index", count_vec_load)
        monkeypatch.setattr(scope.json, "dumps", count_scope_dumps)

        # Warm both caches
        assert query_vec_in_memory(conn, prov, "查询", top_k=5, allow_ephemeral=True)
        selected_capture_ids(conn, include_derived_sets=True)
        assert vec_loads == 1
        assert scope_dumps == 1

        # Write to unrelated tables on BOTH same conn and cross-conn:
        # read_status (resource_user_state), llm_requests, agent_sessions/runs/messages!
        conn.execute(
            "INSERT OR REPLACE INTO resource_user_state (resource_id, read_status)"
            " VALUES ('resZ1', 'read')"
        )
        conn.commit()
        conn2.execute(
            "INSERT INTO llm_requests (request_id, started_at, provider, model, purpose, state)"
            " VALUES ('req1', '2026-10-04T00:00:00Z', 'local', 'qwen', 'chat', 'success')"
        )
        conn2.execute(
            "INSERT INTO agent_sessions (session_id, title, scope_json, scope_label,"
            " history_json, created_at, updated_at)"
            " VALUES ('sess1', 't', '{}', 'all', '[]',"
            " '2026-10-04T00:00:00Z', '2026-10-04T00:00:00Z')"
        )
        conn2.execute(
            "INSERT INTO agent_runs (run_id, session_id, request_id, question, web_research,"
            " owner, state, label, created_at, updated_at)"
            " VALUES ('run1', 'sess1', 'req-run1', 'hi', 0, 'local', 'completed', 'done',"
            " '2026-10-04T00:00:00Z', '2026-10-04T00:00:00Z')"
        )
        conn2.execute(
            "INSERT INTO agent_messages (message_id, session_id, run_id, role, text,"
            " sources_json, created_at)"
            " VALUES ('msg1', 'sess1', 'run1', 'assistant', 'hello', '[]',"
            " '2026-10-04T00:00:00Z')"
        )
        conn2.commit()

        # NEITHER cache rebuilds on unrelated writes!
        assert query_vec_in_memory(conn, prov, "查询", top_k=5, allow_ephemeral=True)
        selected_capture_ids(conn, include_derived_sets=True)
        assert vec_loads == 1
        assert scope_dumps == 1

        # Actual doc/vector write DOES invalidate both caches!
        _seed_doc(conn2, "resZ2", "capZ2", ["新增文档触发失效"], title="新增")
        conn2.commit()
        index_all(conn2, prov)
        res_after = query_vec_in_memory(conn, prov, "查询", top_k=5, allow_ephemeral=True)
        ids_json, _ = selected_capture_ids(conn, include_derived_sets=True)
        assert len(res_after) == 2
        assert "capZ2" in ids_json
        assert vec_loads == 2
        assert scope_dumps == 2
    finally:
        conn2.close()
        conn.close()


# ---------------------------------------------------------------------------
# P1: Embeddings security, fast tokenizer check, .app revision sidecar, worker errors
# ---------------------------------------------------------------------------


def test_p1_download_embeddings_token_false_ssrf_sha256_and_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. SSRF / private / plaintext custom hf_endpoint blocked before any download
    for bad_ep in (
        "http://127.0.0.1:8080",
        "https://localhost/hf",
        "https://10.0.0.1/hf",
        "https://169.254.169.254/latest/meta-data",
        "http://93.184.216.34/hf",
    ):
        with pytest.raises(NetworkForbidden):
            embeddings.download_embeddings(
                cache_dir=tmp_path / "dl",
                hf_endpoint=bad_ep,
                resolver=lambda host: (
                    ["93.184.216.34"] if host == "93.184.216.34" else ["127.0.0.1"]
                ),
            )

    # DNS-rebinding domain resolving to RFC1918 blocked!
    with pytest.raises(NetworkForbidden):
        embeddings.download_embeddings(
            cache_dir=tmp_path / "dl",
            hf_endpoint="https://rebind.example.com",
            resolver=lambda _host: ["192.168.1.5"],
        )

    # 2. Valid public HTTPS mirror: token=False, endpoint passed explicitly, os.environ untouched,
    #    SHA-256 verified against all 6 pinned files, reset_embedder() called!
    snap_dir = (
        tmp_path
        / "ok_cache"
        / ("models--" + embeddings.EMBEDDING_HF_REPO.replace("/", "--"))
        / "snapshots"
        / embeddings.EMBEDDING_HF_REVISION
    )
    fake_files = {
        "config.json": b'{"architectures":["Qwen3"]}',
        "onnx/model.onnx": b"\x08\x07" + b"\x12\x02hi" * 8,
        "onnx/model.onnx_data": b"weights-bytes-0123456789",
        "special_tokens_map.json": b'{"eos_token":"</s>"}',
        "tokenizer.json": b'{"version":"1.0"}',
        "tokenizer_config.json": b'{"model_max_length":8192}',
    }
    pinned = {k: hashlib.sha256(v).hexdigest() for k, v in fake_files.items()}
    monkeypatch.setattr(embeddings, "EMBEDDING_PINNED_FILES", pinned)

    seen_kwargs: dict = {}

    def fake_snapshot_download(**kwargs):
        seen_kwargs.update(kwargs)
        for rel, content in fake_files.items():
            fp = snap_dir / rel
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_bytes(content)
        return str(snap_dir)

    fake_hf_mod = types.ModuleType("huggingface_hub")
    fake_hf_mod.snapshot_download = fake_snapshot_download  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "huggingface_hub", fake_hf_mod)

    reset_calls: list[bool] = []
    monkeypatch.setattr(
        embedder_factory,
        "reset_embedder",
        lambda *, close_previous=False: reset_calls.append(close_previous),
    )
    monkeypatch.delenv("HF_ENDPOINT", raising=False)

    status = embeddings.download_embeddings(
        cache_dir=tmp_path / "ok_cache",
        hf_endpoint="https://hf-mirror.example.com",
        resolver=lambda _host: ["93.184.216.34"],
    )
    assert status["installed"] is True
    assert seen_kwargs["token"] is False
    assert seen_kwargs["endpoint"] == "https://hf-mirror.example.com"
    assert set(seen_kwargs["allow_patterns"]) == set(pinned)
    assert "HF_ENDPOINT" not in os.environ  # NEVER mutated global env!
    assert reset_calls == [False]

    # 3. Tampered file fails SHA-256 verification!
    def tampered_snapshot_download(**_kwargs):
        for rel, content in fake_files.items():
            fp = snap_dir / rel
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_bytes(b"TAMPERED" if rel == "onnx/model.onnx_data" else content)
        return str(snap_dir)

    fake_hf_mod.snapshot_download = tampered_snapshot_download  # type: ignore[attr-defined]
    with pytest.raises(ValueError, match="SHA-256"):
        embeddings.download_embeddings(
            cache_dir=tmp_path / "ok_cache",
            hf_endpoint="https://hf-mirror.example.com",
            resolver=lambda _host: ["93.184.216.34"],
        )


def test_p1_fast_tokenizer_check_and_app_bundle_sidecar_avoids_rehash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fast stat + head/tail check does NOT invoke json.loads
    tok = tmp_path / "tokenizer.json"
    tok.write_text('{"version":"1.0","vocab":{' + '"a":1,' * 500 + '"z":2}}', encoding="utf-8")
    monkeypatch.setattr(
        embeddings.json,
        "loads",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("json.loads must not run")),
    )
    assert embeddings._valid_tokenizer_file(tok) is True
    bad_tok = tmp_path / "bad.json"
    bad_tok.write_text("{broken json", encoding="utf-8")
    assert embeddings._valid_tokenizer_file(bad_tok) is False

    # Undo json.loads patch for revision cache test
    monkeypatch.undo()

    # .app bundle stores revision sidecar in writable user dir, 0 rehash on restart
    bundle_emb = tmp_path / "Siftark.app" / "Contents" / "Resources" / "embeddings"
    model_dir = bundle_emb / "models--x--y" / "snapshots" / "rev1"
    (model_dir / "onnx").mkdir(parents=True)
    (model_dir / "onnx" / "model.onnx").write_bytes(b"bundle-onnx")
    (model_dir / "tokenizer.json").write_bytes(b'{"version":"1.0"}')

    rev_dir = tmp_path / "user_rev_cache"
    monkeypatch.setenv("SIFTARK_REVISION_CACHE_DIR", str(rev_dir))

    hash_calls: list[Path] = []
    orig_sha = embeddings.sha256_file

    def spy_sha(p: Path) -> str:
        hash_calls.append(Path(p))
        return orig_sha(p)

    monkeypatch.setattr(embeddings, "sha256_file", spy_sha)

    class _Stub:
        def __init__(self, d: Path) -> None:
            self.model = types.SimpleNamespace(_model_dir=d)

    p1 = FastembedProvider(cache_dir=str(bundle_emb), isolated=False)
    p1._embedding = _Stub(model_dir)
    rev1 = p1.local_revision()
    assert len(hash_calls) == 2
    assert not (bundle_emb / embeddings.REVISION_CACHE_FILENAME).exists()
    assert list(rev_dir.glob(".siftark_revision_cache.*.json"))

    # Restarting provider with same .app bundle skips re-hashing completely!
    hash_calls.clear()
    p2 = FastembedProvider(cache_dir=str(bundle_emb), isolated=False)
    p2._embedding = _Stub(model_dir)
    rev2 = p2.local_revision()
    assert rev2 == rev1
    assert hash_calls == []


def test_p1_embedding_worker_surfaces_structured_errors(tmp_path: Path) -> None:
    from siftark.search.embedding_worker import _classify_worker_error

    assert _classify_worker_error(FileNotFoundError("/secret/path/model.onnx")) == (
        "cache_missing",
        "FileNotFoundError",
    )
    assert _classify_worker_error(MemoryError("oom")) == ("oom", "MemoryError")
    assert _classify_worker_error(ValueError("weights_changed")) == (
        "weights_changed",
        "ValueError",
    )
    assert _classify_worker_error(ModuleNotFoundError("no onnxruntime")) == (
        "runtime_unavailable",
        "ModuleNotFoundError",
    )
    assert _classify_worker_error(RuntimeError("/Users/alice/secret boom")) == (
        "inference_failed",
        "RuntimeError",
    )

    # End-to-end through EmbeddingProcess: structured error + type preserved, secrets blocked
    worker = tmp_path / "err_worker.py"
    worker.write_text(
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    req = json.loads(line)\n"
        "    op = req.get('op')\n"
        "    if op == 'missing':\n"
        "        out = {\n"
        "            'id': req['id'], 'ok': False,\n"
        "            'error': 'cache_missing', 'error_type': 'FileNotFoundError',\n"
        "        }\n"
        "    else:\n"
        "        out = {\n"
        "            'id': req['id'], 'ok': False,\n"
        "            'error': 'inference_failed', 'error_type': 'RuntimeError',\n"
        "        }\n"
        "    sys.stdout.write(json.dumps(out) + '\\n')\n"
        "    sys.stdout.flush()\n",
        encoding="utf-8",
    )
    proc = EmbeddingProcess(
        "m", str(tmp_path), 4, command=[sys.executable, str(worker)], timeout=5.0
    )
    try:
        with pytest.raises(EmbeddingWorkerError) as ei1:
            proc.request("missing")
        assert ei1.value.code == "cache_missing"
        assert ei1.value.error_type == "FileNotFoundError"
        proc._retry_after = 0.0
        with pytest.raises(EmbeddingWorkerError) as ei2:
            proc.request("other")
        assert ei2.value.code == "inference_failed"
        assert ei2.value.error_type == "RuntimeError"
        assert "RuntimeError" in str(ei2.value)
    finally:
        proc.close()
