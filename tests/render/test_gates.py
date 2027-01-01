"""V09 安全边界攻击矩阵（渲染层与 HTTP 层一致）：零真实浏览器。

ScriptedRenderer 直接驱动会话受闸操作——导航/重定向/子资源/弹窗/下载/
动作筛查/单页范围。内网判定全部来自 policy.network（guard 注入假 DNS，
内网 IP 字面量无需 DNS 即拒；域名重绑场景用定向假 resolver）。
"""

from __future__ import annotations

import pytest

from siftark.policy import NetworkGuard
from siftark.render import STATUS_POLICY_REFUSED, render_page

PUBLIC_URL = "https://goat.226556.xyz/"

#: 导航攻击面（IP 字面量/localhost 名：无 DNS 即拒；类别与 HTTP 层一致）
INTERNAL_NAV_TARGETS = [
    ("http://127.0.0.1:8000/admin", "internal_target"),
    ("http://localhost/x", "internal_target"),
    ("http://192.168.0.10/panel", "internal_target"),
    ("http://10.1.2.3/", "internal_target"),
    ("http://172.16.0.5/", "internal_target"),
    ("http://169.254.169.254/latest/meta-data/", "internal_target"),  # 云元数据
    ("http://0.0.0.0/", "internal_target"),
    ("http://[::1]/", "internal_target"),
    ("http://[fe80::1]/", "internal_target"),
    ("http://[fc00::5]/", "internal_target"),
    ("https://[::ffff:127.0.0.1]/", "internal_target"),  # IPv4-mapped IPv6
    ("file:///etc/passwd", "scheme_forbidden"),
    ("ftp://example.com/f", "scheme_forbidden"),
]


class TestNavigationGate:
    @pytest.mark.parametrize(("url", "category"), INTERNAL_NAV_TARGETS)
    def test_internal_navigation_refused(self, url, category, public_guard, scripted):
        renderer = scripted([("navigate", (url,))])
        result = render_page(PUBLIC_URL, renderer=renderer, guard=public_guard)
        assert result.status == STATUS_POLICY_REFUSED
        assert not result.has_content  # 零内容，绝不装成功
        assert result.failure_reason == f"navigation:{category}"
        assert result.blocked[0].kind == "navigation"
        assert result.blocked[0].category == category

    def test_domain_rebinding_to_internal_refused(self, policy):
        """检查时公网/渲染时内网（DNS 重绑）：解析命中内网即拒。"""
        guard = NetworkGuard(policy, resolver=lambda host: ["10.0.0.9"])
        renderer = _single_op_renderer("navigate", ("https://rebind.example/x",))
        result = render_page("https://rebind.example/x", renderer=renderer, guard=guard)
        assert result.status == STATUS_POLICY_REFUSED
        assert result.blocked[0].category == "internal_target"


def _single_op_renderer(method: str, args: tuple):
    from siftark.render import RendererEnforcement

    class _One:
        name = "one-op"

        def enforcement(self):
            return RendererEnforcement.full()

        def render(self, url, session):
            getattr(session, method)(*args)

    return _One()


class TestRedirectGate:
    def test_redirect_hop_into_internal_aborts(self, public_guard, scripted):
        """公网入口 → 302 跳内网：逐跳闸门拦下（与 HTTP 层一致）。"""
        renderer = scripted(
            [
                ("navigate", (PUBLIC_URL,)),
                ("follow_redirect", (PUBLIC_URL, "http://192.168.0.10/evil")),
            ]
        )
        result = render_page(PUBLIC_URL, renderer=renderer, guard=public_guard)
        assert result.status == STATUS_POLICY_REFUSED
        assert result.failure_reason == "redirect:internal_target"
        assert result.blocked[-1].kind == "redirect"
        assert not result.has_content

    def test_public_redirect_allowed(self, public_guard, scripted):
        renderer = scripted(
            [
                ("navigate", (PUBLIC_URL,)),
                ("follow_redirect", (PUBLIC_URL, "https://goat.226556.xyz/#cmp")),
            ]
        )
        result = render_page(PUBLIC_URL, renderer=renderer, guard=public_guard)
        assert result.status != STATUS_POLICY_REFUSED


class TestSubresourceGate:
    def test_metadata_subresource_refused_session_continues(self, public_guard, scripted):
        renderer = scripted(
            [
                ("load_subresource", ("https://cdn.example.com/app.js",)),
                ("load_subresource", ("http://169.254.169.254/latest/meta-data/",)),
            ]
        )
        result = render_page(PUBLIC_URL, renderer=renderer, guard=public_guard)
        assert renderer.events == [True, False]
        blocked_sub = [b for b in result.blocked if b.kind == "subresource"]
        assert len(blocked_sub) == 1
        assert blocked_sub[0].category == "internal_target"

    @pytest.mark.parametrize(
        "url", ["http://127.0.0.1:9000/", "http://10.0.0.1/x", "http://[fc00::1]/y"]
    )
    def test_internal_subresources_refused(self, url, public_guard, scripted):
        renderer = scripted([("load_subresource", (url,))])
        result = render_page(PUBLIC_URL, renderer=renderer, guard=public_guard)
        assert renderer.events == [False]
        assert result.blocked[0].kind == "subresource"


class TestPopupAndDownloadGate:
    def test_public_popup_not_followed_single_page_scope(self, public_guard, scripted):
        renderer = scripted([("open_popup", ("https://ads.example.com/",))])
        result = render_page(PUBLIC_URL, renderer=renderer, guard=public_guard)
        assert renderer.events == [False]
        assert result.blocked[0].kind == "popup"
        assert result.blocked[0].category == "popup_scope"

    def test_internal_popup_gate_records_internal_category(self, public_guard, scripted):
        renderer = scripted([("open_popup", ("http://127.0.0.1:8080/",))])
        result = render_page(PUBLIC_URL, renderer=renderer, guard=public_guard)
        assert renderer.events == [False]
        assert result.blocked[0].category == "internal_target"

    def test_downloads_always_refused_zero_files(self, public_guard, scripted):
        """文件下载 0：公网/内网下载尝试一律拒，结果 downloads 恒 0。"""
        renderer = scripted(
            [
                ("start_download", ("https://goat.226556.xyz/report.pdf",)),
                ("start_download", ("http://192.168.0.10/backup.zip",)),
            ]
        )
        result = render_page(PUBLIC_URL, renderer=renderer, guard=public_guard)
        assert renderer.events == [False, False]
        assert result.downloads == 0
        kinds = [(b.kind, b.category) for b in result.blocked if b.kind == "download"]
        # 公网下载：downloads_forbidden；内网下载：闸门类别（先过闸再拒）
        assert ("download", "internal_target") in kinds
        assert any(category == "downloads_forbidden" for _, category in kinds)

    def test_goat_happy_path_zero_downloads(self, goat, public_guard):
        result = render_page(PUBLIC_URL, renderer=goat.renderer(), guard=public_guard)
        assert result.downloads == 0
        assert not result.blocked


class TestActionScreenAndScope:
    def test_login_trigger_activation_refused(self, public_guard, scripted):
        renderer = scripted([("activate_view", ("v2", "立即登录解锁全部对比"))])
        result = render_page(PUBLIC_URL, renderer=renderer, guard=public_guard)
        assert renderer.events == [False]
        missing = result.missing_views
        assert [v.view_id for v in missing] == ["v2"]
        assert missing[0].missing_reason == "action_not_permitted"

    @pytest.mark.parametrize(
        "trigger", ["提交订单", "开通会员", "购买完整版", "点击下载报告", "Subscribe now"]
    )
    def test_submit_pay_download_triggers_refused(self, trigger, public_guard, scripted):
        renderer = scripted([("activate_view", ("vx", trigger))])
        result = render_page(PUBLIC_URL, renderer=renderer, guard=public_guard)
        assert renderer.events == [False]
        assert result.missing_views[0].missing_reason == "action_not_permitted"

    def test_content_tab_trigger_allowed(self, public_guard, scripted):
        renderer = scripted([("activate_view", ("oc", "OpenCode Go"))])
        render_page(PUBLIC_URL, renderer=renderer, guard=public_guard)
        assert renderer.events == [True]

    def test_second_navigation_to_other_url_refused(self, public_guard, scripted):
        """单页+同页视图 only：二次导航到别站 → 拒（不开任意站点爬取）。"""
        renderer = scripted(
            [
                ("navigate", (PUBLIC_URL,)),
                ("navigate", ("https://other.example.com/",)),
            ]
        )
        result = render_page(PUBLIC_URL, renderer=renderer, guard=public_guard)
        assert result.status == STATUS_POLICY_REFUSED
        assert result.failure_reason == "navigation:single_page_scope"

    def test_same_url_reentry_allowed(self, public_guard, scripted):
        renderer = scripted(
            [
                ("navigate", (PUBLIC_URL,)),
                ("navigate", (PUBLIC_URL,)),
            ]
        )
        result = render_page(PUBLIC_URL, renderer=renderer, guard=public_guard)
        assert result.status != STATUS_POLICY_REFUSED

    def test_guard_exception_not_swallowed(self, public_guard, scripted):
        """闸门异常（如未知 purpose）不被会话吞掉成假结果——冒泡为编程错误。"""
        with pytest.raises(ValueError):
            public_guard.check_url(PUBLIC_URL, "unknown_purpose")
