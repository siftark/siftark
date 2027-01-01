"""render_screenshot 单测：成功 / 各失败类别 / 闸门先行（全离线 mock）。"""

from __future__ import annotations

import pytest

from siftark.policy import NetworkForbidden
from siftark.snapshot import SnapshotError, render_screenshot

PUBLIC_URL = "https://example.com/post/hello"
INTERNAL_URL = "http://127.0.0.1:8000/admin"  # IP 字面量：无 DNS 也必拒


def test_render_success_writes_png(fake_bins, fake_chrome, guard, tmp_path):
    out = tmp_path / "shot.png"
    render_screenshot(PUBLIC_URL, out, guard=guard, chrome_bin=str(fake_chrome))

    assert out.read_bytes() == b"PNG-FAKE-BYTES"
    cmd = fake_bins.chrome_calls[0]
    assert cmd[0] == str(fake_chrome)
    for flag in ("--headless=new", "--disable-gpu", "--hide-scrollbars"):
        assert flag in cmd
    assert f"--screenshot={out}" in cmd
    assert "--window-size=1440,2400" in cmd
    assert "--virtual-time-budget=10000" in cmd
    assert cmd[-1] == PUBLIC_URL


def test_render_custom_window_and_budget(fake_bins, fake_chrome, guard, tmp_path):
    out = tmp_path / "shot.png"
    render_screenshot(
        PUBLIC_URL,
        out,
        guard=guard,
        chrome_bin=str(fake_chrome),
        window="800,600",
        virtual_time_budget_ms=2500,
        timeout_s=5,
    )
    cmd = fake_bins.chrome_calls[0]
    assert "--window-size=800,600" in cmd
    assert "--virtual-time-budget=2500" in cmd


def test_render_nonzero_exit_is_render_failed(fake_bins, fake_chrome, guard, tmp_path):
    fake_bins.chrome_rc = 1
    with pytest.raises(SnapshotError) as exc:
        render_screenshot(PUBLIC_URL, tmp_path / "x.png", guard=guard, chrome_bin=str(fake_chrome))
    assert exc.value.category == "render_failed"
    # 异常消息脱敏：不含 URL 与类别以外的内容
    assert PUBLIC_URL not in str(exc.value)


def test_render_timeout(fake_bins, fake_chrome, guard, tmp_path):
    fake_bins.chrome_timeout = True
    with pytest.raises(SnapshotError) as exc:
        render_screenshot(PUBLIC_URL, tmp_path / "x.png", guard=guard, chrome_bin=str(fake_chrome))
    assert exc.value.category == "timeout"


def test_render_no_output(fake_bins, fake_chrome, guard, tmp_path):
    fake_bins.chrome_writes = False  # Chrome 退出 0 但没产文件
    with pytest.raises(SnapshotError) as exc:
        render_screenshot(PUBLIC_URL, tmp_path / "x.png", guard=guard, chrome_bin=str(fake_chrome))
    assert exc.value.category == "no_output"
    assert not (tmp_path / "x.png").exists()


def test_render_chrome_missing_never_spawns_subprocess(fake_bins, guard, tmp_path):
    missing = tmp_path / "no-such-chrome"
    with pytest.raises(SnapshotError) as exc:
        render_screenshot(PUBLIC_URL, tmp_path / "x.png", guard=guard, chrome_bin=str(missing))
    assert exc.value.category == "chrome_missing"
    assert fake_bins.calls == []  # 二进制不存在：连 subprocess 都不起


def test_render_guard_rejects_internal_before_subprocess(fake_bins, fake_chrome, guard, tmp_path):
    """铁律 5：内网 URL 在任何 subprocess 之前被拒（subprocess.run 调用计数 0）。"""
    with pytest.raises(NetworkForbidden):
        render_screenshot(
            INTERNAL_URL, tmp_path / "x.png", guard=guard, chrome_bin=str(fake_chrome)
        )
    assert len(fake_bins.calls) == 0
    assert not (tmp_path / "x.png").exists()
