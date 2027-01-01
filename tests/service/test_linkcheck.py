"""手动链接检查测试（任务卡 R02-T18）：全离线 MockTransport，零网络。

覆盖任务卡验收的 fixture 全景：2xx HEAD / 405 回退 GET / 404 / 403（不能
断定）/ 429 / 5xx / 重定向链 301→200（final_url 记终点）/ 重定向循环
（>5 跳 → redirect_loop）/ 网络异常 / 文件直链 PDF HEAD 不消费 body /
冷却 60s 二连击 / 网络闸门拒绝（内网 Location → policy_refused）/
资源不存在 / 无登记 URL / 只写 link_checks 不写 captures 等他表。

口径与 R02-T02 一致：**应用层 body 迭代**（CountingStream 只在被迭代时
计数）；「不消费 body」= 流从未被拉动，不宣称网络链路零字节。
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from siftark.policy import NetworkGuard, Policy
from siftark.service import ClipService, LibraryConfig
from siftark.service.linkcheck import (
    COOLDOWN_SECONDS,
    MAX_REDIRECT_HOPS,
    STATUS_CLASSES,
    CheckResult,
    NoRegisteredUrl,
    UnknownResource,
    check_link,
    latest_check,
)

PAGE_URL = "https://blog.example.com/posts/link-check"
PDF_URL = "https://files.example.com/report.pdf"
REDIRECT_URL = "https://example.com/r/forward"
FINAL_URL = "https://example.com/arrived"
LOOP_URL = "https://example.com/r/loop"
INTERNAL_URL = "http://127.0.0.1:8080/admin"

_PUBLIC_ADDR = ["203.0.113.10"]  # TEST-NET-3 假 DNS（与 tests/service conftest 同款）


@pytest.fixture(autouse=True)
def _fake_dns(monkeypatch):
    """linkcheck 模块内建的 NetworkGuard 走假 DNS（零真实网络）。"""

    def _factory(policy: Policy) -> NetworkGuard:
        return NetworkGuard(policy, resolver=lambda host: _PUBLIC_ADDR)

    monkeypatch.setattr("siftark.service.linkcheck.NetworkGuard", _factory)


class CountingStream(httpx.SyncByteStream):
    """计数流：只被迭代时计数（应用层 body 消费的唯一通道）。"""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.consumed_chunks = 0

    def __iter__(self):
        for chunk in self._chunks:
            self.consumed_chunks += 1
            yield chunk


def status_transport(status: int, *, location: str | None = None) -> httpx.MockTransport:
    """单 URL → 固定状态（+Location）的 MockTransport。"""

    def handler(request: httpx.Request) -> httpx.Response:
        headers = {"Location": location} if location else {}
        return httpx.Response(status, headers=headers)

    return httpx.MockTransport(handler)


def routes_transport(routes: dict[str, tuple[int, str | None]]) -> httpx.MockTransport:
    """URL → (状态码, Location) 路由表 transport（未登记 404）。"""

    def handler(request: httpx.Request) -> httpx.Response:
        route = routes.get(str(request.url))
        if route is not None:
            status, location = route
            headers = {"Location": location} if location else {}
            return httpx.Response(status, headers=headers)
        return httpx.Response(404, text="not registered")

    return httpx.MockTransport(handler)


def seed_resource(
    cfg: LibraryConfig,
    *,
    resource_id: str,
    submitted_url: str,
    resolved_url: str | None = None,
    with_capture: bool = True,
) -> None:
    """SQL 直插 resources（+可选 capture）：与 conftest seed 同款纪律。

    自备 catalog（ClipService 构造前即可造数；init_db 幂等建到 v4）。
    """
    from siftark.catalog import init_db

    if not cfg.catalog_path.exists():
        cfg.catalog_path.parent.mkdir(parents=True, exist_ok=True)
        init_db(cfg.catalog_path).close()
    conn = sqlite3.connect(cfg.catalog_path)
    try:
        conn.execute("BEGIN")
        conn.execute(
            "INSERT INTO resources "
            "(resource_id, platform, native_id, part_id, content_type, title) "
            "VALUES (?, 'web', ?, NULL, 'article', '检查用资源')",
            (resource_id, submitted_url),
        )
        if with_capture:
            conn.execute(
                "INSERT INTO captures (capture_id, resource_id, submitted_url, "
                "resolved_page_url, captured_at, access_state, adapter, adapter_revision, "
                "coverage_mode, coverage_complete, missing, published_at, dir) "
                "VALUES (?, ?, ?, ?, '2026-10-06T00:00:00Z', 'public', 'seed', 't18', "
                "'fulltext', 1, '[]', NULL, 'articles/seed.md')",
                (f"cap-{resource_id}", resource_id, submitted_url, resolved_url),
            )
        conn.commit()
    finally:
        conn.close()


class Clock:
    """可拨动的假时钟（冷却测试注入）。"""

    def __init__(self) -> None:
        self.now = datetime(2026, 10, 6, 10, 0, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now = self.now + timedelta(seconds=seconds)


def make_service(cfg: LibraryConfig, transport: httpx.BaseTransport) -> ClipService:
    return ClipService(cfg, transport=transport)


# ---------------------------------------------------------------------------
# 状态类别 fixture 全景（可用/404/403/登录/临时失败互不混淆）
# ---------------------------------------------------------------------------


class TestStatusClassification:
    def test_2xx_head_ok(self, cfg: LibraryConfig) -> None:
        seed_resource(cfg, resource_id="r-ok", submitted_url=PAGE_URL)
        result = check_link(make_service(cfg, status_transport(200)), "r-ok")
        assert result.status_class == "ok"
        assert result.status_code == 200
        assert result.method == "head"
        assert result.final_url == PAGE_URL
        note = result.note or ""
        assert note.startswith("HEAD 200"), "note 首段=方法+状态码（展示层状态行消费）"
        assert "≠" in note, "ok 的 note 必须如实注明 HEAD 200 ≠ 有可用正文"

    def test_405_falls_back_to_get_headers(self, cfg: LibraryConfig) -> None:
        seed_resource(cfg, resource_id="r-405", submitted_url=PAGE_URL)
        methods: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            methods.append(request.method)
            if request.method == "HEAD":
                return httpx.Response(405, text="method not allowed")
            return httpx.Response(200, headers={"Content-Type": "text/html"})

        result = check_link(make_service(cfg, httpx.MockTransport(handler)), "r-405")
        assert methods == ["HEAD", "GET"]
        assert result.status_class == "ok"
        assert result.method == "get_headers"
        assert result.status_code == 200

    def test_404_not_found(self, cfg: LibraryConfig) -> None:
        seed_resource(cfg, resource_id="r-404", submitted_url=PAGE_URL)
        result = check_link(make_service(cfg, status_transport(404)), "r-404")
        assert result.status_class == "not_found"
        assert result.status_code == 404

    def test_403_login_or_blocked_cannot_conclude(self, cfg: LibraryConfig) -> None:
        seed_resource(cfg, resource_id="r-403", submitted_url=PAGE_URL)
        result = check_link(make_service(cfg, status_transport(403)), "r-403")
        assert result.status_class == "login_or_blocked"
        assert result.status_code == 403
        assert "不能断定" in (result.note or ""), "403 必须如实说明不能断定原因"

    def test_401_login_or_blocked(self, cfg: LibraryConfig) -> None:
        seed_resource(cfg, resource_id="r-401", submitted_url=PAGE_URL)
        result = check_link(make_service(cfg, status_transport(401)), "r-401")
        assert result.status_class == "login_or_blocked"
        assert result.status_code == 401

    def test_429_rate_limited(self, cfg: LibraryConfig) -> None:
        seed_resource(cfg, resource_id="r-429", submitted_url=PAGE_URL)
        result = check_link(make_service(cfg, status_transport(429)), "r-429")
        assert result.status_class == "rate_limited"
        assert result.status_code == 429
        assert "临时" in (result.note or "")

    def test_5xx_server_error(self, cfg: LibraryConfig) -> None:
        seed_resource(cfg, resource_id="r-500", submitted_url=PAGE_URL)
        result = check_link(make_service(cfg, status_transport(503)), "r-500")
        assert result.status_class == "server_error"
        assert result.status_code == 503

    def test_other_4xx_honest_client_error(self, cfg: LibraryConfig) -> None:
        seed_resource(cfg, resource_id="r-400", submitted_url=PAGE_URL)
        result = check_link(make_service(cfg, status_transport(400)), "r-400")
        assert result.status_class == "client_error"
        assert result.status_code == 400


# ---------------------------------------------------------------------------
# 重定向语义
# ---------------------------------------------------------------------------


class TestRedirects:
    def test_301_to_200_records_final_url(self, cfg: LibraryConfig) -> None:
        seed_resource(cfg, resource_id="r-redir", submitted_url=REDIRECT_URL)
        transport = routes_transport({REDIRECT_URL: (301, FINAL_URL), FINAL_URL: (200, None)})
        result = check_link(make_service(cfg, transport), "r-redir")
        assert result.status_class == "ok"  # 按终点状态归类
        assert result.final_url == FINAL_URL
        assert result.status_code == 200
        assert "跳转" in (result.note or "")

    def test_redirect_chain_beyond_hop_cap_is_loop(self, cfg: LibraryConfig) -> None:
        seed_resource(cfg, resource_id="r-loop", submitted_url=LOOP_URL)
        # 自环：每跳 302 → 同一 URL；跳满上限仍在 3xx → redirect_loop
        transport = routes_transport({LOOP_URL: (302, LOOP_URL)})
        result = check_link(make_service(cfg, transport), "r-loop")
        assert result.status_class == "redirect_loop"
        assert (result.note or "").startswith(f"重定向超过 {MAX_REDIRECT_HOPS} 跳")

    def test_3xx_without_location_is_redirect(self, cfg: LibraryConfig) -> None:
        seed_resource(cfg, resource_id="r-noloc", submitted_url=REDIRECT_URL)
        result = check_link(make_service(cfg, status_transport(302)), "r-noloc")
        assert result.status_class == "redirect"
        assert result.status_code == 302

    def test_redirect_to_internal_target_policy_refused(self, cfg: LibraryConfig) -> None:
        """302 Location 指内网：下一跳被网络闸门拒绝 → policy_refused（铁律 5）。"""
        seed_resource(cfg, resource_id="r-internal", submitted_url=REDIRECT_URL)
        transport = routes_transport({REDIRECT_URL: (302, INTERNAL_URL)})
        result = check_link(make_service(cfg, transport), "r-internal")
        assert result.status_class == "policy_refused"
        assert "网络闸门拒绝" in (result.note or "")


# ---------------------------------------------------------------------------
# 网络异常 / 超时（如实失败，绝不包装成 ok）
# ---------------------------------------------------------------------------


class TestNetworkErrors:
    def test_connect_error_network_error(self, cfg: LibraryConfig) -> None:
        seed_resource(cfg, resource_id="r-conn", submitted_url=PAGE_URL)

        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("offline")

        result = check_link(make_service(cfg, httpx.MockTransport(handler)), "r-conn")
        assert result.status_class == "network_error"
        assert "临时" in (result.note or "")

    def test_timeout_network_error(self, cfg: LibraryConfig) -> None:
        seed_resource(cfg, resource_id="r-timeout", submitted_url=PAGE_URL)

        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("timed out")

        result = check_link(make_service(cfg, httpx.MockTransport(handler)), "r-timeout")
        assert result.status_class == "network_error"
        assert "超时" in (result.note or "")


# ---------------------------------------------------------------------------
# 文件直链：不消费 body（R01-1 语义在检查动作上复现）
# ---------------------------------------------------------------------------


class TestFileBodyDiscipline:
    def test_pdf_head_never_consumes_body(self, cfg: LibraryConfig) -> None:
        seed_resource(cfg, resource_id="r-pdf", submitted_url=PDF_URL)
        methods: list[str] = []
        stream = CountingStream([b"%PDF-1.7\n", b"x" * 16384])

        def handler(request: httpx.Request) -> httpx.Response:
            methods.append(request.method)
            assert request.method == "HEAD", "文件直链检查不应发出 GET"
            return httpx.Response(
                200,
                headers={
                    "Content-Type": "application/pdf",
                    "Content-Length": str(9 + 16384),
                },
            )

        result = check_link(make_service(cfg, httpx.MockTransport(handler)), "r-pdf")
        assert result.status_class == "ok"
        assert result.method == "head"
        assert methods == ["HEAD"]
        assert stream.consumed_chunks == 0, "应用层不得迭代文件 body"

    def test_pdf_405_fallback_get_headers_zero_body(self, cfg: LibraryConfig) -> None:
        seed_resource(cfg, resource_id="r-pdf405", submitted_url=PDF_URL)
        methods: list[str] = []
        stream = CountingStream([b"%PDF-1.7\n", b"x" * 16384])

        def handler(request: httpx.Request) -> httpx.Response:
            methods.append(request.method)
            if request.method == "HEAD":
                return httpx.Response(405, text="no head")
            return httpx.Response(
                200, headers={"Content-Type": "application/pdf"}, stream=stream
            )

        result = check_link(make_service(cfg, httpx.MockTransport(handler)), "r-pdf405")
        assert result.status_class == "ok"
        assert result.method == "get_headers"
        assert methods == ["HEAD", "GET"]
        assert stream.consumed_chunks == 0, "GET 回退只取 headers，body 零迭代"


# ---------------------------------------------------------------------------
# 冷却与幂等（重复点击不轰炸目标站；不增加后台定时检查）
# ---------------------------------------------------------------------------


class TestCooldown:
    def test_second_click_within_cooldown_conflicts(self, cfg: LibraryConfig) -> None:
        seed_resource(cfg, resource_id="r-cool", submitted_url=PAGE_URL)
        clock = Clock()
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(str(request.url))
            return httpx.Response(200)

        service = make_service(cfg, httpx.MockTransport(handler))
        first = check_link(service, "r-cool", now=clock)
        assert first.status_class == "ok"
        assert first.cooldown_remaining == 0
        second = check_link(service, "r-cool", now=clock)  # 同一秒连击
        assert second.status_class == "cooldown"
        assert 0 < second.cooldown_remaining <= COOLDOWN_SECONDS
        assert len(calls) == 1, "冷却期内重复检查不得再发请求"

    def test_cooldown_expires_allows_new_check(self, cfg: LibraryConfig) -> None:
        seed_resource(cfg, resource_id="r-cool2", submitted_url=PAGE_URL)
        clock = Clock()
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(str(request.url))
            return httpx.Response(200)

        service = make_service(cfg, httpx.MockTransport(handler))
        check_link(service, "r-cool2", now=clock)
        clock.advance(COOLDOWN_SECONDS + 1)
        second = check_link(service, "r-cool2", now=clock)
        assert second.status_class == "ok"
        assert len(calls) == 2

    def test_cooldown_hit_writes_no_row(self, cfg: LibraryConfig) -> None:
        """冷却命中不写行：link_checks 行数=真实请求数。"""
        seed_resource(cfg, resource_id="r-cool3", submitted_url=PAGE_URL)
        clock = Clock()

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200)

        service = make_service(cfg, httpx.MockTransport(handler))
        check_link(service, "r-cool3", now=clock)
        check_link(service, "r-cool3", now=clock)
        conn = sqlite3.connect(cfg.catalog_path)
        try:
            n = conn.execute(
                "SELECT COUNT(*) FROM link_checks WHERE resource_id = ?", ("r-cool3",)
            ).fetchone()[0]
        finally:
            conn.close()
        assert n == 1


# ---------------------------------------------------------------------------
# 资源形态与写入边界
# ---------------------------------------------------------------------------


class TestResourceLookupAndWrites:
    def test_unknown_resource(self, cfg: LibraryConfig) -> None:
        with pytest.raises(UnknownResource):
            check_link(make_service(cfg, status_transport(200)), "no-such-rid")

    def test_resource_without_url_raises_no_registered_url(self, cfg: LibraryConfig) -> None:
        seed_resource(cfg, resource_id="r-nourl", submitted_url="", with_capture=False)
        with pytest.raises(NoRegisteredUrl):
            check_link(make_service(cfg, status_transport(200)), "r-nourl")

    def test_resolved_page_url_preferred(self, cfg: LibraryConfig) -> None:
        seed_resource(
            cfg,
            resource_id="r-resolved",
            submitted_url="https://short.example.com/abc",
            resolved_url=PAGE_URL,
        )
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(str(request.url))
            return httpx.Response(200)

        check_link(make_service(cfg, httpx.MockTransport(handler)), "r-resolved")
        assert seen == [PAGE_URL], "应优先检查 resolved_page_url"

    def test_writes_only_link_checks(self, cfg: LibraryConfig) -> None:
        """旧收藏内容不因检查失败消失：检查前后 captures/artifacts/documents/
        user_notes/jobs 行数不变；失败检查（404）也只写 link_checks。"""
        seed_resource(cfg, resource_id="r-write", submitted_url=PAGE_URL)
        # Mimosa 闸：表名→字面计数语句（不拼 SQL）
        count_sql = {
            "captures": "SELECT COUNT(*) FROM captures",
            "artifacts": "SELECT COUNT(*) FROM artifacts",
            "documents": "SELECT COUNT(*) FROM documents",
            "user_notes": "SELECT COUNT(*) FROM user_notes",
            "jobs": "SELECT COUNT(*) FROM jobs",
        }
        conn = sqlite3.connect(cfg.catalog_path)
        try:
            before = {
                t: conn.execute(sql).fetchone()[0] for t, sql in count_sql.items()
            }
        finally:
            conn.close()
        result = check_link(make_service(cfg, status_transport(404)), "r-write")
        assert result.status_class == "not_found"
        conn = sqlite3.connect(cfg.catalog_path)
        conn.row_factory = sqlite3.Row
        try:
            after = {
                t: conn.execute(sql).fetchone()[0] for t, sql in count_sql.items()
            }
            checks = conn.execute(
                "SELECT status_class, method, final_url FROM link_checks WHERE resource_id = ?",
                ("r-write",),
            ).fetchall()
        finally:
            conn.close()
        assert after == before, "检查动作不得触碰既有内容表"
        assert [c["status_class"] for c in checks] == ["not_found"]
        assert checks[0]["method"] == "head"

    def test_status_class_closed_set(self, cfg: LibraryConfig) -> None:
        """落库的 status_class 全部在封闭集内（cooldown 不落库）。"""
        seed_resource(cfg, resource_id="r-set", submitted_url=PAGE_URL)
        result = check_link(make_service(cfg, status_transport(200)), "r-set")
        assert result.status_class in STATUS_CLASSES

    def test_latest_check_returns_most_recent_row(self, cfg: LibraryConfig) -> None:
        seed_resource(cfg, resource_id="r-latest", submitted_url=PAGE_URL)
        clock = Clock()
        service = make_service(cfg, status_transport(200))
        first = check_link(service, "r-latest", now=clock)
        clock.advance(COOLDOWN_SECONDS + 1)
        second = check_link(service, "r-latest", now=clock)
        conn = sqlite3.connect(cfg.catalog_path)
        conn.row_factory = sqlite3.Row
        try:
            row = latest_check(conn, "r-latest")
        finally:
            conn.close()
        assert row is not None
        assert row["checked_at"] == second.checked_at
        assert row["status_class"] == first.status_class


def test_check_result_shape() -> None:
    """CheckResult 字段自检（防静默漂移）。"""
    result = CheckResult(resource_id="r", status_class="ok")
    assert result.cooldown_remaining == 0
    assert result.status_code is None
    assert result.final_url is None
    assert result.note is None
    assert result.method is None
    assert result.checked_at is None
