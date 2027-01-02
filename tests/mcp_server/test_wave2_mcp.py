"""Wave 2 regression tests for MCP redaction, startup fail-closed guards, filters, and tail."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from siftark.catalog import MIGRATIONS, connect, current_version, migrate
from siftark.decision import DECISION_LOG_DIR_NAME
from siftark.jobs import new_ulid
from siftark.mcp_server.server import DECISION_LOG_MAX_TAIL, build_server
from siftark.mcp_server.server import main as mcp_main
from siftark.service import LibraryConfig

pytestmark = pytest.mark.anyio


async def _call(session, name: str, arguments: dict | None = None) -> dict:
    res = await session.call_tool(name, arguments)
    assert not res.is_error, f"{name} failed: {res.content}"
    return json.loads(res.content[0].text)


async def _call_err(session, name: str, arguments: dict | None = None) -> str:
    res = await session.call_tool(name, arguments)
    assert res.is_error, f"{name} unexpectedly succeeded"
    return res.content[0].text


async def test_mcp_outputs_redact_secrets_signed_urls_and_paths(session, service):
    secret_sk = "sk-audit1234567890abcdef123456"
    signed_url = "https://example.com/report?token=SUPERSECRET999&api_key=KEY888#frag"
    secret_tilde = "~/.secrets/key"
    vault_path = str(service.cfg.library_root / "objects/secret.bin")
    poison = f"Sec {signed_url} {secret_sk} {vault_path} {secret_tilde}"

    from siftark.contracts import ContentBlock
    from siftark.service.indexing import write_blocks

    rid, cid = new_ulid(), new_ulid()
    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO resources(resource_id, platform, native_id, content_type, title) "
            "VALUES (?, 'web', ?, 'article', ?)",
            (rid, signed_url, poison),
        )
        conn.execute(
            "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at, "
            "access_state, adapter, adapter_revision, coverage_mode, coverage_complete, "
            "missing, dir) VALUES (?, ?, ?, '2026-12-31T00:00:00Z', 'public', 'web', '1', "
            "'full_text', 1, '[]', 'objects/r/c')",
            (cid, rid, signed_url),
        )
        write_blocks(
            conn,
            cid,
            (
                ContentBlock(
                    text=poison,
                    kind="heading",
                    ord=0,
                    section=(poison,),
                    meta={"note": poison},
                ),
            ),
            basis="extract-v1",
        )
        old_doc = conn.execute(
            "SELECT doc_id FROM documents WHERE capture_id=? ORDER BY ord LIMIT 1", (cid,)
        ).fetchone()["doc_id"]
        write_blocks(
            conn,
            cid,
            (
                ContentBlock(
                    text=poison + " v2",
                    kind="heading",
                    ord=0,
                    section=(poison,),
                    meta={"note": poison},
                ),
            ),
            basis="extract-v2",
        )
        cur_doc = conn.execute(
            "SELECT doc_id FROM documents WHERE capture_id=? AND doc_id != ? "
            "ORDER BY ord DESC LIMIT 1",
            (cid, old_doc),
        ).fetchone()["doc_id"]
        conn.execute(
            "INSERT INTO user_notes(note_id, resource_id, capture_id, kind, author, status, body) "
            "VALUES (?, ?, ?, 'note', 'user', 'active', ?)",
            (new_ulid(), rid, cid, poison),
        )
        conn.commit()

    leaks = (secret_sk, "SUPERSECRET999", "KEY888", str(service.cfg.library_root), secret_tilde)
    for tool, args in (
        ("read_capture_outline", {"resource_id": rid}),
        ("read_capture_documents", {"resource_id": rid}),
        ("read_source_span", {"doc_id": cur_doc}),
        ("read_source_span", {"doc_id": old_doc}),
        ("get_resource_details", {"resource_id": rid, "include_notes": True}),
    ):
        payload = json.dumps(await _call(session, tool, args), ensure_ascii=False)
        for leak in leaks:
            assert leak not in payload, (tool, leak)


def test_mcp_serve_fails_closed_without_creating_or_migrating(tmp_path: Path) -> None:
    # (a) nonexistent vault dir
    missing = tmp_path / "nonexistent-vault"
    with pytest.raises(SystemExit, match="siftark init"):
        mcp_main(LibraryConfig(missing))
    assert not missing.exists()

    # (a2) existing dir without catalog.sqlite
    empty_dir = tmp_path / "empty-dir"
    empty_dir.mkdir()
    with pytest.raises(SystemExit, match="catalog.sqlite"):
        mcp_main(LibraryConfig(empty_dir))
    assert not (empty_dir / "catalog.sqlite").exists()

    # (b) user_version == 0 (never migrate 0 -> latest!)
    v0 = tmp_path / "v0"
    v0.mkdir()
    conn = sqlite3.connect(v0 / "catalog.sqlite")
    conn.execute("CREATE TABLE dummy(x INT)")
    conn.commit()
    conn.close()
    with pytest.raises(SystemExit, match="v0"):
        mcp_main(LibraryConfig(v0))
    verify_v0 = sqlite3.connect(v0 / "catalog.sqlite")
    assert verify_v0.execute("PRAGMA user_version").fetchone()[0] == 0
    verify_v0.close()

    # (c1) user_version < latest
    old = tmp_path / "old"
    old.mkdir()
    c_old = connect(old / "catalog.sqlite")
    migrate(c_old, target=7)
    c_old.close()
    with pytest.raises(SystemExit, match="v7"):
        mcp_main(LibraryConfig(old))
    c_chk = connect(old / "catalog.sqlite")
    assert current_version(c_chk) == 7
    c_chk.close()

    # (c2) user_version > latest
    future = tmp_path / "future"
    future.mkdir()
    latest = max(MIGRATIONS)
    c_fut = sqlite3.connect(future / "catalog.sqlite")
    c_fut.execute(f"PRAGMA user_version = {latest + 1}")
    c_fut.commit()
    c_fut.close()
    with pytest.raises(SystemExit, match=f"v{latest + 1}"):
        mcp_main(LibraryConfig(future))

    # (d) corrupt catalog.sqlite
    corrupt = tmp_path / "corrupt"
    corrupt.mkdir()
    (corrupt / "catalog.sqlite").write_bytes(b"corrupt-sqlite-bytes")
    with pytest.raises(SystemExit, match="损坏"):
        mcp_main(LibraryConfig(corrupt))


async def test_mcp_search_filters_and_decision_log_tail_bounded(session, service, seeder):
    seeder(text="平台过滤测试唯一词", title="平台测试")
    for bad_filters in (
        {"removed": "maybe"},
        {"include_history": "yes"},
    ):
        msg = await _call_err(
            session, "search_library", {"query": "平台过滤测试唯一词", "filters": bad_filters}
        )
        assert "true" in msg and "false" in msg

    found = await _call(
        session,
        "search_library",
        {"query": "平台过滤测试唯一词", "filters": {"platform": "web,youtube"}},
    )
    assert found["total"] == 1

    log_dir = service.cfg.library_root / "jobs" / DECISION_LOG_DIR_NAME
    log_dir.mkdir(parents=True)
    log_file = log_dir / "2026-12-31.jsonl"
    total_rows = DECISION_LOG_MAX_TAIL + 40
    lines = [json.dumps({"idx": i, "scenario": "test"}) for i in range(total_rows)]
    log_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    capped = await _call(session, "decision_log_tail", {"n": 50_000})
    assert capped["count"] == DECISION_LOG_MAX_TAIL
    assert capped["entries"][0]["idx"] == 40
    assert capped["entries"][-1]["idx"] == total_rows - 1


async def test_mcp_instructions_and_ask_error_category(session, service, seeder, monkeypatch):
    from siftark.summarize.llm import LlmError

    server = build_server(service)
    assert "21" in (server.instructions or "")
    assert "[来源N]" in (server.instructions or "")

    seeder(text="错误分类回归唯一词", title="错误分类")

    class _FailingLlm:
        def complete(self, system: str, user: str, *, timeout_s: float = 600) -> str:
            del system, user, timeout_s
            raise LlmError("upstream_error")

    monkeypatch.setattr(
        "siftark.service.orchestrator.default_llm_provider",
        lambda policy, transport=None: _FailingLlm(),
    )
    payload = await _call(session, "ask_library", {"question": "错误分类回归唯一词"})
    assert payload["answer_md"] is None
    assert payload["error_category"] == "upstream_error"


async def test_mcp_search_single_connection_batched_kind_and_root_redaction(
    session, service, seeder, monkeypatch
):
    from contextlib import contextmanager
    from types import SimpleNamespace

    seeder(
        text=f"批量类型测试关键词 {service.cfg.library_root}/objects/a.bin",
        title=f"标题一 {service.cfg.library_root}/t1",
    )
    seeder(
        text="批量类型测试关键词 第二篇内容",
        title="标题二",
    )

    conn_opens = 0
    kind_queries: list[str] = []
    real_conn = service.search_connection

    @contextmanager
    def _forbid_catalog_conn():
        raise AssertionError("search_library must use search_connection, not catalog_connection")

    class _SpyConn:
        def __init__(self, inner):
            self._inner = inner

        def execute(self, sql, params=()):
            if (
                "SELECT doc_id, kind FROM documents WHERE doc_id IN" in sql
                or "SELECT kind FROM documents WHERE doc_id=?" in sql
            ):
                kind_queries.append(sql)
            return self._inner.execute(sql, params)

        def __getattr__(self, name):
            return getattr(self._inner, name)

    @contextmanager
    def _counting_conn():
        nonlocal conn_opens
        conn_opens += 1
        with real_conn() as inner:
            yield _SpyConn(inner)

    monkeypatch.setattr(service, "search_connection", _counting_conn)
    monkeypatch.setattr(service, "catalog_connection", _forbid_catalog_conn)
    payload = await _call(session, "search_library", {"query": "批量类型测试关键词"})
    assert payload["total"] >= 2
    assert conn_opens == 1
    # KeywordHit now carries d.kind directly -> zero redundant kind lookup SQL round-trips!
    assert len(kind_queries) == 0
    raw = json.dumps(payload, ensure_ascii=False)
    assert str(service.cfg.library_root) not in raw
    assert all("kind" in h for h in payload["hits"])

    # Deleted doc_id omits kind; metadata hit gets kind='metadata'; date hit stays sanitized.
    fake_hits = (
        SimpleNamespace(
            resource_id="r1",
            capture_id="c1",
            title="t",
            doc_id="deleted-doc-id",
            snippet="clean",
            score=1.0,
            coverage="full_text",
            origin="source",
            channel="fts",
            locator=None,
        ),
        SimpleNamespace(
            resource_id="r2",
            capture_id=None,
            title="t2",
            doc_id=None,
            snippet="发布于 https://example.com/d?token=SECRET123",
            score=0.5,
            coverage="full_text",
            origin="source",
            channel="metadata",
            locator=None,
        ),
        SimpleNamespace(
            resource_id="r3",
            capture_id="c3",
            title="t3",
            doc_id="sliced-doc-id",
            snippet="TOKEN=SUPERSECRET_BOUNDARY",
            score=0.4,
            coverage="full_text",
            origin="source",
            channel="fts",
            locator=None,
        ),
    )
    monkeypatch.setattr(
        "siftark.search.retrieval.search_scoped",
        lambda *a, **kw: SimpleNamespace(
            hits=fake_hits, total=3, mode="fts", consistency=None, next_cursor=None
        ),
    )
    edge = await _call(session, "search_library", {"query": "ignored"})
    assert "kind" not in edge["hits"][0]
    assert edge["hits"][1]["kind"] == "metadata"
    assert "SECRET123" not in edge["hits"][1]["snippet"]
    assert "SUPERSECRET_BOUNDARY" not in edge["hits"][2]["snippet"]
