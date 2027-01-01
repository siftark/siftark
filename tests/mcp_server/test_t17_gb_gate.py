"""R03-T17 G-B 门禁：不依赖 UI 的人机协作全链验收（实际 MCP 协议）。

场景（执行包 T17 原文）：MCP 收藏→阶段状态→按范围搜索→目录→展开证据→
回答；另测缺执行器、缺云授权、需要登录、ASR 待批准、历史版本；
切断进程/连接后重启恢复（任务与缓存不重复派生或计费）。

验收硬项：用实际协议（ClientSession 内存 transport）记录完整结果；
Agent 能读到**长文末尾**证据；能报告未知/缺失（404/needs_*），而不是
仅凭首屏片段推断。全离线（MockTransport+假 provider）。
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
from mcp.client.session import ClientSession
from mcp.shared.memory import create_client_server_memory_streams

from siftark.service import ClipService, LibraryConfig
from siftark.service.actions import regenerate_summary
from siftark.summarize.evidence import SYSTEM_SEMANTIC_REVIEW

_LONG_PARAS = tuple(f"长文第 {i} 段：{'填充内容。' * 40}" for i in range(120))
_TAIL_MARKER = "长文末尾独有锚点凤麟洲"  # 末块证据锚
_VARIANT = {"v": 1}  # 重抓变体开关：内容变化才产生差分代（同文重抓会走 doc_id 复用）

#: anyio pytest 插件 strict 模式（test_server 同款）
pytestmark = pytest.mark.anyio


def _handler(request: httpx.Request) -> httpx.Response:
    html = (
        "<html><head><title>G-B 全链长文</title></head><body><article>"
        "<h1>G-B 结构标题</h1>"
        + "".join(f"<p>{p}（版本 {_VARIANT['v']}）</p>" for p in _LONG_PARAS)
        + f"<p>结论段：{_TAIL_MARKER}。</p>"
        "</article></body></html>"
    )
    return httpx.Response(200, text=html, headers={"content-type": "text/html"})


@pytest.fixture
def gb_service(tmp_path: Path) -> ClipService:
    return ClipService(
        LibraryConfig(tmp_path / "gb"), transport=httpx.MockTransport(_handler)
    )


@pytest.fixture
def gb_rid(gb_service: ClipService) -> str:
    result = gb_service.capture_url("https://93.184.216.34/gb-long")
    assert result.state == "completed"
    with gb_service.catalog_connection() as conn:
        return conn.execute("SELECT resource_id FROM resources LIMIT 1").fetchone()[
            "resource_id"
        ]


@pytest.fixture
def anyio_backend() -> str:  # conftest 已有同款；本模块独立声明避免依赖序
    return "asyncio"


@pytest.fixture
async def gb_session(gb_service: ClipService) -> AsyncIterator[ClientSession]:
    """连到 build_server(gb_service) 的内存 ClientSession（长文库绑定）。"""
    from siftark.mcp_server.server import build_server

    server = build_server(gb_service)
    async with create_client_server_memory_streams() as (client_streams, server_streams):
        lowlevel = server._lowlevel_server  # 私有访问仅限测试（conftest 同款）
        async with anyio.create_task_group() as tg:
            tg.start_soon(
                lowlevel.run,
                server_streams[0],
                server_streams[1],
                lowlevel.create_initialization_options(),
            )
            async with ClientSession(*client_streams) as client:
                await client.initialize()
                yield client
            tg.cancel_scope.cancel()


async def _call(session: ClientSession, name: str, arguments: dict) -> dict:
    result = await session.call_tool(name, arguments)
    if result.is_error:
        texts = [c.text for c in result.content if hasattr(c, "text")]
        pytest.fail(f"tool {name} returned error: {texts}")
    return json.loads(result.content[0].text)


async def _call_error(session: ClientSession, name: str, arguments: dict) -> str:
    result = await session.call_tool(name, arguments)
    assert result.is_error
    texts = [c.text for c in result.content if hasattr(c, "text")]
    return texts[0]


async def test_gb_full_chain_protocol(gb_session, gb_rid):
    """主链：状态→范围搜索→目录→分页读到末尾→展开邻接证据→单 span 复核。

    「Agent 能读到长文末尾证据」的硬验收：120+ 段长文翻页到尾页、
    命中末尾锚点、经 around 展开上下文。
    """
    status = await _call(gb_session, "get_capture_status", {"resource_id": gb_rid})
    assert status["stages"], "stages 超集字段在位"
    assert status["quality"], "quality 超集字段在位"

    found = await _call(
        gb_session, "search_library",
        {"query": _TAIL_MARKER, "filters": {"origins": "source"}},
    )
    assert found["total"] == 1, "末尾锚点必须可检索（不能只凭首屏）"
    hit = found["hits"][0]
    assert hit["doc_id"] and hit["kind"] == "paragraph"

    listed = await _call(
        gb_session, "list_resources", {"filters": {"platform": "web"}}
    )
    assert any(i["resource_id"] == gb_rid for i in listed["items"])
    outline = await _call(gb_session, "read_capture_outline", {"resource_id": gb_rid})
    assert outline["flat_blocks_count"] >= 120
    # 翻页到尾页：光标透传直至 next_cursor 消失（实际协议记录完整结果）
    cursor: str | None = None
    pages = 0
    tail_text_seen = False
    while True:
        args: dict[str, Any] = {"resource_id": gb_rid, "limit": 50}
        if cursor:
            args["cursor"] = cursor
        page = await _call(gb_session, "read_capture_documents", args)
        pages += 1
        if any(_TAIL_MARKER in b["text"] for b in page["blocks"]):
            tail_text_seen = True
        cursor = page.get("next_cursor")
        if not cursor:
            break
    assert pages >= 3 and tail_text_seen, "长文必须能逐页读到末尾证据"

    around = await _call(
        gb_session, "read_capture_documents",
        {"resource_id": gb_rid, "around_doc_id": hit["doc_id"],
         "before": 2, "after": 2},
    )
    # 末尾锚：after 侧自然收窄（首尾有界，无负索引）→ 2 前 + 锚 = 3
    assert len(around["blocks"]) == 3
    assert any(_TAIL_MARKER in b["text"] for b in around["blocks"])

    span = await _call(gb_session, "read_source_span", {"doc_id": hit["doc_id"]})
    assert _TAIL_MARKER in span["text"]
    assert span["origin"] == "source" and span["current"] is True
    # T17 审查 P0-1：契约 §4.1 定位三件套 + meta 必须在响应里
    assert isinstance(span["section"], list)
    assert isinstance(span["meta"], dict)
    assert "anchor" in span


async def test_gb_reports_unknown_and_missing_honestly(gb_session, gb_rid):
    """未知/缺失如实上报：404 类错误 + 明确文案，不凭首屏推断。"""
    msg = await _call_error(
        gb_session, "get_capture_status", {"resource_id": "01NOPE0000000000000000A"}
    )
    assert "不存在" in msg
    msg = await _call_error(
        gb_session, "read_source_span", {"doc_id": "01NOSUCHSPAN0000000000A"}
    )
    assert "doc_id 不存在" in msg
    msg = await _call_error(
        gb_session, "read_capture_documents",
        {"resource_id": gb_rid, "limit": 500},
    )
    assert "50" in msg  # 预算越界脱敏报错


async def test_gb_asr_awaiting_and_missing_executor(gb_session, gb_service, gb_rid):
    """ASR 待批准（MCP 通道 awaiting，零执行）+ 缺执行器（pending_worker）。"""
    from siftark.jobs import new_ulid
    from siftark.plugins import PlatformPlugin, Plugin, register_plugin, reset_plugins

    # Non-video article returns unsupported with zero pending rows created.
    art_asr = await _call(
        gb_session, "request_processing", {"resource_id": gb_rid, "actions": ["asr"]}
    )
    assert art_asr["results"][0]["status"] == "unsupported"

    register_plugin(
        Plugin(
            name="gb-local-asr",
            platforms=(
                PlatformPlugin(
                    id="gb_asr",
                    label="GB ASR",
                    source_kind="gb_asr",
                    is_video=True,
                    supports_local_asr=True,
                ),
            ),
        )
    )
    try:
        v_rid, v_cid = new_ulid(), new_ulid()
        with gb_service.catalog_connection() as conn:
            conn.execute(
                "INSERT INTO resources(resource_id, platform, native_id, content_type, title) "
                "VALUES (?, 'gb_asr', 'gb-vid-1', 'video', 'GB 测试视频')",
                (v_rid,),
            )
            conn.execute(
                "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at, "
                "access_state, adapter, adapter_revision, coverage_mode, coverage_complete, "
                "missing, dir) VALUES (?, ?, 'https://gb.example/v/1', "
                "'2026-12-31T00:00:00.000Z', 'public', 'gb_asr', '1', 'metadata_only', "
                "0, '[\"subtitle\"]', ?)",
                (v_cid, v_rid, f"objects/{v_rid}/captures/{v_cid}"),
            )
            conn.commit()
        asr = await _call(
            gb_session,
            "request_processing",
            {"resource_id": v_rid, "capture_id": v_cid, "actions": ["asr"]},
        )
        (entry,) = asr["results"]
        assert entry["status"] == "awaiting_human_confirmation"
        assert entry["action_id"]
        assert "request_id" not in entry
    finally:
        reset_plugins()

    proc = await _call(gb_session, "get_processing_status", {"resource_id": gb_rid})
    assert isinstance(proc["jobs"], list)
    # T17 审查 P1-4：pending_worker 判定逻辑必须被门禁触达——无执行器时
    # pending=True + 启动 hint（worker.pending_worker_status 全口径）
    worker = proc["pending_worker"]
    assert worker["pending_worker"] is True, "无存活执行器必须如实提示"
    assert worker["active_workers"] == 0
    assert "siftark worker" in (worker["hint"] or "")


async def test_gb_summarize_outcome_honest(gb_session, gb_service, gb_rid, monkeypatch):
    """request_processing summarize 的 ActionResult 如实转述（P1-5）。

    noop（有效摘要已存在）不得包装成 accepted；LLM 失败不得包装成功。
    """
    with gb_service.catalog_connection() as conn:
        rid_row = conn.execute("SELECT resource_id, capture_id FROM captures LIMIT 1").fetchone()  # noqa: E501
    assert rid_row is not None
    rid, cap = rid_row["resource_id"], rid_row["capture_id"]
    # 预置有效摘要 artifact（走 regenerate 首轮），随后经协议复跑 → noop
    with gb_service.catalog_connection() as conn:
        first = regenerate_summary(
            conn,
            library_root=gb_service.cfg.library_root,
            capture_id=cap,
            provider=_GbFakeProvider(),
        )
    assert first.ok
    payload = await _call(
        gb_session, "request_processing",
        {"resource_id": rid, "actions": ["summarize"]},
    )
    (entry,) = payload["results"]
    assert entry["action"] == "summarize"
    assert entry["status"] == "noop", "有效摘要已存在且未 fresh：如实 noop"
    assert "有效摘要已存在" in entry["message"]

    # fresh 重跑但 provider 抛 LlmError → error 如实（管道计费后上抛，
    # server 层 LlmError 分支收口；铁律 6：失败不包装成 accepted）
    def _fail(policy, transport=None):
        raise LlmErrorFixture("upstream_error")

    from siftark.summarize.llm import LlmError as LlmErrorFixture

    monkeypatch.setattr(
        "siftark.service.orchestrator.default_llm_provider", _fail
    )
    payload = await _call(
        gb_session, "request_processing",
        {"resource_id": rid, "actions": ["summarize"], "fresh": True},
    )
    (entry,) = payload["results"]
    assert entry["status"] in ("error", "failed"), "LLM 失败必须如实失败态"
    assert entry["status"] != "accepted"
    assert "LLM" in entry["message"] or "失败" in entry["message"]


async def test_gb_missing_cloud_auth_degrades_to_evidence_package(gb_session, gb_rid, monkeypatch):
    """缺云授权/LLM 不可用：问答降级证据包模式（answer_md=null 如实），不炸。"""
    from siftark.summarize.llm import LlmError

    def _fail(policy, transport=None):
        raise LlmError("endpoint_forbidden")  # 合法类别（白名单拒绝）

    monkeypatch.setattr(
        "siftark.service.orchestrator.default_llm_provider", _fail
    )
    payload = await _call(gb_session, "ask_library", {"question": "长文第 1 段"})
    # 降级形态：answer_md 为 None（LLM 不可用如实），但证据包仍在
    # （T17 审查 P1-3：区分「降级证据包」与「零命中」——长文在库必命中）
    assert payload["answer_md"] is None
    assert payload["evidence"], "降级≠零命中：本地检索证据包必须照常返回"


def test_gb_needs_login_reported_not_faked(tmp_path: Path):
    """需要登录：如实 needs_login/needs_client + 下一步，不包装成功。"""

    def login_wall(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text="<html><body>请登录后查看</body></html>",
            headers={"content-type": "text/html"},
        )

    svc = ClipService(
        LibraryConfig(tmp_path / "loginwall"),
        transport=httpx.MockTransport(login_wall),
    )
    result = svc.capture_url("https://93.184.216.34/loginwall")
    assert result.state in (
        "needs_login", "needs_client", "unavailable", "empty_shell",
    )
    assert result.next_action  # 有下一步指引，非静默


async def test_gb_historical_version_readable(gb_session, gb_service, gb_rid):
    """历史版本：同一 capture 上重建两代（差分形态）后，旧 doc_id 经协议读
    仍指旧文本+current=false（write_blocks 基差切换=T07 确定性两代构造）。"""
    from siftark.contracts import ContentBlock
    from siftark.service.indexing import write_blocks

    with gb_service.catalog_connection() as conn:
        cap = conn.execute("SELECT capture_id FROM captures WHERE resource_id=? ORDER BY captured_at DESC LIMIT 1", (gb_rid,)).fetchone()["capture_id"]  # noqa: E501
        old_doc = conn.execute("SELECT doc_id FROM documents WHERE capture_id=? ORDER BY ord LIMIT 1", (cap,)).fetchone()["doc_id"]  # noqa: E501
        v2 = tuple(
            ContentBlock(text=f"第二代文本块 {i}。", kind="paragraph", ord=i)
            for i in range(3)
        )
        conn.execute("BEGIN")
        write_blocks(conn, cap, v2, basis="extract-v2:gb-test")
        conn.commit()
    span = await _call(gb_session, "read_source_span", {"doc_id": old_doc})
    assert span["current"] is False, "旧 doc_id 必须带历史标注"
    assert span["revision"] is not None
    assert "历史版本" in (span.get("version_note") or "")


class _GbFakeProvider:
    """离线假 LLM：提取（引文取证据首块真文）→ 整合（透传提取结果）→ 复核放行。

    ``calls`` 计数 complete 调用（P1-2：缓存命中轮必须零调用）。整合调用
    的 user 是要点 JSON 而非 ``[doc:]`` 原文行——首轮实现误把整合提示里
    的 JSON 示例当正文解析导致 citation_failed（测试自身 bug，非管道）。
    """

    provider_name = "fake"

    def __init__(self, policy=None, *, transport=None, **_kw) -> None:
        del policy, transport
        self.calls = 0
        self._extracted: str | None = None

    def complete(self, system: str, user: str, *, timeout_s: float = 600) -> str:
        del timeout_s
        self.calls += 1
        if system == SYSTEM_SEMANTIC_REVIEW:
            from siftark.summarize.evidence import semantic_review_keys

            items = [
                {"key": key, "faithful": "yes", "reason": "脚本化放行"}
                for key in semantic_review_keys(user)
            ]
            return json.dumps({"items": items}, ensure_ascii=False)
        if "文章段落开始" in user:
            marker = "[doc:"
            start = user.index(marker) + len(marker)
            doc_id = user[start : user.index("]", start)]
            text_start = user.index("]", start) + 2
            text_end = user.find("\n", text_start)
            quote = user[text_start : text_end if text_end > 0 else len(user)][:30]
            payload = json.dumps(
                {
                    "one_line": "长文首段要点。",
                    "points": [
                        {"point": "首段陈述填充内容。", "doc_id": doc_id, "quote": quote}
                    ],
                },
                ensure_ascii=False,
            )
            self._extracted = payload
            return payload
        # 整合调用：透传首轮提取结果（单批场景合并=原样）
        return self._extracted or json.dumps(
            {"one_line": "长文首段要点。", "points": []}, ensure_ascii=False
        )

    def caps(self):
        from siftark.summarize.llm import LlmCaps

        return LlmCaps(
            provider_name=self.provider_name, endpoint="fake://local", model_id="fake-llm-1"
        )


def test_gb_restart_no_duplicate_billing(gb_service, gb_rid):
    """切断（close 连接）→ 重启（新连接）：任务不重复派生、缓存命中零新计费。"""
    with gb_service.catalog_connection() as conn:
        cap = conn.execute("SELECT capture_id FROM captures WHERE resource_id=? ORDER BY captured_at DESC LIMIT 1", (gb_rid,)).fetchone()["capture_id"]  # noqa: E501
    first_provider = _GbFakeProvider()
    with gb_service.catalog_connection() as conn:
        first = regenerate_summary(
            conn,
            library_root=gb_service.cfg.library_root,
            capture_id=cap,
            provider=first_provider,
        )
    assert first.ok
    assert first_provider.calls >= 1, "首轮必须有真实计费调用"
    # 「重启」后新连接读：计费已落账（≥1），阶段任务恰一条
    with gb_service.catalog_connection() as conn:
        row = conn.execute("SELECT cost_calls FROM jobs WHERE kind='summarize' AND capture_id=?", (cap,)).fetchone()  # noqa: E501
        assert row is not None and row["cost_calls"] >= 1, "计费已落账"
        n_jobs = conn.execute("SELECT COUNT(*) FROM jobs WHERE kind='summarize' AND capture_id=?", (cap,)).fetchone()[0]  # noqa: E501
        assert n_jobs == 1, "不重复派生阶段任务"
        cost_after_first = row["cost_calls"]
    # 缓存命中重跑（新连接=重启后）：noop 语义 + 计费不增 + provider 零调用
    # （T17 审查 P1-2：ok=True 对 noop 也成立，必须三重断言区分）
    second_provider = _GbFakeProvider()
    with gb_service.catalog_connection() as conn:
        second = regenerate_summary(
            conn,
            library_root=gb_service.cfg.library_root,
            capture_id=cap,
            provider=second_provider,
        )
        cost_after_second = conn.execute(
            "SELECT cost_calls FROM jobs WHERE kind='summarize' AND capture_id=?", (cap,)
        ).fetchone()["cost_calls"]
    assert second.action_status.value == "noop", "有效摘要存在且未 fresh 必须 noop"
    assert second_provider.calls == 0, "缓存命中轮零 LLM 调用"
    assert cost_after_second == cost_after_first, "缓存命中轮零新计费"
