"""take_snapshot 全链单测：串接、政策红线、临时文件清理（全离线 mock）。

文件名避开 tests/adapters/test_pipeline.py（无 __init__.py 的测试树内
同名文件会被 pytest 拒绝）。
"""

from __future__ import annotations

import dataclasses
import hashlib
from datetime import datetime
from pathlib import Path

import pytest

from siftark.policy import NetworkForbidden
from siftark.snapshot import SnapshotError, take_snapshot

PUBLIC_URL = "https://example.com/post/hello"
LOSSLESS_BYTES = len(b"WEBP-LOSSLESS-BYTES" * 2)
RESIZED_BYTES = len(b"WEBP-RESIZED")


def _tight(policy, **snapshot_overrides):
    """默认政策替换 snapshot 节字段（frozen dataclass → dataclasses.replace）。"""
    snap = dataclasses.replace(policy.snapshot, **snapshot_overrides)
    return dataclasses.replace(policy, snapshot=snap)


def _today_name() -> str:
    return f"{datetime.now().strftime('%Y-%m-%d')}-snapshot.webp"


# ---------------------------------------------------------------------------
# 全链
# ---------------------------------------------------------------------------


def test_take_snapshot_full_chain(fake_bins, fake_chrome, guard, policy, tmp_path):
    dest = tmp_path / "dest"
    result = take_snapshot(
        PUBLIC_URL, dest, policy=policy, guard=guard, chrome_bin=str(fake_chrome)
    )

    final_name = _today_name()
    assert result.webp_path == Path(final_name)  # 相对 dest_dir
    assert result.downsampled is False
    assert result.bytes == LOSSLESS_BYTES
    assert result.sha256 == hashlib.sha256(b"WEBP-LOSSLESS-BYTES" * 2).hexdigest()

    final = dest / final_name
    assert final.is_file()
    assert final.read_bytes() == b"WEBP-LOSSLESS-BYTES" * 2
    # 目录内只有最终文件：无 .tmp-* 残留
    assert [p.name for p in dest.iterdir()] == [final_name]
    # 链路顺序：Chrome 渲染 → 一次 cwebp 无损（默认政策 500KB 红线未超）
    assert len(fake_bins.chrome_calls) == 1
    assert len(fake_bins.cwebp_calls) == 1


def test_take_snapshot_downscale_chain(fake_bins, fake_chrome, guard, policy, tmp_path):
    small = _tight(policy, max_lossless_bytes=10)
    result = take_snapshot(
        PUBLIC_URL, tmp_path / "dest", policy=small, guard=guard, chrome_bin=str(fake_chrome)
    )
    assert result.downsampled is True
    assert result.bytes == RESIZED_BYTES
    assert result.sha256 == hashlib.sha256(b"WEBP-RESIZED").hexdigest()
    # 两次 cwebp：无损 + 降采样重编码
    assert len(fake_bins.cwebp_calls) == 2
    assert any("-resize" in c for c in fake_bins.cwebp_calls)


# ---------------------------------------------------------------------------
# 异常路径与临时文件纪律
# ---------------------------------------------------------------------------


def test_take_snapshot_cleanup_on_encode_failure(fake_bins, fake_chrome, guard, policy, tmp_path):
    fake_bins.cwebp_rc = 1  # 渲染成功、编码失败
    dest = tmp_path / "dest"
    with pytest.raises(SnapshotError) as exc:
        take_snapshot(PUBLIC_URL, dest, policy=policy, guard=guard, chrome_bin=str(fake_chrome))
    assert exc.value.category == "encode_failed"
    # dest 无 .tmp webp 残留
    assert dest.is_dir() and list(dest.iterdir()) == []
    # 系统 tempfile 里的中间 png 已清理（TemporaryDirectory 异常即清）
    chrome_cmd = fake_bins.chrome_calls[0]
    png_path = Path(
        next(a.split("=", 1)[1] for a in chrome_cmd if a.startswith("--screenshot="))
    )
    assert not png_path.exists()
    assert not png_path.parent.exists()


def test_take_snapshot_guard_refusal_no_files_no_subprocess(
    fake_bins, fake_chrome, guard, policy, tmp_path
):
    dest = tmp_path / "dest"
    with pytest.raises(NetworkForbidden):
        take_snapshot(
            "http://192.168.1.5/inner", dest, policy=policy, guard=guard,
            chrome_bin=str(fake_chrome),
        )
    assert fake_bins.calls == []
    assert not dest.exists() or list(dest.iterdir()) == []


def test_take_snapshot_refuses_existing_final_name(fake_bins, fake_chrome, guard, policy, tmp_path):
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / _today_name()).write_bytes(b"OLD-SNAPSHOT")
    with pytest.raises(SnapshotError) as exc:
        take_snapshot(PUBLIC_URL, dest, policy=policy, guard=guard, chrome_bin=str(fake_chrome))
    assert exc.value.category == "already_exists"
    assert fake_bins.calls == []  # 落名前即拒：不起 Chrome
    assert (dest / _today_name()).read_bytes() == b"OLD-SNAPSHOT"  # 旧快照不被覆盖
