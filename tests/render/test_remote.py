"""真实浏览器路径（ChromeCliRenderer）：能力探测 + 不可用旁路 + 命令形态。

零真实 Chrome 启动：runner 全部注入假实现；能力探测只查文件存在性，
不打开任何站点（任务卡纪律）。真实浏览器「可用性探测」的已验证层级：
本机进程能力检查 + 命令组装 + 闸门先行；**不含**真实导航/渲染。
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from siftark.render import (
    STATUS_NEEDS_CLIENT,
    STATUS_PARTIAL,
    STATUS_POLICY_REFUSED,
    STATUS_RENDER_FAILED,
    STATUS_TIMEOUT,
    ChromeCliRenderer,
    default_renderer,
    probe_local_browser,
    render_default,
    render_page,
)

PUBLIC_URL = "https://goat.226556.xyz/"

#: 假 dump-dom 输出：默认视图有表 + 两个 tab 按钮 + 一个登录按钮（应被过滤）
FAKE_DUMP = """<!DOCTYPE html>
<html><head><title>双订阅对决</title></head><body><main>
<h1>渲染后的标题</h1>
<p>正文段落：缓存读口径说明文字，长度足以构成正文。</p>
<table id="plan"><tr><th>套餐</th></tr><tr><td>Go Plus</td></tr></table>
<button>OpenCode Go</button>
<button role="tab">对比 · 谁的 $10 更值</button>
<button>登录查看更多</button>
</main></body></html>
"""

SHELL_DUMP = (Path(__file__).parent.parent / "adapters" / "fixtures" / "shell.html").read_text(
    encoding="utf-8"
)


class FakeRunner:
    """假 subprocess.run：记录命令；可注入 rc/stdout/超时。"""

    def __init__(self, *, rc: int = 0, stdout: bytes = FAKE_DUMP.encode(), timeout: bool = False):
        self.calls: list[list[str]] = []
        self.rc = rc
        self.stdout = stdout
        self.timeout = timeout

    def __call__(self, cmd, **_kwargs):
        self.calls.append([str(a) for a in cmd])
        if self.timeout:
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=1)
        return subprocess.CompletedProcess(cmd, self.rc, self.stdout)


@pytest.fixture
def fake_chrome(tmp_path: Path) -> str:
    p = tmp_path / "fake-chrome"
    p.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    return str(p)


def _renderer(fake_chrome: str, runner: FakeRunner) -> ChromeCliRenderer:
    return ChromeCliRenderer(
        fake_chrome,
        resolver=lambda host: ["93.184.216.34"],
        runner=runner,
    )


class TestProbe:
    def test_probe_missing_binary_not_found(self, tmp_path):
        probe = probe_local_browser(chrome_bin=str(tmp_path / "nope"))
        assert probe.found is False and probe.kind is None

    def test_probe_existing_binary_found(self, fake_chrome):
        probe = probe_local_browser(chrome_bin=fake_chrome)
        assert probe.found is True
        assert probe.kind == "chrome-cli"
        assert probe.path == fake_chrome

    def test_default_renderer_none_when_missing(self, tmp_path):
        assert default_renderer(chrome_bin=str(tmp_path / "nope")) is None

    def test_default_renderer_built_when_present(self, fake_chrome):
        assert isinstance(default_renderer(chrome_bin=fake_chrome), ChromeCliRenderer)

    def test_render_default_needs_client_zero_content(self, public_guard, tmp_path):
        result = render_default(
            PUBLIC_URL, guard=public_guard, chrome_bin=str(tmp_path / "nope")
        )
        assert result.status == STATUS_NEEDS_CLIENT
        assert not result.has_content
        assert result.view("initial").missing_reason == "no_local_browser"


class TestCommandShape:
    def test_flags_isolation_and_dns_pin(self, public_guard, fake_chrome):
        runner = FakeRunner()
        result = render_page(PUBLIC_URL, renderer=_renderer(fake_chrome, runner),
                             guard=public_guard)
        assert result.status == STATUS_PARTIAL  # 有内容但多视图缺口（CLI 无法激活）
        assert runner.calls, "假 runner 必须被调用（本测试零真实 Chrome）"
        cmd = runner.calls[0]
        assert cmd[0] == fake_chrome
        for flag in ("--headless=new", "--dump-dom", "--disable-gpu", "--no-first-run",
                     "--no-default-browser-check", "--disable-background-networking",
                     "--disable-sync", "--no-proxy-server"):
            assert flag in cmd
        # DNS 钉扎：导航 host 钉到已过闸解析地址（关 DNS 重绑 TOCTOU）
        assert "--host-resolver-rules=MAP goat.226556.xyz 93.184.216.34" in cmd
        # 隔离会话：一次性 user-data-dir（非用户 profile），用后即删
        udd = next(a for a in cmd if a.startswith("--user-data-dir=")).split("=", 1)[1]
        assert "Library/Application Support" not in udd
        assert not Path(udd).exists(), "一次性 profile 必须删除"
        assert "--virtual-time-budget=10000" in cmd
        assert cmd[-1] == PUBLIC_URL

    def test_ip_literal_url_has_no_pin_rule(self, public_guard, fake_chrome):
        runner = FakeRunner()
        url = "https://[2606:2800:220:1:248:1893:25c8:1946]/report"  # 公网 IPv6 字面量
        result = render_page(url, renderer=_renderer(fake_chrome, runner), guard=public_guard)
        assert result.status == STATUS_PARTIAL
        cmd = runner.calls[0]
        assert not any(a.startswith("--host-resolver-rules") for a in cmd)

    def test_profile_dir_is_fresh_per_render(self, public_guard, fake_chrome):
        runner1, runner2 = FakeRunner(), FakeRunner()
        render_page(PUBLIC_URL, renderer=_renderer(fake_chrome, runner1), guard=public_guard)
        render_page(PUBLIC_URL, renderer=_renderer(fake_chrome, runner2), guard=public_guard)
        udd1 = next(a for a in runner1.calls[0] if a.startswith("--user-data-dir="))
        udd2 = next(a for a in runner2.calls[0] if a.startswith("--user-data-dir="))
        assert udd1 != udd2, "每次渲染必须用全新一次性 profile（不导用户 cookie）"


class TestGateBeforeLaunch:
    def test_internal_url_never_launches_chrome(self, public_guard, fake_chrome):
        runner = FakeRunner()
        result = render_page("http://127.0.0.1:8000/admin",
                             renderer=_renderer(fake_chrome, runner), guard=public_guard)
        assert result.status == STATUS_POLICY_REFUSED
        assert runner.calls == []  # 被拒时连 Chrome 都不启动

    def test_file_scheme_never_launches_chrome(self, public_guard, fake_chrome):
        runner = FakeRunner()
        result = render_page("file:///etc/passwd",
                             renderer=_renderer(fake_chrome, runner), guard=public_guard)
        assert result.status == STATUS_POLICY_REFUSED
        assert result.blocked[0].category == "scheme_forbidden"
        assert runner.calls == []

    def test_dns_pin_resolution_to_internal_aborts(self, public_guard, fake_chrome):
        """渲染器侧解析（钉扎候选）命中内网 → 硬拒，不启动 Chrome。"""
        runner = FakeRunner()
        renderer = ChromeCliRenderer(
            fake_chrome, resolver=lambda host: ["93.184.216.34", "192.168.0.5"], runner=runner
        )
        result = render_page(PUBLIC_URL, renderer=renderer, guard=public_guard)
        assert result.status == STATUS_POLICY_REFUSED
        assert result.failure_reason.startswith("navigation_dns_pin:")
        assert runner.calls == []

    def test_dns_resolution_failure_render_failed(self, public_guard, fake_chrome):
        import socket

        runner = FakeRunner()

        def bad_resolver(host):
            raise socket.gaierror(-2, "Name or service not known")

        renderer = ChromeCliRenderer(fake_chrome, resolver=bad_resolver, runner=runner)
        result = render_page(PUBLIC_URL, renderer=renderer, guard=public_guard)
        assert result.status == STATUS_RENDER_FAILED
        assert result.failure_reason == "dns_error"
        assert runner.calls == []


class TestOutcomeMapping:
    def test_initial_view_from_stdout_with_tables(self, public_guard, fake_chrome):
        runner = FakeRunner()
        result = render_page(PUBLIC_URL, renderer=_renderer(fake_chrome, runner),
                             guard=public_guard)
        view = result.view("initial")
        assert view is not None and view.obtained
        assert view.dom == FAKE_DUMP
        assert [t.id for t in view.visible_tables] == ["plan"]
        assert all(t.rows > 0 for t in view.visible_tables)

    def test_tab_buttons_listed_missing_manual_import(self, public_guard, fake_chrome):
        """多视图：CLI 无法激活——触发器如实记 missing + 手动导入建议。"""
        runner = FakeRunner()
        result = render_page(PUBLIC_URL, renderer=_renderer(fake_chrome, runner),
                             guard=public_guard)
        missing = result.missing_views
        labels = [v.discovered_via for v in missing]
        assert any("OpenCode Go" in label for label in labels)
        assert any("对比" in label for label in labels)
        assert all("登录" not in label for label in labels)  # 登录按钮不是内容视图
        assert all(v.missing_reason == "renderer_cannot_activate_view" for v in missing)
        assert all(v.next_action for v in missing)
        assert result.status == STATUS_PARTIAL

    def test_enforcement_and_limitations_declared(self, public_guard, fake_chrome):
        runner = FakeRunner()
        result = render_page(PUBLIC_URL, renderer=_renderer(fake_chrome, runner),
                             guard=public_guard)
        assert result.renderer == "chrome-cli"
        assert result.enforcement.navigation is True
        assert result.enforcement.redirect is False
        assert result.enforcement.subresource is False
        assert result.enforcement.popup is False
        assert result.enforcement.download is True  # 结构性（dump-dom 不落文件）
        for gap in ("ungated:redirect", "ungated:subresource", "ungated:popup"):
            assert gap in result.limitations  # 不启用自动受信任采集的机器可读形态

    def test_timeout_maps_honestly(self, public_guard, fake_chrome):
        runner = FakeRunner(timeout=True)
        result = render_page(PUBLIC_URL, renderer=_renderer(fake_chrome, runner),
                             guard=public_guard)
        assert result.status == STATUS_TIMEOUT
        assert result.failure_reason == "chrome_timeout"
        assert not result.has_content

    def test_nonzero_exit_render_failed(self, public_guard, fake_chrome):
        runner = FakeRunner(rc=1)
        result = render_page(PUBLIC_URL, renderer=_renderer(fake_chrome, runner),
                             guard=public_guard)
        assert result.status == STATUS_RENDER_FAILED
        assert result.failure_reason == "chrome_nonzero_exit"

    def test_empty_stdout_render_failed(self, public_guard, fake_chrome):
        runner = FakeRunner(stdout=b"")
        result = render_page(PUBLIC_URL, renderer=_renderer(fake_chrome, runner),
                             guard=public_guard)
        assert result.status == STATUS_RENDER_FAILED
        assert result.failure_reason == "chrome_empty_dom"

    def test_shell_stdout_needs_client(self, public_guard, fake_chrome):
        """渲染输出仍是 JS 空壳 → needs_client（零假正文）。"""
        runner = FakeRunner(stdout=SHELL_DUMP.encode())
        result = render_page(PUBLIC_URL, renderer=_renderer(fake_chrome, runner),
                             guard=public_guard)
        assert result.status == STATUS_NEEDS_CLIENT
        assert not result.has_content
        assert result.view("initial").missing_reason == "rendered_empty_shell"
