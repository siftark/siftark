"""真实短链展开器测试（P04）：全离线 MockTransport，零网络。

两层验证：

- 单元层：HttpShortLinkExpander 的逐跳语义（302 跟进 / 相对 Location
  join / 末跳返回 / 405→GET 回退 / 超时与传输错误折算 / 跳数上限 /
  内网跳 NetworkForbidden 透传 / 类别集合封闭）；
- service 层：capture_url 注入展开器后的 P04 语义——b23.tv 短链与
  BV 原链命中同一资源（dedup 三元组一致）、submitted_url 存档短链
  原串、展开失败/被闸门拒的落点（needs_client 带脱敏类别 /
  unavailable+policy_refused）、抖音 v.douyin.com 同走展开路径。

网络纪律：展开请求一律 httpx.MockTransport；NetworkGuard 的 DNS 解析
走 conftest 假解析器（任何 host → 公网 TEST-NET-3）。
"""

from __future__ import annotations

import sqlite3

import httpx
import pytest

from siftark.identity.types import CanonicalIdentity
from siftark.plugins import PlatformPlugin, Plugin, register_plugin
from siftark.policy import NetworkGuard, Policy, load_policy
from siftark.policy.network import FETCH_EXTERNAL, NetworkForbidden
from siftark.service import ClipService, LibraryConfig
from siftark.service.shortlink import (
    SHORT_LINK_EXPAND_CATEGORIES,
    HttpShortLinkExpander,
    ShortLinkExpandError,
)

# ---------------------------------------------------------------------------
# 常量与假件
# ---------------------------------------------------------------------------

YT_ID = "dQw4w9WgXcQ"
YT_URL = f"https://www.youtube.com/watch?v={YT_ID}"
SHORT_URL = "https://bit.ly/siftarkDemo1"

AWEME_ID = "7345678901234567890"
DOUYIN_URL = f"https://www.douyin.com/video/{AWEME_ID}"
DOUYIN_SHORT = "https://v.douyin.com/iRNBho5x/"

#: 闸门测试用的内网目标（回环字面量，无需 DNS 即可判定）
INTERNAL_URL = "http://127.0.0.1:8080/admin"

_PUBLIC_ADDR = ["203.0.113.10"]  # TEST-NET-3：假 DNS 解析结果
BILI_SHORT = SHORT_URL
BILI_URL = YT_URL


def expand_transport(
    routes: dict[str, tuple[int, str | None]],
    seen: list[str] | None = None,
) -> httpx.MockTransport:
    """短链展开链路的 MockTransport：URL → (状态码, Location)。

    未登记 URL 一律 404（MockTransport 保护：绝不触网）；``seen`` 记录
    真正到达 transport 的请求 URL（闸门拒绝的跳不会出现在这里）。
    """

    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(str(request.url))
        route = routes.get(str(request.url))
        if route is not None:
            status, location = route
            headers = {"Location": location} if location else {}
            return httpx.Response(status, headers=headers)
        return httpx.Response(404, text="not registered")

    return httpx.MockTransport(handler)


def refuse_transport() -> httpx.MockTransport:
    """任何请求都连接失败（ConnectError → network_error）。"""

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline")

    return httpx.MockTransport(handler)


class GuardSpy:
    """NetworkSpy：记录每次 check_url 的 (url, purpose) 后委托真实闸门。"""

    def __init__(self, inner: NetworkGuard) -> None:
        self.inner = inner
        self.calls: list[tuple[str, str]] = []

    def check_url(self, url: str, purpose: str) -> None:
        self.calls.append((url, purpose))
        self.inner.check_url(url, purpose)


class FakeYouTubeRunner:
    """离线假 yt-dlp runner（duck-type YouTubeRunner）。"""

    def __init__(self) -> None:
        self.dump_calls: list[dict] = []

    def dump_single_json(self, url: str) -> dict:
        self.dump_calls.append({"url": url})
        return {
            "id": YT_ID,
            "title": "Short-link target video",
            "uploader": "Demo Channel",
            "subtitles": {},
            "automatic_captions": {},
        }

    def version(self) -> str:
        return "2026.07.04"


@pytest.fixture(autouse=True)
def _register_test_social_plugins() -> None:
    """Register synthetic Tier-3 social plugins to test plugin short-link expansion."""
    def _parse_douyin(split):
        segs = [s for s in split.path.split("/") if s]
        if len(segs) >= 2 and segs[0] == "video":
            return CanonicalIdentity("douyin", segs[1], None, {})
        return None

    def _parse_xhs(split):
        segs = [s for s in split.path.split("/") if s]
        if len(segs) >= 2 and segs[0] == "explore":
            return CanonicalIdentity("xiaohongshu", segs[1], None, {})
        return None

    register_plugin(
        Plugin(
            name="test-shortlink-social",
            platforms=(
                PlatformPlugin(
                    id="douyin",
                    label="抖音",
                    source_kind="douyin",
                    hosts=frozenset({"douyin.com", "www.douyin.com"}),
                    short_link_hosts=frozenset({"v.douyin.com"}),
                    is_video=True,
                    client_required_bookmark=True,
                    parse_url=_parse_douyin,
                ),
                PlatformPlugin(
                    id="xiaohongshu",
                    label="小红书",
                    source_kind="xiaohongshu",
                    hosts=frozenset({"xiaohongshu.com", "www.xiaohongshu.com"}),
                    short_link_hosts=frozenset({"xhslink.com"}),
                    client_required_bookmark=True,
                    parse_url=_parse_xhs,
                ),
            ),
        )
    )


@pytest.fixture
def policy(cfg: LibraryConfig) -> Policy:
    """默认 policy.json 加载出的 Policy（ClipService 构造已写盘）。"""
    ClipService(cfg)
    return load_policy(cfg.policy_path)


@pytest.fixture
def offline_guard(policy: Policy) -> NetworkGuard:
    return NetworkGuard(policy, resolver=lambda host: _PUBLIC_ADDR)


@pytest.fixture
def fake_yt() -> FakeYouTubeRunner:
    return FakeYouTubeRunner()


@pytest.fixture
def make_service(cfg: LibraryConfig):
    """ClipService 工厂：按需注入 transport 与平台 runner。"""

    def _make(
        *,
        transport: httpx.BaseTransport | None = None,
        youtube_runner: FakeYouTubeRunner | None = None,
    ) -> ClipService:
        return ClipService(cfg, transport=transport, youtube_runner=youtube_runner)

    return _make


# ---------------------------------------------------------------------------
# 单元层：HttpShortLinkExpander
# ---------------------------------------------------------------------------


class TestExpanderUnit:
    def test_single_redirect_returns_target(self, offline_guard):
        transport = expand_transport(
            {BILI_SHORT: (302, BILI_URL), BILI_URL: (200, None)}
        )
        expander = HttpShortLinkExpander(offline_guard, transport=transport)
        assert expander(BILI_SHORT) == BILI_URL

    def test_relative_location_joined_per_rfc3986(self, offline_guard):
        target = "https://bit.ly/video/BV1relative01"
        transport = expand_transport(
            {BILI_SHORT: (302, "/video/BV1relative01"), target: (200, None)}
        )
        expander = HttpShortLinkExpander(offline_guard, transport=transport)
        assert expander(BILI_SHORT) == target

    def test_terminal_non_redirect_returns_current(self, offline_guard):
        """任意非 3xx（含 2xx/4xx）即末跳：返回当前 URL，状态与展开无关。"""
        transport = expand_transport(
            {BILI_SHORT: (200, None), "https://b23.tv/dead": (404, None)}
        )
        expander = HttpShortLinkExpander(offline_guard, transport=transport)
        assert expander(BILI_SHORT) == BILI_SHORT  # 首跳 200：原样返回
        assert expander("https://b23.tv/dead") == "https://b23.tv/dead"

    def test_redirect_without_location_is_network_error(self, offline_guard):
        transport = expand_transport({BILI_SHORT: (302, None)})
        expander = HttpShortLinkExpander(offline_guard, transport=transport)
        with pytest.raises(ShortLinkExpandError, match="network_error"):
            expander(BILI_SHORT)

    def test_405_falls_back_to_get_stream(self, offline_guard):
        """HEAD 405 → GET stream 回退读 Location（不读体），照常展开。"""
        get_seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if str(request.url) == BILI_SHORT:
                if request.method == "HEAD":
                    return httpx.Response(405)
                get_seen.append(str(request.url))
                return httpx.Response(302, headers={"Location": BILI_URL})
            return httpx.Response(200)

        expander = HttpShortLinkExpander(offline_guard, transport=httpx.MockTransport(handler))
        assert expander(BILI_SHORT) == BILI_URL
        assert get_seen == [BILI_SHORT]  # GET 回退确实发生

    def test_405_get_fallback_failure_category(self, offline_guard):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "HEAD":
                return httpx.Response(405)
            raise httpx.ConnectError("offline")

        expander = HttpShortLinkExpander(offline_guard, transport=httpx.MockTransport(handler))
        with pytest.raises(ShortLinkExpandError, match="head_unsupported_get_failed"):
            expander(BILI_SHORT)

    def test_timeout_category(self, offline_guard):
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("timed out")

        expander = HttpShortLinkExpander(offline_guard, transport=httpx.MockTransport(handler))
        with pytest.raises(ShortLinkExpandError, match="timeout"):
            expander(BILI_SHORT)

    def test_connect_error_category(self, offline_guard):
        expander = HttpShortLinkExpander(offline_guard, transport=refuse_transport())
        with pytest.raises(ShortLinkExpandError, match="network_error"):
            expander(BILI_SHORT)

    def test_four_redirects_within_limit(self, offline_guard):
        """4 跳重定向 + 末跳 200：在上限内，返回末跳。"""
        transport = expand_transport(
            {
                BILI_SHORT: (302, "https://b23.tv/h1"),
                "https://b23.tv/h1": (302, "https://b23.tv/h2"),
                "https://b23.tv/h2": (302, "https://b23.tv/h3"),
                "https://b23.tv/h3": (302, "https://b23.tv/h4"),
                "https://b23.tv/h4": (200, None),
            }
        )
        expander = HttpShortLinkExpander(offline_guard, transport=transport)
        assert expander(BILI_SHORT) == "https://b23.tv/h4"

    def test_too_many_hops(self, offline_guard):
        """6 跳重定向链：超 MAX_EXPAND_HOPS → too_many_hops。"""
        transport = expand_transport(
            {
                BILI_SHORT: (302, "https://b23.tv/h1"),
                "https://b23.tv/h1": (302, "https://b23.tv/h2"),
                "https://b23.tv/h2": (302, "https://b23.tv/h3"),
                "https://b23.tv/h3": (302, "https://b23.tv/h4"),
                "https://b23.tv/h4": (302, "https://b23.tv/h5"),
                "https://b23.tv/h5": (302, "https://b23.tv/h6"),
                "https://b23.tv/h6": (200, None),
            }
        )
        expander = HttpShortLinkExpander(offline_guard, transport=transport)
        with pytest.raises(ShortLinkExpandError, match="too_many_hops"):
            expander(BILI_SHORT)

    def test_internal_redirect_network_forbidden_passthrough(self, offline_guard):
        """公网入口 302 跳回环 → NetworkForbidden 透传（不折算展开失败）。"""
        transport = expand_transport({BILI_SHORT: (302, INTERNAL_URL)})
        expander = HttpShortLinkExpander(offline_guard, transport=transport)
        with pytest.raises(NetworkForbidden):
            expander(BILI_SHORT)

    def test_error_categories_closed_set(self):
        with pytest.raises(ValueError, match="unknown short link expand error"):
            ShortLinkExpandError("bogus_category")
        assert frozenset(
            {"network_error", "timeout", "too_many_hops", "head_unsupported_get_failed"}
        ) == SHORT_LINK_EXPAND_CATEGORIES


# ---------------------------------------------------------------------------
# service 层：capture_url 注入展开器（P04 语义）
# ---------------------------------------------------------------------------


class TestCaptureShortLink:
    def test_short_link_merges_with_direct_url(self, cfg, make_service, fake_yt):
        """P04 验收：bit.ly 短链 302 → YouTube 原链 → 同一资源（dedup 三元组
        一致）；submitted_url 存档短链原串。"""
        transport = expand_transport({SHORT_URL: (302, YT_URL), YT_URL: (200, None)})
        service = make_service(transport=transport, youtube_runner=fake_yt)

        first = service.capture_url(SHORT_URL)
        assert first.state == "awaiting_deep_read"
        assert first.duplicate is False
        assert fake_yt.dump_calls[0]["url"] == YT_URL

        second = service.capture_url(YT_URL)  # 原链直提 → 命中同一资源
        assert second.duplicate is True
        assert second.resource_id == first.resource_id
        assert second.job_id == first.job_id
        assert second.state == "awaiting_deep_read"
        assert len(fake_yt.dump_calls) == 1  # 幂等：零重探测

        conn = sqlite3.connect(cfg.catalog_path)
        try:
            res = conn.execute(
                "SELECT platform, native_id, part_id FROM resources WHERE resource_id=?",
                (first.resource_id,),
            ).fetchone()
            assert res == ("youtube", YT_ID, None)
            cap = conn.execute(
                "SELECT submitted_url, resolved_page_url FROM captures WHERE resource_id=?",
                (first.resource_id,),
            ).fetchone()
            assert cap[0] == SHORT_URL  # 短链原串存档
            assert cap[1] == YT_URL  # resolved = 展开后的规范页
            assert conn.execute(
                "SELECT COUNT(*) FROM captures WHERE resource_id=?", (first.resource_id,)
            ).fetchone()[0] == 1
        finally:
            conn.close()

    def test_share_text_with_short_link_merges(self, cfg, make_service, fake_yt):
        """分享文案裹短链同样展开并命中同一资源（extract_first_url → 展开）。"""
        transport = expand_transport({SHORT_URL: (302, YT_URL), YT_URL: (200, None)})
        service = make_service(transport=transport, youtube_runner=fake_yt)
        first = service.capture_url(f"看看这个 {SHORT_URL} 很不错")
        assert first.state == "awaiting_deep_read"
        second = service.capture_url(YT_URL)
        assert second.duplicate is True
        assert second.resource_id == first.resource_id

    def test_douyin_short_link_expansion(self, cfg, make_service):
        """v.douyin.com 短链展开后登记为 Tier 3 social_bookmark（无 f2 / 无视频下载），
        与原链提交命中同一资源。"""
        transport = expand_transport({DOUYIN_SHORT: (302, DOUYIN_URL), DOUYIN_URL: (200, None)})
        service = make_service(transport=transport)

        first = service.capture_url(DOUYIN_SHORT)
        assert first.state == "needs_client"
        assert "浏览器扩展" in first.next_action

        second = service.capture_url(DOUYIN_URL)
        assert second.duplicate is True
        assert second.resource_id == first.resource_id

        conn = sqlite3.connect(cfg.catalog_path)
        try:
            res = conn.execute(
                "SELECT platform, native_id FROM resources WHERE resource_id=?",
                (first.resource_id,),
            ).fetchone()
            assert res == ("douyin", AWEME_ID)
            cap = conn.execute(
                "SELECT adapter, submitted_url FROM captures WHERE resource_id=?",
                (first.resource_id,),
            ).fetchone()
            assert cap == ("social_bookmark", DOUYIN_URL)
        finally:
            conn.close()

    def test_xhs_short_link_strips_xsec_token(self, cfg, make_service, offline_guard):
        """xhslink.com 短链展开后剥离 xsec_token（含编码形态），登记 social_bookmark。"""
        short = "https://xhslink.com/AbCdEf12"
        note_id = "65abc1234567890123456789"
        dirty_target = (
            f"https://www.xiaohongshu.com/explore/{note_id}"
            "?xsec_token=SECRET_XYZ&xsec%5Ftoken=ENC_SECRET&app_platform=ios"
        )
        transport = expand_transport({short: (302, dirty_target), dirty_target: (200, None)})
        expander = HttpShortLinkExpander(offline_guard, transport=transport)
        expanded = expander(short)
        assert "SECRET_XYZ" not in expanded
        assert "ENC_SECRET" not in expanded
        assert "xsec_token" not in expanded
        assert "app_platform=ios" in expanded

        service = make_service(transport=transport)
        first = service.capture_url(short)
        assert first.state == "needs_client"
        with sqlite3.connect(cfg.catalog_path) as conn:
            res = conn.execute(
                "SELECT platform, native_id FROM resources WHERE resource_id=?",
                (first.resource_id,),
            ).fetchone()
            assert res == ("xiaohongshu", note_id)
            cap = conn.execute(
                "SELECT adapter, submitted_url, missing FROM captures WHERE resource_id=?",
                (first.resource_id,),
            ).fetchone()
            assert cap[0] == "social_bookmark"
            assert "SECRET_XYZ" not in cap[1] and "xsec" not in cap[1]
            assert cap[2] == '["xiaohongshu_browser_required"]'

    def test_mid_chain_internal_redirect_lands_unavailable(
        self, monkeypatch, cfg, make_service, fake_yt
    ):
        """展开中途 302 跳 127.0.0.1：逐跳闸门拒绝 → unavailable/policy_refused
        （NetworkForbidden 不折算成展开失败）；内网目标零请求触达。"""
        spies: list[GuardSpy] = []

        def factory(policy: Policy) -> GuardSpy:
            spy = GuardSpy(NetworkGuard(policy, resolver=lambda host: _PUBLIC_ADDR))
            spies.append(spy)
            return spy

        monkeypatch.setattr("siftark.service.orchestrator.NetworkGuard", factory)

        seen: list[str] = []
        transport = expand_transport({SHORT_URL: (302, INTERNAL_URL)}, seen=seen)
        service = make_service(transport=transport, youtube_runner=fake_yt)
        result = service.capture_url(SHORT_URL)

        assert result.state == "unavailable"
        assert result.next_action == "当前不可取得：policy_refused"
        status = service.get_status(resource_id=result.resource_id)
        assert status.state == "unavailable"
        assert status.last_error_category == "policy_refused"

        checked = [url for url, _purpose in spies[0].calls]
        assert checked[0] == SHORT_URL
        assert checked[-1] == INTERNAL_URL
        assert all(purpose == FETCH_EXTERNAL for _url, purpose in spies[0].calls)
        assert INTERNAL_URL not in seen
        assert fake_yt.dump_calls == []  # 未进任何平台适配器

        conn = sqlite3.connect(cfg.catalog_path)
        try:
            res = conn.execute(
                "SELECT platform, native_id FROM resources WHERE resource_id=?",
                (result.resource_id,),
            ).fetchone()
            assert res == ("web", SHORT_URL)
        finally:
            conn.close()

    def test_timeout_lands_needs_client_with_category(self, cfg, make_service, fake_yt):
        """展开超时 → ShortLinkExpandError(timeout) → needs_client，
        文案含「短链展开失败：timeout」；幂等重提返回活跃 job。"""

        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("timed out")

        service = make_service(transport=httpx.MockTransport(handler), youtube_runner=fake_yt)
        result = service.capture_url(SHORT_URL)

        assert result.state == "needs_client"
        assert "短链展开失败：timeout" in result.next_action
        assert "需要客户端/渲染环境" in result.next_action
        status = service.get_status(resource_id=result.resource_id)
        assert status.state == "needs_client"
        assert status.last_error_category == "needs_client"
        assert fake_yt.dump_calls == []

        again = service.capture_url(SHORT_URL)
        assert again.duplicate is True
        assert again.job_id == result.job_id
        assert again.state == "needs_client"

    def test_too_many_hops_lands_needs_client_with_category(self, make_service, fake_yt):
        """5 跳上限 → ShortLinkExpandError(too_many_hops) → needs_client。"""
        transport = expand_transport(
            {
                SHORT_URL: (302, "https://bit.ly/h1"),
                "https://bit.ly/h1": (302, "https://bit.ly/h2"),
                "https://bit.ly/h2": (302, "https://bit.ly/h3"),
                "https://bit.ly/h3": (302, "https://bit.ly/h4"),
                "https://bit.ly/h4": (302, "https://bit.ly/h5"),
                "https://bit.ly/h5": (302, "https://bit.ly/h6"),
            }
        )
        service = make_service(transport=transport, youtube_runner=fake_yt)
        result = service.capture_url(SHORT_URL)
        assert result.state == "needs_client"
        assert "短链展开失败：too_many_hops" in result.next_action
        assert fake_yt.dump_calls == []
