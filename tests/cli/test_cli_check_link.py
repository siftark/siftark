"""clipctl check-link 冒烟测试（R02-T18）：离线 MockTransport + 假 DNS。

复用 tests/cli conftest 的 root/make_transport；本文件另把
service.linkcheck.NetworkGuard 换成假 DNS 工厂（conftest 的离线闸只覆盖
capture 链路两处构造点）。
"""

from __future__ import annotations

import re

import httpx
import pytest

from siftark.cli import main
from siftark.policy import NetworkGuard, Policy

ARTICLE_URL = "https://blog.example.com/posts/local-first-library"
_PUBLIC_ADDR = ["93.184.216.34"]


@pytest.fixture(autouse=True)
def _fake_dns(monkeypatch):
    def _factory(policy: Policy) -> NetworkGuard:
        return NetworkGuard(policy, resolver=lambda host: _PUBLIC_ADDR)

    monkeypatch.setattr("siftark.service.linkcheck.NetworkGuard", _factory)


def head_200_transport(calls: list[str] | None = None) -> httpx.MockTransport:
    """任意 URL → HEAD 200（记录请求）。"""

    def handler(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(f"{request.method} {request.url}")
        return httpx.Response(200)

    return httpx.MockTransport(handler)


def test_check_link_ok_then_cooldown(root, make_transport, monkeypatch, capsys, fetch_scalar):
    monkeypatch.setattr("siftark.cli.app.TRANSPORT", make_transport())
    assert main(["capture", ARTICLE_URL, "--root", str(root)]) == 0
    out = capsys.readouterr().out
    rid = re.search(r"resource_id: (\S+)", out).group(1)

    calls: list[str] = []
    monkeypatch.setattr("siftark.cli.app.TRANSPORT", head_200_transport(calls))
    assert main(["check-link", rid, "--root", str(root)]) == 0
    out = capsys.readouterr().out
    assert "类别: ok" in out
    assert "状态码: 200" in out
    assert "方法: head" in out
    assert "final_url:" in out
    assert "检查时间:" in out
    assert calls == [f"HEAD {ARTICLE_URL}"]

    # 二连击 → 冷却：不发请求、退出码 0、库内行数不涨
    assert main(["check-link", rid, "--root", str(root)]) == 0
    out = capsys.readouterr().out
    assert "类别: cooldown" in out
    assert "未发请求" in out
    assert len(calls) == 1, "冷却期内不得再发请求"
    assert fetch_scalar("SELECT COUNT(*) FROM link_checks") == 1


def test_check_link_unknown_resource(root, monkeypatch, capsys):
    monkeypatch.setattr("siftark.cli.app.TRANSPORT", head_200_transport())
    assert main(["check-link", "no-such-rid", "--root", str(root)]) == 1
    captured = capsys.readouterr()
    assert "资源不存在" in captured.err


def test_check_link_404_class(root, make_transport, monkeypatch, capsys):
    monkeypatch.setattr("siftark.cli.app.TRANSPORT", make_transport())
    assert main(["capture", ARTICLE_URL, "--root", str(root)]) == 0
    out = capsys.readouterr().out
    rid = re.search(r"resource_id: (\S+)", out).group(1)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    monkeypatch.setattr("siftark.cli.app.TRANSPORT", httpx.MockTransport(handler))
    assert main(["check-link", rid, "--root", str(root)]) == 0
    out = capsys.readouterr().out
    assert "类别: not_found" in out
    assert "状态码: 404" in out
