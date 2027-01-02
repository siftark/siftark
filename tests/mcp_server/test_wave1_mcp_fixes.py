"""Wave-1 regression tests for MCP server fixes, redaction, filters, and read-only tools."""

from __future__ import annotations

import json
from contextlib import contextmanager
from types import SimpleNamespace

import anyio
import pytest
from mcp.client.session import ClientSession
from mcp.shared.memory import create_client_server_memory_streams

from siftark.jobs import new_ulid
from siftark.mcp_server.server import build_server
from siftark.plugins import Plugin, VaultProvider, register_plugin, reset_plugins

pytestmark = pytest.mark.anyio


async def _call(session, name: str, arguments: dict | None = None) -> dict:
    res = await session.call_tool(name, arguments)
    assert not res.is_error, f"{name} failed: {res.content}"
    return json.loads(res.content[0].text)


async def _call_err(session, name: str, arguments: dict | None = None) -> str:
    res = await session.call_tool(name, arguments)
    assert res.is_error, f"{name} unexpectedly succeeded"
    return res.content[0].text


async def test_get_processing_status_fields_and_redaction(session, service, seeder):
    seeder(text="任务状态字段与脱敏测试正文。", title="状态字段测试")
    with service.catalog_connection() as conn:
        row = conn.execute("SELECT resource_id, capture_id FROM captures LIMIT 1").fetchone()
        rid, cid = row["resource_id"], row["capture_id"]
        jid = new_ulid()
        secret_err = (
            f"failed https://api.example/x?token=TOPSECRET1 "
            f"{service.cfg.library_root}/x sk-1234567890abcdef1234567890"
        )
        secret_owner = f"worker:{service.cfg.library_root}/run"
        conn.execute(
            "INSERT INTO jobs(job_id, resource_id, capture_id, kind, state, owner, "
            "permissions, last_error) "
            "VALUES (?, ?, ?, 'summarize', 'retryable_failure', ?, '{}', ?)",
            (jid, rid, cid, secret_owner, secret_err),
        )
        conn.commit()

    payload = await _call(session, "get_processing_status", {"resource_id": rid})
    job = next(j for j in payload["jobs"] if j["job_id"] == jid)
    assert job["capture_id"] == cid
    assert job["created_at"]
    raw = json.dumps(job, ensure_ascii=False)
    assert "TOPSECRET1" not in raw
    assert "sk-1234567890abcdef1234567890" not in raw
    assert str(service.cfg.library_root) not in raw


async def test_get_resource_details_single_conn_and_preserves_clean_title_override(
    session, service, monkeypatch
):
    rid, cid = new_ulid(), new_ulid()
    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO resources(resource_id, platform, native_id, content_type, title) "
            "VALUES (?, 'web', 'u-override-1', 'article', NULL)",
            (rid,),
        )
        conn.execute(
            "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at, "
            "access_state, adapter, adapter_revision, coverage_mode, coverage_complete, dir) "
            "VALUES (?, ?, 'https://example.com/ov', '2026-10-01T00:00:00Z', 'public', 'web', "
            "'1', 'full_text', 1, 'objects/r/c')",
            (cid, rid),
        )
        conn.execute(
            "INSERT INTO resource_user_state(resource_id, title_override) VALUES (?, ?)",
            (rid, "我的清晰个人标题"),
        )
        conn.commit()

    opens = 0
    real_conn = service.catalog_connection

    @contextmanager
    def _counting():
        nonlocal opens
        opens += 1
        with real_conn() as c:
            yield c

    monkeypatch.setattr(service, "catalog_connection", _counting)
    payload = await _call(
        session, "get_resource_details", {"resource_id": rid, "include_notes": False}
    )
    assert opens == 1, "get_resource_details must reuse a single catalog_connection"
    assert payload["resource"]["title_override"] == "我的清晰个人标题"
    assert payload["resource"]["title"] == "我的清晰个人标题"


async def test_request_processing_releases_db_conn_before_llm_summarize(
    session, service, seeder, monkeypatch
):
    seeder(text="外层数据库连接必须在摘要 LLM 前释放。", title="连接释放测试")
    with service.catalog_connection() as conn:
        rid = conn.execute("SELECT resource_id FROM resources LIMIT 1").fetchone()["resource_id"]

    active_conns = 0
    real_conn = service.catalog_connection

    @contextmanager
    def _tracking_conn():
        nonlocal active_conns
        active_conns += 1
        try:
            with real_conn() as c:
                yield c
        finally:
            active_conns -= 1

    observed_during_llm: list[int] = []

    def _fake_regen(cap_id: str, *, fresh: bool = False):
        del cap_id, fresh
        observed_during_llm.append(active_conns)
        return SimpleNamespace(
            action_status=SimpleNamespace(value="noop"),
            summary_outcome=None,
            message="模拟完成",
            next_action=None,
        )

    monkeypatch.setattr(service, "catalog_connection", _tracking_conn)
    monkeypatch.setattr(service, "regenerate_summary", _fake_regen)
    res = await _call(
        session, "request_processing", {"resource_id": rid, "actions": ["summarize"]}
    )
    assert res["results"][0]["status"] == "noop"
    assert observed_during_llm == [0], "outer DB connection must be released before LLM call"


async def test_search_library_capture_id_filter_and_note_exposure(
    session, service, seeder, monkeypatch
):
    doc1 = seeder(text="捕获过滤独有标记词一号。", title="版本一")
    doc2 = seeder(text="捕获过滤独有标记词一号。", title="版本二")
    with service.catalog_connection() as conn:
        cid1 = conn.execute("SELECT capture_id FROM documents WHERE doc_id=?", (doc1,)).fetchone()[
            "capture_id"
        ]
        cid2 = conn.execute("SELECT capture_id FROM documents WHERE doc_id=?", (doc2,)).fetchone()[
            "capture_id"
        ]
    assert cid1 != cid2

    filtered = await _call(
        session,
        "search_library",
        {"query": "捕获过滤独有标记词一号", "filters": {"capture_id": cid1}},
    )
    assert filtered["total"] == 1
    assert [h["capture_id"] for h in filtered["hits"]] == [cid1]

    # outcome.note exposed and sanitized when present
    monkeypatch.setattr(
        "siftark.search.retrieval.search_scoped",
        lambda *a, **kw: SimpleNamespace(
            hits=(),
            total=0,
            mode="keyword_only",
            consistency=None,
            next_cursor=None,
            note=f"已降级，路径 {service.cfg.library_root}/cache",
        ),
    )
    noted = await _call(session, "search_library", {"query": "anything"})
    assert "note" in noted
    assert "已降级" in noted["note"]
    assert str(service.cfg.library_root) not in noted["note"]


async def test_ask_library_filters_and_evidence_capture_id_section(session, service):
    rid1, cid1 = new_ulid(), new_ulid()
    rid2, cid2 = new_ulid(), new_ulid()
    with service.catalog_connection() as conn:
        for rid, cid, plat, sec in (
            (rid1, cid1, "web", '["核心章节", "子节一"]'),
            (rid2, cid2, "youtube", '["视频章节"]'),
        ):
            conn.execute(
                "INSERT INTO resources(resource_id, platform, native_id, content_type, title) "
                "VALUES (?, ?, ?, 'article', '问答过滤测试')",
                (rid, plat, f"n-{rid}"),
            )
            conn.execute(
                "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at, "
                "access_state, adapter, adapter_revision, coverage_mode, coverage_complete, dir) "
                "VALUES (?, ?, 'https://example.com/a', '2026-10-01T00:00:00Z', 'public', ?, "
                "'1', 'full_text', 1, 'objects/r/c')",
                (cid, rid, plat),
            )
            conn.execute(
                "INSERT INTO documents(doc_id, capture_id, ord, text, section) "
                "VALUES (?, ?, 0, '问答过滤专属证据词千鹤。', ?)",
                (new_ulid(), cid, sec),
            )
        conn.commit()

    payload = await _call(
        session,
        "ask_library",
        {"question": "问答过滤专属证据词千鹤", "filters": {"platform": "web"}},
    )
    assert len(payload["evidence"]) == 1
    ev = payload["evidence"][0]
    assert ev["resource_id"] == rid1
    assert ev["capture_id"] == cid1
    assert ev["section"] == ["核心章节", "子节一"]

    # Invalid filter key returns ToolError
    err = await _call_err(
        session, "ask_library", {"question": "x", "filters": {"bogus_key": "1"}}
    )
    assert "不支持的 filter 键" in err


async def test_capability_tools_value_error_to_tool_error_and_redaction(
    session, service, monkeypatch
):
    from siftark.application.capabilities import CapabilityRegistry

    class _FakeReg:
        def invoke(self, name, svc, ctx, args):
            del svc, ctx
            if args.get("domain") == "bad":
                raise ValueError("非法 domain 参数")
            return {
                "capability": name,
                "secret_note": (
                    f"path={service.cfg.library_root}/x "
                    "url=https://example.com/cb?token=CAPSECRET99 "
                    "key=sk-cap1234567890abcdef123456"
                ),
            }

    monkeypatch.setattr("siftark.application.capabilities.build_registry", lambda: _FakeReg())
    err = await _call_err(session, "get_capabilities", {"domain": "bad"})
    assert "非法 domain" in err

    cleaned = await _call(session, "get_capabilities", {})
    raw = json.dumps(cleaned, ensure_ascii=False)
    assert str(service.cfg.library_root) not in raw
    assert "CAPSECRET99" not in raw
    assert "sk-cap1234567890abcdef123456" not in raw
    del CapabilityRegistry


async def test_list_topics_and_read_resource_summary_readonly_bounded_redacted(
    session, service, seeder
):
    seeder(text="专题与摘要只读工具正文。", title="专题摘要测试")
    with service.catalog_connection() as conn:
        row = conn.execute("SELECT resource_id, capture_id FROM captures LIMIT 1").fetchone()
        rid, cid = row["resource_id"], row["capture_id"]
        tid = new_ulid()
        conn.execute(
            "INSERT INTO topics(topic_id, title, description) VALUES (?, ?, ?)",
            (
                tid,
                f"核心专题 {service.cfg.library_root}/t",
                "说明 https://example.com/x?api_key=TOPICSECRET77",
            ),
        )
        conn.execute(
            "INSERT INTO topic_members(topic_id, resource_id) VALUES (?, ?)", (tid, rid)
        )
        conn.commit()

    # list_topics bounded & redacted
    topics_res = await _call(session, "list_topics", {"limit": 10})
    assert topics_res["total"] == 1
    assert topics_res["truncated"] is False
    t0 = topics_res["topics"][0]
    assert t0["topic_id"] == tid
    assert t0["member_count"] == 1
    assert str(service.cfg.library_root) not in t0["title"]
    assert "TOPICSECRET77" not in (t0["description"] or "")
    await _call_err(session, "list_topics", {"limit": 999})

    # read_resource_summary when no summary exists
    empty_sum = await _call(session, "read_resource_summary", {"resource_id": rid})
    assert empty_sum["has_summary"] is False
    assert empty_sum["summary_md"] is None

    # Write a summary artifact containing secrets & library_root, then read with max_chars bound
    cap_dir = service.cfg.library_root / "objects" / rid / "captures" / cid
    cap_dir.mkdir(parents=True, exist_ok=True)
    summary_file = cap_dir / "summary.md"
    summary_content = (
        f"## 一句话摘要\n路径 {service.cfg.library_root}/secret.txt "
        "令牌 sk-sum1234567890abcdef123456 "
        "链接 https://example.com/s?token=SUMSECRET88\n" + ("补充细节。" * 80)
    )
    summary_file.write_text(summary_content, encoding="utf-8")
    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256, "
            "model_revision, prompt_version) "
            "VALUES (?, ?, 'summary', ?, 'text/markdown', ?, 'aa', 'm1', '5')",
            (new_ulid(), cid, f"captures/{cid}/summary.md", len(summary_content.encode())),
        )
        conn.commit()

    before = service.cfg.catalog_path.read_bytes()
    sum_res = await _call(
        session, "read_resource_summary", {"resource_id": rid, "max_chars": 120}
    )
    assert sum_res["has_summary"] is True
    assert sum_res["truncated"] is True
    assert len(sum_res["summary_md"]) <= 120
    assert str(service.cfg.library_root) not in sum_res["summary_md"]
    assert "sk-sum1234567890abcdef123456" not in sum_res["summary_md"]
    assert "SUMSECRET88" not in sum_res["summary_md"]
    assert service.cfg.catalog_path.read_bytes() == before
    await _call_err(session, "read_resource_summary", {"resource_id": rid, "max_chars": 999_999})


async def test_dynamic_overlay_vault_instructions_without_hardcoding(service):
    reset_plugins()
    plain_server = build_server(service)
    assert "外部档案扩展" not in (plain_server.instructions or "")

    def _register_mcp(mcp, _svc):
        @mcp.tool(name="demo_vault_lookup", description="Read-only demo vault lookup")
        def _lookup() -> str:
            return "{}"

    try:
        register_plugin(
            Plugin(
                name="demo-overlay",
                vault_provider=VaultProvider(
                    id="demo_vault",
                    display_name="Demo External Archive",
                    is_configured=lambda: True,
                    register_mcp=_register_mcp,
                ),
            )
        )
        ext_server = build_server(service)
        instr = ext_server.instructions or ""
        assert "Demo External Archive" in instr
        assert "demo_vault_lookup" in instr
        async with create_client_server_memory_streams() as (client_streams, server_streams):
            lowlevel = ext_server._lowlevel_server
            async with anyio.create_task_group() as tg:
                tg.start_soon(
                    lowlevel.run,
                    server_streams[0],
                    server_streams[1],
                    lowlevel.create_initialization_options(),
                )
                async with ClientSession(*client_streams) as plugin_session:
                    init = await plugin_session.initialize()
                    assert "demo_vault_lookup" in (init.instructions or "")
                tg.cancel_scope.cancel()
    finally:
        reset_plugins()
