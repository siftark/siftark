"""Parity, deferred-redaction call-count guard, and selected-capture cache tests."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from siftark.catalog import connect, init_db
from siftark.jobs import new_ulid
from siftark.search import hybrid as hybrid_mod
from siftark.search import keyword as keyword_mod
from siftark.search import scope as scope_mod
from siftark.search import vecindex
from siftark.search.embeddings import EMBEDDING_DIM, EmbeddingCaps, FakeEmbeddingProvider
from siftark.search.hybrid import search_hybrid
from siftark.search.keyword import search_keyword
from siftark.search.retrieval import search_scoped
from siftark.search.scope import SearchScope, selected_capture_ids_json

DIM = EMBEDDING_DIM


class _ConstantProvider:
    """Deterministic unit-vector provider so every doc is eligible for KNN."""

    def caps(self) -> EmbeddingCaps:
        return EmbeddingCaps(provider_name="const-test", model_name="unit", dim=DIM)

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        return [[1.0] + [0.0] * (DIM - 1) for _ in texts]


def _seed_resource(
    conn: sqlite3.Connection,
    rid: str,
    cid: str,
    paragraphs: list[str],
    *,
    title: str | None = None,
    author: str | None = None,
    platform: str = "web",
    content_type: str = "article",
    captured_at: str = "2026-10-04T00:00:00Z",
    published_at: str | None = None,
    origin: str | None = None,
    coverage_mode: str = "full_text",
) -> list[str]:
    conn.execute(
        "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type,"
        " title, author) VALUES (?, ?, ?, NULL, ?, ?, ?)",
        (rid, platform, f"https://example.com/{rid}", content_type, title, author),
    )
    conn.execute(
        "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at,"
        " access_state, coverage_mode, published_at, dir)"
        " VALUES (?, ?, ?, ?, 'public', ?, ?, 'articles/x')",
        (cid, rid, f"https://example.com/{rid}", captured_at, coverage_mode, published_at),
    )
    doc_ids: list[str] = []
    for ord_idx, text in enumerate(paragraphs):
        did = new_ulid()
        conn.execute(
            "INSERT INTO documents (doc_id, capture_id, ord, text, origin)"
            " VALUES (?, ?, ?, ?, ?)",
            (did, cid, ord_idx, text, origin),
        )
        doc_ids.append(did)
    return doc_ids


def _seed_large_corpus(conn: sqlite3.Connection, resources: int = 250) -> None:
    """Seed 500 docs (250 resources * 2 docs) with 250+ matches across all channels."""
    secret_url = "https://alice:pw@example.com/p?xsec_token=SECRET123456"
    for i in range(resources):
        rid = f"resPERF{i:04d}"
        cid = f"capPERF{i:04d}"
        text_a = f"语料锚点词 v2.11.3 第{i}篇 量子计算 参考 {secret_url} token=TOK_{i:04d}"
        text_b = f"语料锚点词 第二段 {i} ~/private/note_{i}.md"
        _seed_resource(
            conn,
            rid,
            cid,
            [text_a, text_b],
            title=f"标题 {i} token=TITLE_{i}",
        )
    # Extra metadata-only resource
    _seed_resource(
        conn,
        "resPERFMETA1",
        "capPERFMETA1",
        [],
        title="仅元数据 语料锚点词 token=MT1",
        coverage_mode="metadata_only",
    )
    conn.commit()


def test_call_count_guard_defers_redaction_to_page_hits(tmp_path: Path, monkeypatch) -> None:
    """On a 500-doc corpus with 500 matches, safe_document_text runs <= limit times."""
    conn = init_db(tmp_path / "catalog.sqlite")
    try:
        _seed_large_corpus(conn, resources=250)
        has_vec = True
        try:
            vecindex.load_vec_extension(conn)
            vecindex.ensure_vec_table(conn)
            vecindex.index_all(conn, _ConstantProvider())
        except Exception:
            has_vec = False

        calls: list[str] = []
        orig_kw = keyword_mod.safe_document_text
        orig_hy = hybrid_mod.safe_document_text

        def spy_kw(c, row, *args, **kwargs):
            calls.append(str(row["doc_id"]))
            return orig_kw(c, row, *args, **kwargs)

        def spy_hy(c, row, *args, **kwargs):
            calls.append(str(row["doc_id"]))
            return orig_hy(c, row, *args, **kwargs)

        monkeypatch.setattr(keyword_mod, "safe_document_text", spy_kw)
        monkeypatch.setattr(hybrid_mod, "safe_document_text", spy_hy)

        # 1. search_keyword with total_limit=20
        calls.clear()
        kw_out = search_keyword(conn, "语料锚点词", total_limit=20)
        assert kw_out.total == 501
        assert len(kw_out.hits) == 20
        assert len(calls) <= 20
        assert all("SECRET123456" not in h.snippet and "TOK_" not in h.snippet for h in kw_out.hits)

        # 2. search_scoped keyword path with limit=20 (no implicit 50 cap)
        calls.clear()
        sc_kw = search_scoped(conn, "语料锚点词", limit=20)
        assert sc_kw.total == 501
        assert len(sc_kw.hits) == 20
        assert len(calls) <= 20
        assert sc_kw.next_cursor is not None

        if has_vec:
            provider = _ConstantProvider()
            # 3. search_scoped semantic hybrid with limit=20
            calls.clear()
            sc_sem = search_scoped(conn, "语料锚点词", limit=20, embedder=provider)
            assert sc_sem.mode.startswith("hybrid_semantic(")
            assert sc_sem.total == 501
            assert len(sc_sem.hits) == 20
            assert len(calls) <= 20

            # 4. search_scoped precise hybrid with limit=20
            calls.clear()
            sc_pre = search_scoped(conn, "v2.11.3", limit=20, embedder=provider)
            assert sc_pre.mode.startswith("hybrid_precise(")
            assert len(sc_pre.hits) == 20
            assert len(calls) <= 20

            # 5. search_hybrid with total_limit=20
            calls.clear()
            hy_out = search_hybrid(conn, "语料锚点词", embedder=provider, total_limit=20)
            assert len(hy_out.hits) == 20
            assert len(calls) <= 20
    finally:
        conn.close()


def test_differential_parity_across_channels_origins_history_and_pagination(
    tmp_path: Path,
) -> None:
    """Hydrated outputs, redaction, origins, history, cursor, and consistency stay identical."""
    conn = init_db(tmp_path / "catalog.sqlite")
    try:
        secret = "https://u:p@example.org/item?token=TOPSECRET99"
        # Old capture + current capture
        _seed_resource(
            conn,
            "resPAR01",
            "capPAR01_old",
            [f"共同锚点 历史专属词 v2.11.3 {secret}"],
            title="甲篇 token=T1",
            captured_at="2026-10-01T00:00:00Z",
            origin="source",
        )
        conn.execute(
            "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at,"
            " access_state, coverage_mode, dir)"
            " VALUES ('capPAR01_new', 'resPAR01', 'https://example.com/resPAR01',"
            " '2026-10-05T00:00:00Z', 'public', 'full_text', 'articles/x')"
        )
        conn.execute(
            "INSERT INTO documents (doc_id, capture_id, ord, text, origin)"
            " VALUES (?, 'capPAR01_new', 0, ?, 'source')",
            (new_ulid(), f"共同锚点 最新量子计算 v2.11.3 {secret}"),
        )
        _seed_resource(
            conn,
            "resPAR02",
            "capPAR02",
            ["共同锚点 转写段落 量子计算"],
            title="乙篇",
            origin="asr",
        )
        # Metadata channels: user_note, user_title, title, author, tag, date
        _seed_resource(
            conn,
            "resPAR03_note",
            "capPAR03",
            [],
            title="普通标题 token=MT_NOTE",
            coverage_mode="metadata_only",
        )
        conn.execute(
            "INSERT INTO user_notes (note_id, resource_id, kind, author, status, body)"
            " VALUES ('notePAR03', 'resPAR03_note', 'note', 'user', 'active',"
            " '共同锚点 用户笔记 token=NB_SECRET')"
        )
        _seed_resource(
            conn,
            "resPAR04_utitle",
            "capPAR04",
            [],
            title="原标题",
            coverage_mode="metadata_only",
        )
        conn.execute(
            "INSERT INTO resource_user_state (resource_id, title_override)"
            " VALUES ('resPAR04_utitle', '共同锚点 自定义名 ~/x')"
        )
        _seed_resource(
            conn,
            "resPAR05_author",
            "capPAR05",
            [],
            title="作者资源",
            author="共同锚点作者 token=AU_SEC",
            coverage_mode="metadata_only",
        )
        _seed_resource(
            conn,
            "resPAR06_tag",
            "capPAR06",
            [],
            title="标签资源",
            coverage_mode="metadata_only",
        )
        conn.execute(
            "INSERT INTO user_notes (note_id, resource_id, kind, author, status, body)"
            " VALUES ('tagPAR06', 'resPAR06_tag', 'tag', 'user', 'active', '共同锚点标签')"
        )
        _seed_resource(
            conn,
            "resPAR07_date",
            "capPAR07",
            [],
            title="日期资源",
            published_at="2026-07-07",
            coverage_mode="metadata_only",
        )
        # Extra doc matched only by vector
        _seed_resource(
            conn,
            "resPAR08_vec",
            "capPAR08",
            [f"完全无关的向量补充段落 {secret}"],
            title="向量补尾 token=VS_SEC",
        )
        conn.commit()

        # Metadata priority & redaction & origins
        kw_all = search_keyword(conn, "共同锚点", total_limit=None)
        assert kw_all.mode == "mixed"
        by_rid = {h.resource_id: h for h in kw_all.hits}
        assert by_rid["resPAR03_note"].channel == "user_note"
        assert by_rid["resPAR03_note"].locator == "notePAR03"
        assert "NB_SECRET" not in by_rid["resPAR03_note"].snippet
        assert "MT_NOTE" not in (by_rid["resPAR03_note"].title or "")
        assert by_rid["resPAR04_utitle"].channel == "user_title"
        assert "~/" not in by_rid["resPAR04_utitle"].snippet
        assert by_rid["resPAR05_author"].snippet.startswith("作者：")
        assert "AU_SEC" not in by_rid["resPAR05_author"].snippet
        assert by_rid["resPAR06_tag"].snippet == "标签：共同锚点标签"
        assert "TOPSECRET99" not in by_rid["resPAR01"].snippet
        assert by_rid["resPAR01"].origin == "source"
        assert by_rid["resPAR02"].origin == "asr"

        # History & origins
        assert search_keyword(conn, "历史专属词").total == 0
        hist = search_keyword(conn, "历史专属词", include_history=True)
        assert hist.total == 1 and hist.hits[0].resource_id == "resPAR01"
        assert "TOPSECRET99" not in hist.hits[0].snippet

        src_only = search_scoped(conn, "共同锚点", SearchScope(origins=("source",)))
        assert {h.resource_id for h in src_only.hits} == {"resPAR01", "resPAR05_author"}
        note_only = search_scoped(conn, "共同锚点", SearchScope(origins=("user_note",)))
        assert {h.resource_id for h in note_only.hits} == {"resPAR03_note", "resPAR06_tag"}
        ut_only = search_scoped(conn, "共同锚点", SearchScope(origins=("user_title",)))
        assert {h.resource_id for h in ut_only.hits} == {"resPAR04_utitle"}
        asr_only = search_scoped(conn, "共同锚点", SearchScope(origins=("asr",)))
        assert {h.resource_id for h in asr_only.hits} == {"resPAR02"}

        # Date hit
        dt = search_keyword(conn, "2026-07-07")
        assert dt.total == 1 and dt.hits[0].snippet == "发布于 2026-07-07"

        # Paginated keyword walk equals unpaged search_keyword exactly
        collected = []
        cursor = None
        while True:
            page = search_scoped(conn, "共同锚点", limit=2, cursor=cursor)
            collected.extend(page.hits)
            assert page.total == kw_all.total
            assert page.consistency is None
            cursor = page.next_cursor
            if cursor is None:
                break
        assert [(h.resource_id, h.doc_id, h.channel, h.snippet, h.title) for h in collected] == [
            (h.resource_id, h.doc_id, h.channel, h.snippet, h.title) for h in kw_all.hits
        ]

        # Hybrid precise & semantic parity with pagination
        try:
            vecindex.load_vec_extension(conn)
            vecindex.ensure_vec_table(conn)
            vecindex.index_all(conn, FakeEmbeddingProvider(dim=DIM))
        except Exception:
            pytest.skip("sqlite-vec unavailable")

        provider = FakeEmbeddingProvider(dim=DIM)
        for q in ("v2.11.3", "共同锚点", "量子计算"):
            full = search_hybrid(
                conn, q, embedder=provider, total_limit=None, scope=SearchScope()
            )
            paged = []
            cur = None
            while True:
                p = search_scoped(conn, q, SearchScope(), limit=2, cursor=cur, embedder=provider)
                paged.extend(p.hits)
                assert p.mode == full.mode
                assert p.total == len(full.hits)
                cur = p.next_cursor
                if cur is None:
                    break
            assert tuple(paged) == full.hits
            for h in full.hits:
                assert "TOPSECRET99" not in h.snippet
                assert "VS_SEC" not in (h.title or "")

        # Data-change shifted detection
        first_page = search_scoped(conn, "共同锚点", limit=2)
        assert first_page.next_cursor is not None
        _seed_resource(
            conn,
            "resPAR00_ins",
            "capPAR00",
            ["共同锚点 新插入头部"],
            title="插入资源",
        )
        conn.commit()
        shifted = search_scoped(conn, "共同锚点", limit=2, cursor=first_page.next_cursor)
        assert shifted.consistency == "shifted"
    finally:
        conn.close()


def test_selected_capture_cache_sharing_and_invalidation(tmp_path: Path, monkeypatch) -> None:
    """Cache hits on unchanged DB, shares across keyword+vec, invalidates on every write mode."""
    # 1. File-backed DB: cross-connection commit invalidates via PRAGMA data_version
    db_path = tmp_path / "cache.sqlite"
    c1 = init_db(db_path)
    c2 = connect(db_path)
    try:
        _seed_resource(c1, "resC1", "capC1", ["初始正文内容"], captured_at="2026-10-01T00:00:00Z")
        c1.commit()

        first = selected_capture_ids_json(c1, include_derived_sets=True)
        assert "capC1" in first

        # Spy on cache recomputation by counting json.dumps calls inside scope module
        dumps_calls = 0
        orig_dumps = scope_mod.json.dumps

        def spy_dumps(*args, **kwargs):
            nonlocal dumps_calls
            dumps_calls += 1
            return orig_dumps(*args, **kwargs)

        monkeypatch.setattr(scope_mod.json, "dumps", spy_dumps)

        # Repeat read on unchanged DB hits cache (0 recomputations)
        assert selected_capture_ids_json(c1, include_derived_sets=True) == first
        assert dumps_calls == 0

        # Hybrid search (keyword + vector supplement) reuses cached set (0 recomputations)
        search_hybrid(c1, "初始正文内容", embedder=None)
        assert dumps_calls == 0

        # Commit from second connection invalidates c1 via PRAGMA data_version
        _seed_resource(c2, "resC2", "capC2", ["第二个连接写入"], captured_at="2026-10-02T00:00:00Z")
        c2.commit()
        updated = selected_capture_ids_json(c1, include_derived_sets=True)
        assert "capC1" in updated and "capC2" in updated
        assert dumps_calls == 1

        # Uncommitted write + ROLLBACK must never poison cache
        c1.execute(
            "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type)"
            " VALUES ('resRB', 'web', 'https://example.com/rb', NULL, 'article')"
        )
        c1.execute(
            "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at,"
            " access_state, coverage_mode, dir)"
            " VALUES ('capRB', 'resRB', 'https://example.com/rb', '2026-10-03T00:00:00Z',"
            " 'public', 'full_text', 'articles/rb')"
        )
        c1.execute(
            "INSERT INTO documents (doc_id, capture_id, ord, text)"
            " VALUES (?, 'capRB', 0, '待回滚正文')",
            (new_ulid(),),
        )
        in_tx = selected_capture_ids_json(c1, include_derived_sets=True)
        assert "capRB" in in_tx
        c1.rollback()
        after_rb = selected_capture_ids_json(c1, include_derived_sets=True)
        assert "capRB" not in after_rb
        assert "capC1" in after_rb and "capC2" in after_rb

        # Same-connection committed write invalidates via total_changes
        _seed_resource(c1, "resC3", "capC3", ["同连接写入"], captured_at="2026-10-04T00:00:00Z")
        c1.commit()
        after_c3 = selected_capture_ids_json(c1, include_derived_sets=True)
        assert "capC3" in after_c3
    finally:
        c1.close()
        c2.close()

    # 2. :memory: DB: data_version stays constant on same-conn writes; total_changes catches it
    mem = init_db(":memory:")
    try:
        _seed_resource(mem, "resM1", "capM1", ["内存库一段"], captured_at="2026-10-01T00:00:00Z")
        mem.commit()
        dv_before = mem.execute("PRAGMA data_version").fetchone()[0]
        snap1 = selected_capture_ids_json(mem, include_derived_sets=True)
        assert "capM1" in snap1

        _seed_resource(mem, "resM2", "capM2", ["内存库二段"], captured_at="2026-10-02T00:00:00Z")
        mem.commit()
        dv_after = mem.execute("PRAGMA data_version").fetchone()[0]
        assert dv_before == dv_after
        snap2 = selected_capture_ids_json(mem, include_derived_sets=True)
        assert "capM1" in snap2 and "capM2" in snap2
    finally:
        mem.close()


def test_scoped_vec_pairs_uses_in_memory_with_allowed_captures(tmp_path: Path, monkeypatch) -> None:
    """_scoped_vec_pairs calls query_vec_in_memory with exact allowed_capture_ids per scope."""
    conn = init_db(tmp_path / "vec_scope.sqlite")
    try:
        try:
            vecindex.load_vec_extension(conn)
            vecindex.ensure_vec_table(conn)
        except Exception:
            pytest.skip("sqlite-vec unavailable")
        _seed_resource(
            conn, "resVS1", "capVS1_old", ["旧版本内容"], captured_at="2026-10-01T00:00:00Z"
        )
        conn.execute(
            "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at,"
            " access_state, coverage_mode, dir)"
            " VALUES ('capVS1_new', 'resVS1', 'https://example.com/resVS1',"
            " '2026-10-05T00:00:00Z', 'public', 'full_text', 'articles/x')"
        )
        conn.execute(
            "INSERT INTO documents (doc_id, capture_id, ord, text)"
            " VALUES (?, 'capVS1_new', 0, '当前版本内容')",
            (new_ulid(),),
        )
        _seed_resource(
            conn, "resVS2", "capVS2", ["第二资源内容"], captured_at="2026-10-02T00:00:00Z"
        )
        conn.commit()
        provider = _ConstantProvider()
        vecindex.index_all(conn, provider)

        seen_allowed: list[frozenset[str] | None] = []
        orig = hybrid_mod.query_vec_in_memory

        def spy(c, emb, text, *, top_k=20, allowed_capture_ids=None):
            seen_allowed.append(allowed_capture_ids)
            return orig(c, emb, text, top_k=top_k, allowed_capture_ids=allowed_capture_ids)

        monkeypatch.setattr(hybrid_mod, "query_vec_in_memory", spy)

        out_default = search_scoped(conn, "完全无关语义词", SearchScope(), embedder=provider)
        assert seen_allowed == [frozenset({"capVS1_new", "capVS2"})]
        assert {h.capture_id for h in out_default.hits} == {"capVS1_new", "capVS2"}

        seen_allowed.clear()
        out_pin = search_scoped(
            conn, "完全无关语义词", SearchScope(capture_id="capVS1_old"), embedder=provider
        )
        assert seen_allowed == [frozenset({"capVS1_old"})]
        assert {h.capture_id for h in out_pin.hits} == {"capVS1_old"}

        seen_allowed.clear()
        out_hist = search_scoped(
            conn, "完全无关语义词", SearchScope(history=True), embedder=provider
        )
        assert seen_allowed == [None]
        assert {h.capture_id for h in out_hist.hits} == {"capVS1_old", "capVS1_new", "capVS2"}
    finally:
        conn.close()


def test_clip_service_search_reuses_persistent_ro_connection_and_backup_closes(tmp_path):
    from unittest.mock import patch

    from siftark.search.embeddings import EMBEDDING_DIM
    from siftark.service.config import LibraryConfig
    from siftark.service.orchestrator import ClipService

    class _UnitFakeEmbedder:
        def caps(self):
            class _Caps:
                dim = EMBEDDING_DIM
                model = "fake"

            return _Caps()

        def embed_texts(self, texts):
            out = []
            for idx, _ in enumerate(texts):
                vec = [0.0] * EMBEDDING_DIM
                vec[idx % EMBEDDING_DIM] = 1.0
                out.append(vec)
            return out

    cfg = LibraryConfig(tmp_path / "lib")
    service = ClipService(cfg, embedder=_UnitFakeEmbedder())
    with service.catalog_connection() as conn:
        try:
            vecindex.load_vec_extension(conn)
            vecindex.ensure_vec_table(conn)
        except Exception:
            pytest.skip("sqlite-vec unavailable")
        conn.execute(
            "INSERT INTO resources(resource_id, platform, native_id, content_type, title) "
            "VALUES ('r1', 'web', 'https://example.com/a', 'article', 'Persistent Test')"
        )
        conn.execute(
            "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at, "
            "access_state, coverage_mode, coverage_complete, dir) "
            "VALUES ('c1', 'r1', 'https://example.com/a', '2026-01-01T00:00:00Z', "
            "'public', 'full_text', 1, 'objects/r1/captures/c1')"
        )
        conn.execute(
            "INSERT INTO documents(doc_id, capture_id, ord, text) "
            "VALUES ('d1', 'c1', 0, 'Persistent search cache verification phrase')"
        )
        conn.commit()
        vecindex.index_all(conn, _UnitFakeEmbedder())

    real_load = vecindex._load_in_memory_index
    loads = 0

    def counting_load(conn, np_mod):
        nonlocal loads
        loads += 1
        return real_load(conn, np_mod)

    with patch("siftark.search.vecindex._load_in_memory_index", side_effect=counting_load):
        first = service.search("Persistent")
        second = service.search("Persistent")
    assert first.hits and second.hits
    assert loads == 1
    assert len(service._search_ro_pool) == 1

    service.begin_backup_window()
    try:
        assert service._search_ro_pool == []
    finally:
        service.end_backup_window()
    service.close_search_connections()
