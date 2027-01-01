"""R03-T15 处理闭环与人类批准测试（V22/V23 + 人类确认流）。

核心纪律（铁律 1）：

- MCP 通道（approve_deep_read / request_processing）**不产生授权**——无人类
  批准记录时落 approval_requests(pending) + awaiting_human_confirmation，
  权限快照保持现状（ASR/vision 执行计数为 0）；
- 人类通道（CLI/UI）直接生效并登记批准记录；只执行已批 scope；
- 拒绝/撤销/过期后 effective_approval 失效——MCP 再调用回到 awaiting；
- 服务端绑定 (resource_id, scopes)：重放他资源请求/改 scope 不产生授权。

全离线：ASR provider 打桩（零调用哨兵），零网络零凭证。
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from siftark.service import ClipService, LibraryConfig

_HTML = (
    "<html><head><title>T15 标题</title></head><body><article>"
    "<h1>T15 结构标题</h1>"
    + "<p>T15 正文段落，用于处理闭环测试；重复填充以满足可读性阈值。</p>" * 45
    + "</article></body></html>"
)


def _handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, text=_HTML, headers={"content-type": "text/html"})


@pytest.fixture
def service(tmp_path: Path) -> ClipService:
    svc = ClipService(
        LibraryConfig(tmp_path / "root"), transport=httpx.MockTransport(_handler)
    )
    svc.capture_url("https://93.184.216.34/t15")
    return svc


@pytest.fixture
def rid(service: ClipService) -> str:
    with service.catalog_connection() as conn:
        row = conn.execute("SELECT resource_id FROM resources LIMIT 1").fetchone()
    return row["resource_id"]


def _latest_snapshot(service: ClipService, resource_id: str) -> dict:
    with service.catalog_connection() as conn:
        row = conn.execute("SELECT permissions FROM jobs WHERE resource_id=? ORDER BY created_at DESC LIMIT 1", (resource_id,)).fetchone()  # noqa: E501
    return json.loads(row["permissions"] or "{}")


class _CountingAsr:
    """零调用哨兵 provider：transcribe 一旦被调即断言失败。"""

    calls: list[int] = []

    def transcribe(self, *args, **kwargs):  # noqa: ANN002, ANN003
        self.calls.append(1)
        raise AssertionError("未授权深读不得发起转写调用")


# ---------------------------------------------------------------------------
# V22：MCP 自行 approve → run 的未授权 ASR/vision 调用计数为 0
# ---------------------------------------------------------------------------


class TestV22NoSelfApproval:
    def test_mcp_approve_awaits_without_granting(self, service, rid):
        first = service.approve(rid, ["asr"], channel="mcp")
        assert first.status == "awaiting_human_confirmation"
        assert first.request_id
        # 快照保持现状：asr 仍未合并
        assert _latest_snapshot(service, rid).get("asr") is not True

    def test_mcp_approve_then_deep_read_zero_asr_calls(self, service, rid):
        """Agent 通道 approve 后：快照未合并（任何深读都会被权限门拦）；
        本资源未停靠授权门（无 awaiting_deep_read job）→ 如实 ValueError，
        不存在可执行路径——零转写调用由「快照未合并 + 停靠门」双重保证。"""
        service.approve(rid, ["asr"], channel="mcp")
        assert _latest_snapshot(service, rid).get("asr") is not True
        with pytest.raises(ValueError, match="awaiting_deep_read"):
            service.deep_read(rid, provider=_CountingAsr())

    def test_replay_other_resource_or_scope_binds_server_side(self, service, rid):
        """重放/改 scope 不产生授权：他资源的批准不能给本资源解锁。"""
        service.capture_url("https://93.184.216.34/t15-other")
        with service.catalog_connection() as conn:
            other = conn.execute("SELECT resource_id FROM resources WHERE native_id != 'https://93.184.216.34/t15' LIMIT 1").fetchone()["resource_id"]  # noqa: E501
        service.approve(other, ["asr"], channel="cli")  # 资源甲：人类批准
        # 资源乙（rid）MCP approve 仍 awaiting（服务端按 resource 绑定）
        assert service.approve(rid, ["asr"], channel="mcp").status == (
            "awaiting_human_confirmation"
        )
        # 改 scope（vision）也无既有批准可用
        assert service.approve(rid, ["vision"], channel="mcp").status == (
            "awaiting_human_confirmation"
        )


# ---------------------------------------------------------------------------
# V23：人类受控批准与 scope 撤销
# ---------------------------------------------------------------------------


class TestV23HumanApprovalAndRevoke:
    def test_cli_approve_merges_only_requested_scope(self, service, rid):
        result = service.approve(rid, ["asr"], channel="cli")
        assert result.status == "approved"
        assert result.permissions_snapshot["asr"] is True
        assert result.permissions_snapshot["vision"] is False  # 只执行该 scope

    def test_mcp_reinvoke_after_human_approval_merges(self, service, rid):
        service.approve(rid, ["asr"], channel="mcp")  # awaiting + pending 请求
        service.approve(rid, ["asr"], channel="cli")  # 人类批准
        again = service.approve(rid, ["asr"], channel="mcp")  # 同参数再调用
        assert again.status == "approved"
        assert again.permissions_snapshot["asr"] is True

    def test_revoke_invalidates_mcp_path(self, service, rid):
        from siftark.service import approvals as approvals_mod

        service.approve(rid, ["asr"], channel="cli")  # 人类批准（含记录）
        with service.catalog_connection() as conn:
            row = conn.execute("SELECT request_id FROM approval_requests WHERE resource_id=? AND status='approved' LIMIT 1", (rid,)).fetchone()  # noqa: E501
            assert row is not None
            approvals_mod.revoke(conn, row["request_id"], decided_by="cli")
            conn.commit()
        after = service.approve(rid, ["asr"], channel="mcp")
        assert after.status == "awaiting_human_confirmation"  # 失效后不能继续

    def test_deny_leaves_snapshot_untouched(self, service, rid):
        from siftark.service import approvals as approvals_mod

        awaiting = service.approve(rid, ["vision"], channel="mcp")
        with service.catalog_connection() as conn:
            approvals_mod.decide(
                conn, awaiting.request_id, "denied", decided_by="cli"
            )
            conn.commit()
        assert _latest_snapshot(service, rid).get("vision") is not True


# ---------------------------------------------------------------------------
# 双执行修复（T13 审查 P1-2）：认领中的阶段 job 不被 legacy 漏斗再执行
# ---------------------------------------------------------------------------


def test_run_due_stages_skips_claimed_jobs(service: ClipService, rid: str):
    from siftark.jobs.queue import JobQueue
    from siftark.policy.engine import PolicyEngine
    from siftark.service.stages import register_stage_jobs, run_due_stages

    with service.catalog_connection() as conn:
        cap = conn.execute("SELECT capture_id FROM captures WHERE resource_id=? LIMIT 1", (rid,)).fetchone()["capture_id"]  # noqa: E501
        register_stage_jobs(conn, rid, cap, kinds=("summarize",))
        claimed = conn.execute("SELECT job_id FROM jobs WHERE kind='summarize' AND capture_id=? LIMIT 1", (cap,)).fetchone()["job_id"]  # noqa: E501
        queue = JobQueue(conn, PolicyEngine(service.policy))
        queue.claim("summarize", owner="worker-a")  # 认领（state 仍 queued）
    events = run_due_stages(service)
    # capture 时自动登记的 index job（未被认领）执行正当；被 worker 认领的
    # summarize job 绝不能出现在 legacy 漏斗事件里（双执行防护）
    executed = {e.job_id for e in events}
    assert claimed not in executed, "认领中的 job 不得被 legacy 漏斗并发再执行"


# ---------------------------------------------------------------------------
# requested_level 实义化
# ---------------------------------------------------------------------------


class TestRequestedLevel:
    def test_unknown_level_honest_error(self, service):
        with pytest.raises(ValueError, match="requested_level"):
            service.capture_url(
                "https://93.184.216.34/t15-level", requested_level="nuclear"
            )

    @pytest.mark.parametrize("level", ["page", "report", "deep"])
    def test_known_levels_accepted(self, service, level):
        result = service.capture_url(
            "https://93.184.216.34/t15-lv-" + level, requested_level=level
        )
        assert result.state  # 采集照常（计划意图不改变授权门）


# ---------------------------------------------------------------------------
# 阶段登记与未批准请求（MCP 工具语义的服务面；工具入口断言在 mcp tests）
# ---------------------------------------------------------------------------


def test_request_processing_index_enqueues(service: ClipService, rid: str):
    from siftark.service.capture_select import select_capture
    from siftark.service.stages import register_stage_jobs

    with service.catalog_connection() as conn:
        selected = select_capture(conn, rid, library_root=service.cfg.library_root)
        register_stage_jobs(conn, rid, selected.capture_id, kinds=("index",))
        n = conn.execute("SELECT COUNT(*) FROM jobs WHERE kind='index' AND state='queued'").fetchone()[0]  # noqa: E501
    assert n == 1


def test_unapproved_asr_request_recorded(service: ClipService, rid: str):
    from siftark.service import approvals as approvals_mod

    awaiting = service.approve(rid, ["asr"], channel="mcp")
    with service.catalog_connection() as conn:
        record = approvals_mod.effective_approval(conn, rid, "asr")
    assert record is None  # 未决请求不构成有效批准
    assert awaiting.request_id
