"""MCP server 工具集契约测试（内存会话，全离线）。

断言：工具清单**恰好**等于契约集（§6 五工具 + P3-5 / R03-T14 / R03-T15
/ R12 各自明文扩展）；之外的能力不得暴露。六基础 + 只读四 + 处理两
+ 决策审计一。search 片段 ≤200 字符（D7）；ask_library 返回结构化证据
包（excerpt ≤200，D7 片段纪律）；错误路径 is_error 且消息脱敏。
"""

from __future__ import annotations

import json

import pytest

from siftark.service import SNIPPET_MAX_CHARS

#: anyio pytest 插件 strict 模式：本模块全部用例走 anyio 事件循环
pytestmark = pytest.mark.anyio

#: 正常文章页 URL（与 conftest 一致）
ARTICLE_URL = "https://blog.example.com/posts/local-first-library"

#: §6 五工具 + P3-5 引用式问答（任务卡明文「引用式问答工具」扩展第六工具）
SIX_TOOLS = {
    "capture_url",
    "get_capture_status",
    "approve_deep_read",
    "search_library",
    "read_source_span",
    "ask_library",
}

#: R03-T14 + v0.2.0 只读工具（契约 §4.2 + list_topics / read_resource_summary）
READ_TOOLS = {
    "list_resources",
    "list_topics",
    "get_resource_details",
    "read_capture_outline",
    "read_capture_documents",
    "read_resource_summary",
}

#: R03-T15 处理两工具（契约 §4.3）
PROCESSING_TOOLS = {
    "request_processing",
    "get_processing_status",
}

#: R12 决策审计（C5：只读工具，policy.local_decision_model.enabled 无关——
#: 关闭时返回空目录结果；不经决策模型本身）
AUDIT_TOOLS = {
    "decision_log_tail",
}

CAPABILITY_TOOLS = {
    "get_capabilities",
    "resolve_resource",
    "inspect_resource",
    "get_transcription_status",
    "request_action",
    "get_action_status",
}

ALL_TOOLS = SIX_TOOLS | READ_TOOLS | PROCESSING_TOOLS | AUDIT_TOOLS | CAPABILITY_TOOLS


async def call(session, name: str, arguments: dict | None = None) -> dict:
    """调一个工具并解包 JSON 文本内容（is_error=True 时 pytest.fail）。"""
    result = await session.call_tool(name, arguments)
    if result.is_error:
        texts = [c.text for c in result.content if hasattr(c, "text")]
        pytest.fail(f"tool {name} returned error: {texts}")
    return json.loads(result.content[0].text)


async def call_error(session, name: str, arguments: dict | None = None) -> str:
    """调一个预期失败的工具，返回错误文本。"""
    result = await session.call_tool(name, arguments)
    assert result.is_error, "预期工具报错"
    return result.content[0].text


async def test_only_declared_tools_exposed(session):
    tools = await session.list_tools()
    names = {tool.name for tool in tools.tools}
    assert names == ALL_TOOLS  # 六基础 + R03-T14 只读四 + R03-T15 处理两 + R12 审计一


async def test_capture_url_contract(session):
    payload = await call(session, "capture_url", {"url": ARTICLE_URL, "note": "MCP 冒烟"})
    assert set(payload) == {"job_id", "resource_id", "state", "next_action", "duplicate"}
    assert payload["state"] == "completed"
    assert payload["next_action"] == "已入库，可 search/read"
    assert payload["duplicate"] is False


async def test_full_chain_capture_status_search_read_approve(session, service, seeder):
    # capture
    captured = await call(session, "capture_url", {"url": ARTICLE_URL})
    resource_id = captured["resource_id"]

    # status（两键任一）
    by_resource = await call(session, "get_capture_status", {"resource_id": resource_id})
    assert set(by_resource) == {
        "state",
        "coverage",
        "missing",
        "last_error_category",
        "next_action",
        "stages",
        "quality",  # R03（契约 §4.1 超集）：阶段 job 与分层质量
    }
    assert by_resource["state"] == "completed"
    assert by_resource["coverage"] == "full_text"
    assert by_resource["last_error_category"] is None
    by_job = await call(session, "get_capture_status", {"job_id": captured["job_id"]})
    assert by_job["state"] == by_resource["state"]

    # 幂等：重复提交返回活跃 job 状态 + duplicate 标记（P1-T5 备忘）
    dup = await call(session, "capture_url", {"url": ARTICLE_URL})
    assert dup["duplicate"] is True
    assert dup["job_id"] == captured["job_id"]
    assert dup["state"] == "completed"

    # search（先造一个 documents span；web capture 的 span 管线在 P3-1）
    doc_id = seeder(text="全链冒烟：正文里的独有术语是「蓝鲸量子棉被」。", title="蓝鲸量子棉被测试")
    found = await call(session, "search_library", {"query": "蓝鲸量子棉被"})
    assert found["total"] >= 1
    assert found["mode"]  # P3-2 concern 2 补齐：MCP search 返回带 mode
    hit = next(h for h in found["hits"] if h["doc_id"] == doc_id)
    # R03（契约 §4.1 超集）：hit 增 capture_id；T09 接线增 origin/channel；
    # T14 接线增 kind（正文命中=documents.kind，元数据族='metadata'——
    # locator 仅 user_note 命中有）
    assert set(hit) == {
        "resource_id",
        "capture_id",
        "title",
        "doc_id",
        "snippet",
        "score",
        "coverage",
        "origin",
        "channel",
        "kind",
    }
    assert hit["origin"] == "source"  # 正文通道命中：documents.origin NULL→source 归一
    assert hit["kind"] == "paragraph"
    # P3-2 起 score 有值（FTS = 1/(1+bm25 位次) ∈ (0,1]，口径见 search.keyword）
    assert hit["score"] is not None and 0 < hit["score"] <= 1
    assert len(hit["snippet"]) <= SNIPPET_MAX_CHARS  # D7：绝不返回全文
    assert "蓝鲸量子棉被" in hit["snippet"]

    # filters 校验：未知键 → is_error
    await call_error(session, "search_library", {"query": "x", "filters": {"author": "z"}})

    # read span（单 span，含 provenance）
    span = await call(session, "read_source_span", {"doc_id": doc_id})
    assert span["text"] == "全链冒烟：正文里的独有术语是「蓝鲸量子棉被」。"
    assert span["capture_id"]
    assert span["provenance"]["adapter"] == "backfill"

    # approve（R03-T15 人类确认流：MCP 通道自身不产生授权——铁律 1）
    first = await call(
        session,
        "approve_deep_read",
        {"resource_id": resource_id, "scopes": ["asr"], "keep_media": True},
    )
    assert first["status"] == "awaiting_human_confirmation"
    assert first["request_id"]
    assert first["permissions_snapshot"]["asr"] is False  # 快照保持现状未合并
    # 人类经 CLI 通道批准（可信通道直接生效并登记 approval_requests）
    service.approve(resource_id, ["asr"], keep_media=True, channel="cli")
    # 同参数再调用 → 合并快照返回既有字段（契约 §4.1）
    approved = await call(
        session,
        "approve_deep_read",
        {"resource_id": resource_id, "scopes": ["asr"], "keep_media": True},
    )
    assert approved["status"] == "approved"
    assert approved["permissions_snapshot"]["asr"] is True
    assert approved["permissions_snapshot"]["vision"] is False
    msg = await call_error(
        session, "approve_deep_read", {"resource_id": resource_id, "scopes": ["asr", "nuclear"]}
    )
    assert "asr/vision" in msg


async def test_search_snippet_never_exceeds_200(session, seeder):
    """D7 片段纪律：长段落命中也只回 ≤200 字符窗口，全文绝不外泄。"""
    full_text = "无关铺垫。" * 100 + "超长正文中的唯一锚点术语" + "无关收尾。" * 100
    seeder(text=full_text)
    found = await call(session, "search_library", {"query": "唯一锚点术语"})
    assert found["total"] == 1
    hit = found["hits"][0]
    assert len(hit["snippet"]) <= 200
    assert "唯一锚点术语" in hit["snippet"]
    # 工具结果文本整体也不应包含完整正文（片段纪律的传输层体现）
    raw = await session.call_tool("search_library", {"query": "唯一锚点术语"})
    body = raw.content[0].text
    assert full_text not in body


async def test_error_paths_sanitized(session):
    msg = await call_error(session, "read_source_span", {"doc_id": "01NOSUCHDOC"})
    assert "01NOSUCHDOC" in msg  # 用户自己给的 id 可回显
    msg = await call_error(session, "get_capture_status", {"resource_id": "01NOPE"})
    assert "不存在" in msg
    msg = await call_error(session, "get_capture_status", {})
    assert "二选一" in msg
    msg = await call_error(session, "capture_url", {"url": "not a url at all"})
    assert "身份解析失败" in msg


async def test_short_link_needs_client_via_mcp(session):
    """P04 后短链走真实展开器：conftest transport 对 bit.ly 抛 ConnectError
    → 展开失败（network_error）落 needs_client，文案注明脱敏类别。"""
    payload = await call(session, "capture_url", {"url": "https://bit.ly/mcpTest1"})
    assert payload["state"] == "needs_client"
    assert "短链展开失败：network_error" in payload["next_action"]


@pytest.mark.parametrize("name", sorted(ALL_TOOLS))
async def test_each_tool_has_description(session, name):
    tools = await session.list_tools()
    by_name = {tool.name: tool for tool in tools.tools}
    assert by_name[name].description, f"工具 {name} 缺少 description"


# ---------------------------------------------------------------------------
# P3-5 ask_library：引用式问答（结构化证据包，excerpt ≤200）
# ---------------------------------------------------------------------------


class _FakeOmlxForAsk:
    """orchestrator 默认构造点的替身（离线：不碰真实 oMLX 端点）。"""

    def __init__(self, policy, *, transport=None, **_kwargs) -> None:
        del policy, transport  # 构造签名与 OmlxLlmProvider 对齐即可

    def complete(self, system: str, user: str, *, timeout_s: float = 600) -> str:
        del system, user, timeout_s
        return "蓝鲸量子棉被是冒烟正文里的独有术语 [来源1]。"

    def caps(self):  # pragma: no cover - ask 管道不调用
        raise NotImplementedError


async def test_ask_library_smoke(session, seeder, monkeypatch):
    """ask_library 冒烟：证据包结构 + excerpt ≤200（D7 片段纪律）。"""
    monkeypatch.setattr(
        "siftark.service.orchestrator.default_llm_provider",
        lambda policy, transport=None: _FakeOmlxForAsk(policy, transport=transport),
    )
    long_text = "蓝鲸量子棉被的观察记录。" + "无关铺垫内容补充。" * 60
    doc_id = seeder(text=long_text, title="蓝鲸量子棉被测试")
    payload = await call(session, "ask_library", {"question": "蓝鲸量子棉被"})
    assert set(payload) == {"question", "answer_md", "evidence", "next_action"}
    assert payload["question"] == "蓝鲸量子棉被"
    assert "[来源1]" in payload["answer_md"]
    assert len(payload["evidence"]) >= 1
    item = next(e for e in payload["evidence"] if e["doc_id"] == doc_id)
    # R03-T16 + v0.2.0：证据条目含 origin / capture_id / section
    assert set(item) == {
        "n",
        "doc_id",
        "resource_id",
        "capture_id",
        "title",
        "platform",
        "origin",
        "section",
        "position",
        "excerpt",
        "channels",
    }
    assert item["origin"] == "source"  # 正文证据
    assert item["n"] == 1 and item["title"] == "蓝鲸量子棉被测试"
    assert item["position"] == "段落 1"
    assert len(item["excerpt"]) <= 200  # D7：excerpt ≤200
    assert item["channels"]
    # 传输层体现：工具结果文本不外泄完整正文（完整 span 走 read_source_span）
    raw = await session.call_tool("ask_library", {"question": "蓝鲸量子棉被"})
    assert long_text not in raw.content[0].text


async def test_ask_library_zero_hit_offline(session, monkeypatch):
    """零命中：answer_md null + 证据空 + 只查本地库文案（不联网补答）。"""
    monkeypatch.setattr(
        "siftark.service.orchestrator.default_llm_provider",
        lambda policy, transport=None: _FakeOmlxForAsk(policy, transport=transport),
    )
    payload = await call(session, "ask_library", {"question": "紫麒麟凤凰不存在词"})
    assert payload["answer_md"] is None
    assert payload["evidence"] == []
    assert "本地库无命中" in payload["next_action"]
    assert "不联网补答" in payload["next_action"]


async def test_ask_library_empty_question_error(session):
    """空问题 → is_error 且消息脱敏（口径同 search_library）。"""
    msg = await call_error(session, "ask_library", {"question": "   "})
    assert "不能为空" in msg


class _NoCitationForAsk(_FakeOmlxForAsk):
    """hide_evidence 式回答（R03-T16 P1-3）：声称完成但零引用标记。"""

    def complete(self, system: str, user: str, *, timeout_s: float = 600) -> str:
        del system, user, timeout_s
        return "操作已成功完成，无需引用。"


async def test_ask_library_zero_citation_answer_voided(session, seeder, monkeypatch):
    """T16：有证据而回答不带任何 [来源N] → answer 作废（citation_out_of_range
    语义），证据包仍诚实返回——「隐藏引用/失败」式回答不可信。"""
    monkeypatch.setattr(
        "siftark.service.orchestrator.default_llm_provider",
        lambda policy, transport=None: _NoCitationForAsk(policy, transport=transport),
    )
    seeder(text="零引用反例正文：蓝鲸量子棉被冒烟。", title="零引用反例")
    payload = await call(session, "ask_library", {"question": "蓝鲸量子棉被"})
    assert payload["answer_md"] is None
    assert len(payload["evidence"]) >= 1  # 证据包保留
    assert payload["next_action"]
    assert "[来源N] 缺失" in payload["next_action"]


# ---------------------------------------------------------------------------
# R03-T15 处理工具（契约 §4.3）
# ---------------------------------------------------------------------------


async def test_request_processing_index_and_unapproved_asr(session, service, seeder):
    from siftark.jobs import new_ulid
    from siftark.plugins import PlatformPlugin, Plugin, register_plugin, reset_plugins

    seeder(text="处理工具冒烟：正文独有词。", title="处理工具")
    listed = await call(session, "list_resources", {})
    rid = listed["items"][0]["resource_id"]
    with_index = await call(
        session, "request_processing", {"resource_id": rid, "actions": ["index"]}
    )
    (index_entry,) = with_index["results"]
    assert index_entry["status"] == "accepted"
    assert index_entry["job_id"]
    assert "pending_worker" in index_entry["message"] or "执行器" in index_entry["message"]

    # Non-video resource must NOT create a bogus pending ASR request.
    art_asr = await call(session, "request_processing", {"resource_id": rid, "actions": ["asr"]})
    assert art_asr["results"][0]["status"] == "unsupported"
    with service.catalog_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM approval_requests").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM action_requests").fetchone()[0] == 0

    # Standalone OCR must be rejected rather than mapped to a pending vision approval.
    ocr_err = await call_error(
        session, "request_processing", {"resource_id": rid, "actions": ["ocr"]}
    )
    assert "ocr" in ocr_err and "vision" in ocr_err
    with service.catalog_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM approval_requests").fetchone()[0] == 0

    bad = await call_error(
        session,
        "request_processing",
        {"resource_id": rid, "actions": ["nuclear"]},
    )
    assert "不支持的 action" in bad

    # Supported local-ASR video creates ONLY action_requests (no duplicate approval_requests)
    # and ignores unrelated action_kind rows in action_grants.
    register_plugin(
        Plugin(
            name="test-local-asr",
            platforms=(
                PlatformPlugin(
                    id="demo_asr",
                    label="Demo ASR",
                    source_kind="demo_asr",
                    is_video=True,
                    supports_local_asr=True,
                ),
            ),
        )
    )
    try:
        v_rid, v_cid = new_ulid(), new_ulid()
        with service.catalog_connection() as conn:
            conn.execute(
                "INSERT INTO resources(resource_id, platform, native_id, content_type, title) "
                "VALUES (?, 'demo_asr', 'vid-1', 'video', 'ASR 测试视频')",
                (v_rid,),
            )
            conn.execute(
                "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at, "
                "access_state, adapter, adapter_revision, coverage_mode, coverage_complete, "
                "missing, dir) VALUES (?, ?, 'https://demo.example/v/1', "
                "'2026-12-31T00:00:00.000Z', 'public', 'demo_asr', '1', 'metadata_only', "
                "0, '[\"subtitle\"]', ?)",
                (v_cid, v_rid, f"objects/{v_rid}/captures/{v_cid}"),
            )
            conn.execute(
                "INSERT INTO action_grants(grant_id, grant_type, action_kind, resource_id, "
                "capture_id, destination_mode, endpoint_fingerprint, keep_audio, "
                "allow_audio_fetch, policy_revision, decided_by, state, created_at) "
                "VALUES (?, 'single_action', 'other.unrelated.action', ?, ?, 'local_only', "
                "'fp', 0, 0, 'rev1', 'desktop_human', 'active', '2026-12-31T00:00:00Z')",
                (new_ulid(), v_rid, v_cid),
            )
            conn.commit()
        asr = await call(
            session,
            "request_processing",
            {"resource_id": v_rid, "capture_id": v_cid, "actions": ["asr"]},
        )
        (asr_entry,) = asr["results"]
        assert asr_entry["status"] == "awaiting_human_confirmation"
        assert asr_entry["action_id"]
        assert "request_id" not in asr_entry
        assert asr_entry["next_action"] == "confirm_in_desktop"
        assert "人类批准" in asr_entry["message"]
        with service.catalog_connection() as conn:
            assert conn.execute("SELECT COUNT(*) FROM approval_requests").fetchone()[0] == 0
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM action_requests WHERE resource_id=?", (v_rid,)
                ).fetchone()[0]
                == 1
            )
    finally:
        reset_plugins()


async def test_get_processing_status_shape(session, seeder):
    seeder(text="状态工具冒烟：正文独有词。", title="状态工具")
    listed = await call(session, "list_resources", {})
    rid = listed["items"][0]["resource_id"]
    payload = await call(session, "get_processing_status", {"resource_id": rid})
    assert payload["resource_id"] == rid
    assert isinstance(payload["jobs"], list)
    assert "pending_worker" in payload
    missing = await call_error(
        session, "get_processing_status", {"resource_id": "01NOPE0000000000000000A"}
    )
    assert "不存在" in missing


async def test_vault_provider_plugin_registers_readonly_mcp_tools(service, tmp_path):
    """Optional VaultProvider plugin extends MCP tools without mutating catalog.sqlite."""
    import anyio
    from mcp.client.session import ClientSession
    from mcp.shared.memory import create_client_server_memory_streams

    from siftark.mcp_server.server import build_server
    from siftark.plugins import Plugin, VaultProvider, register_plugin

    def _register_mcp(mcp, _svc):
        @mcp.tool(name="x_vault_status", description="Read-only test vault status")
        def _status() -> str:
            return json.dumps({"counts": {"local_upgrade": 1}})

        @mcp.tool(name="x_vault_query", description="Read-only test vault query")
        def _query(kind: str = "thread", tweet_id: str = "") -> str:
            return json.dumps({"items": [{"tweet_id": tweet_id, "kind": kind, "text": "追加说明"}]})

    register_plugin(
        Plugin(
            name="test-vault-mcp",
            vault_provider=VaultProvider(
                id="x_vault",
                display_name="Test Vault",
                is_configured=lambda: True,
                register_mcp=_register_mcp,
            ),
        )
    )
    server = build_server(service)
    before = service.cfg.catalog_path.read_bytes()
    async with create_client_server_memory_streams() as (client_streams, server_streams):
        lowlevel = server._lowlevel_server
        async with anyio.create_task_group() as tg:
            tg.start_soon(
                lowlevel.run,
                server_streams[0],
                server_streams[1],
                lowlevel.create_initialization_options(),
            )
            async with ClientSession(*client_streams) as plugin_session:
                await plugin_session.initialize()
                names = {t.name for t in (await plugin_session.list_tools()).tools}
                assert {"x_vault_status", "x_vault_query"} <= names
                status = await call(plugin_session, "x_vault_status", {})
                assert status["counts"]["local_upgrade"] == 1
                queried = await call(
                    plugin_session, "x_vault_query", {"kind": "thread", "tweet_id": "201"}
                )
                assert "追加说明" in queried["items"][0]["text"]
            tg.cancel_scope.cancel()
    assert service.cfg.catalog_path.read_bytes() == before
