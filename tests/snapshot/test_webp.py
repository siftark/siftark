"""webp 单测：无损编码 + 政策红线三分支（全离线 mock cwebp）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from siftark.policy.engine import SnapshotConfig
from siftark.snapshot import SnapshotError, enforce_policy, to_lossless_webp
from siftark.snapshot.webp import to_webp

#: FakeBins 默认产物字节数（conftest）
LOSSLESS_BYTES = len(b"WEBP-LOSSLESS-BYTES" * 2)
RESIZED_BYTES = len(b"WEBP-RESIZED")


def _mk_png(tmp_path: Path) -> Path:
    p = tmp_path / "in.png"
    p.write_bytes(b"PNG")
    return p


# ---------------------------------------------------------------------------
# to_lossless_webp
# ---------------------------------------------------------------------------


def test_to_lossless_webp_ok(fake_bins, tmp_path):
    png, webp = _mk_png(tmp_path), tmp_path / "out.webp"
    n = to_lossless_webp(png, webp)
    assert n == LOSSLESS_BYTES == webp.stat().st_size
    cmd = fake_bins.cwebp_calls[0]
    assert cmd[0] == "cwebp"
    assert "-lossless" in cmd and "-quiet" in cmd
    assert str(png) in cmd
    assert cmd[cmd.index("-o") + 1] == str(webp)


def test_to_lossless_webp_nonzero_exit_fails(fake_bins, tmp_path):
    fake_bins.cwebp_rc = 1
    with pytest.raises(SnapshotError) as exc:
        to_lossless_webp(_mk_png(tmp_path), tmp_path / "out.webp")
    assert exc.value.category == "encode_failed"


def test_to_lossless_webp_missing_binary(fake_bins, monkeypatch, tmp_path):
    monkeypatch.setattr("shutil.which", lambda name: None)  # PATH 上没有 cwebp
    with pytest.raises(SnapshotError) as exc:
        to_lossless_webp(_mk_png(tmp_path), tmp_path / "out.webp")
    assert exc.value.category == "encode_failed"
    assert fake_bins.calls == []  # 缺二进制：不起 subprocess


# ---------------------------------------------------------------------------
# enforce_policy
# ---------------------------------------------------------------------------


def _mk_webp(tmp_path: Path, *, content: bytes = b"WEBP-LOSSLESS-BYTES" * 2) -> Path:
    p = tmp_path / "snap.webp"
    p.write_bytes(content)
    return p


def test_enforce_within_limit_keeps_original(fake_bins, tmp_path):
    webp = _mk_webp(tmp_path)
    snap = SnapshotConfig(max_lossless_bytes=512000, allow_downscale=True, long_edge_px=1600)
    outcome = enforce_policy(webp, snap)
    assert outcome.downsampled is False
    assert outcome.bytes == LOSSLESS_BYTES
    assert outcome.final_path == webp
    assert fake_bins.calls == []  # 未超限：零二次编码
    assert webp.read_bytes() == b"WEBP-LOSSLESS-BYTES" * 2  # 原样


def test_to_webp_defaults_to_fast_q85_m2_mt(fake_bins, tmp_path):
    png, webp = _mk_png(tmp_path), tmp_path / "fast.webp"
    to_webp(png, webp)
    cmd = fake_bins.cwebp_calls[0]
    assert cmd[0] == "cwebp"
    assert cmd[1:7] == ["-q", "85", "-m", "2", "-mt", "-quiet"]
    assert "-lossless" not in cmd


def test_enforce_over_limit_downscales_with_resize_args(fake_bins, tmp_path):
    webp = _mk_webp(tmp_path)
    snap = SnapshotConfig(max_lossless_bytes=10, allow_downscale=True, long_edge_px=1600)
    outcome = enforce_policy(webp, snap, cwebp_bin="cwebp")
    assert outcome.downsampled is True
    assert outcome.bytes == RESIZED_BYTES
    assert outcome.final_path == webp
    # 二次 cwebp 收到 -resize 0 1600（0 = 保持宽高比）以及默认 -q 85 -m 2 -mt
    cmd = fake_bins.cwebp_calls[0]
    assert cmd[cmd.index("-resize") + 1] == "0"
    assert cmd[cmd.index("-resize") + 2] == "1600"
    assert cmd[1:6] == ["-q", "85", "-m", "2", "-mt"]
    assert "-lossless" not in cmd
    assert webp.read_bytes() == b"WEBP-RESIZED"  # 已原地替换为降采样版


def test_enforce_over_limit_lossless_mode_preserved(fake_bins, tmp_path):
    webp = _mk_webp(tmp_path)
    snap = SnapshotConfig(max_lossless_bytes=10, allow_downscale=True, long_edge_px=1600)
    outcome = enforce_policy(webp, snap, lossless=True, cwebp_bin="cwebp")
    assert outcome.downsampled is True
    cmd = fake_bins.cwebp_calls[0]
    assert "-lossless" in cmd
    assert "-q" not in cmd


def test_enforce_over_limit_policy_forbids_downscale(fake_bins, tmp_path):
    webp = _mk_webp(tmp_path)
    snap = SnapshotConfig(max_lossless_bytes=10, allow_downscale=False, long_edge_px=1600)
    outcome = enforce_policy(webp, snap)
    assert outcome.downsampled is False  # 政策禁止就不动
    assert outcome.bytes == LOSSLESS_BYTES
    assert fake_bins.calls == []  # 不二次编码
    assert webp.read_bytes() == b"WEBP-LOSSLESS-BYTES" * 2


def test_enforce_still_over_after_downscale_keeps_downsampled(fake_bins, tmp_path):
    webp = _mk_webp(tmp_path)
    # 阈值 5 < 降采样后的 13 字节：仍超限 → 保留降采样版，不再无限缩
    snap = SnapshotConfig(max_lossless_bytes=5, allow_downscale=True, long_edge_px=1600)
    outcome = enforce_policy(webp, snap)
    assert outcome.downsampled is True
    assert outcome.bytes == RESIZED_BYTES
    assert webp.read_bytes() == b"WEBP-RESIZED"
    assert len(fake_bins.cwebp_calls) == 1  # 只缩一次，无循环


def test_enforce_resize_encode_failure_keeps_original(fake_bins, tmp_path):
    webp = _mk_webp(tmp_path)
    fake_bins.cwebp_rc = 1
    snap = SnapshotConfig(max_lossless_bytes=10, allow_downscale=True, long_edge_px=1600)
    with pytest.raises(SnapshotError) as exc:
        enforce_policy(webp, snap)
    assert exc.value.category == "encode_failed"
    # 失败不替换：原无损版原样，且无 .tmp 残留
    assert webp.read_bytes() == b"WEBP-LOSSLESS-BYTES" * 2
    assert [p.name for p in tmp_path.iterdir()] == ["snap.webp"]


def test_snapshot_error_rejects_unknown_category():
    with pytest.raises(ValueError):
        SnapshotError("leaked_url_detail")  # 只允许 SNAPSHOT_CATEGORIES 内的固定脱敏类别
