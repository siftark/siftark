"""clipctl snapshot 子命令冒烟测试（monkeypatch 服务工厂，零真实渲染）。"""

from __future__ import annotations

import pytest

from siftark.cli import main
from siftark.snapshot import SnapshotError


class _StubService:
    """替身 ClipService：snapshot 返回可配置结果 / 可抛错。"""

    result: dict = {
        "resource_id": "01H0STUBRESOURCE000000000A",
        "capture_id": "01H0STUBCAPTURE0000000000B",
        "path": "captures/01H0STUBCAPTURE0000000000B/screenshots/2026-10-04-snapshot.webp",
        "bytes": 4242,
        "downsampled": True,
    }
    error: Exception | None = None

    def __init__(self, cfg, **_kwargs) -> None:  # noqa: ANN001 —— 与 ClipService 构造签名兼容
        pass

    def snapshot(self, resource_id: str, *, chrome_bin=None, cwebp_bin="cwebp") -> dict:
        if self.error is not None:
            raise self.error
        out = dict(self.result)
        out["resource_id"] = resource_id
        return out


@pytest.fixture
def stub_service(monkeypatch):
    _StubService.error = None
    monkeypatch.setattr("siftark.cli.app.ClipService", _StubService)
    return _StubService


def test_cli_snapshot_smoke_downsampled(stub_service, tmp_path, capsys):
    assert main(["snapshot", "01H0SOMERESOURCE0000000000", "--root", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "resource_id: 01H0SOMERESOURCE0000000000" in out
    assert "capture_id:" in out
    assert "路径: captures/" in out
    assert "screenshots/2026-10-04-snapshot.webp" in out
    assert "大小: 4242 字节" in out
    assert "已降采样" in out  # 条目注明「已降采样」


def test_cli_snapshot_not_downsampled(stub_service, tmp_path, capsys):
    stub_service.result = {**stub_service.result, "downsampled": False}
    assert main(["snapshot", "01H0SOMERESOURCE0000000000", "--root", str(tmp_path)]) == 0
    assert "未降采样" in capsys.readouterr().out


def test_cli_snapshot_error_exit_code(stub_service, tmp_path, capsys):
    stub_service.error = SnapshotError("chrome_missing")
    assert main(["snapshot", "01H0SOMERESOURCE0000000000", "--root", str(tmp_path)]) == 1
    captured = capsys.readouterr()
    assert "chrome_missing" in captured.err
    assert "错误" in captured.err
