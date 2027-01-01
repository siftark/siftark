"""default_config / LibraryConfig 单测：root 解析优先级与派生路径。"""

from __future__ import annotations

from pathlib import Path

from siftark.service import DEFAULT_LIBRARY_ROOT, LibraryConfig, default_config


def test_explicit_root_wins_over_env_and_default(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("CLIP_LIBRARY_ROOT", "/from/env")
    cfg = default_config(tmp_path)
    assert cfg.library_root == tmp_path


def test_env_var_beats_default(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("CLIP_LIBRARY_ROOT", str(tmp_path))
    cfg = default_config()
    assert cfg.library_root == tmp_path


def test_default_is_real_library_root(monkeypatch):
    monkeypatch.delenv("SIFTARK_LIBRARY_ROOT", raising=False)
    monkeypatch.delenv("CLIP_LIBRARY_ROOT", raising=False)
    cfg = default_config()
    assert cfg.library_root == DEFAULT_LIBRARY_ROOT.expanduser()
    assert cfg.library_root == Path("~/Documents/Siftark Library").expanduser()


def test_derived_paths_follow_skeleton(tmp_path: Path):
    cfg = default_config(tmp_path)
    assert cfg.policy_path == tmp_path / "policy" / "policy.json"
    assert cfg.catalog_path == tmp_path / "catalog.sqlite"
    assert cfg.objects_root == tmp_path / "objects"
    assert cfg.cache_media_root == tmp_path / "cache" / "media"
    assert cfg.jobs_root == tmp_path / "jobs"
    assert cfg.exports_root == tmp_path / "exports"


def test_frozen(tmp_path: Path):
    cfg = LibraryConfig(library_root=tmp_path)
    try:
        cfg.library_root = tmp_path / "other"  # type: ignore[misc]
    except Exception as exc:  # noqa: BLE001 - frozen dataclass 抛 FrozenInstanceError
        assert isinstance(exc, AttributeError)
    else:
        raise AssertionError("LibraryConfig 应为 frozen")
