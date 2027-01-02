"""Unit tests for OS-aware path resolvers in ``siftark.paths``."""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

from siftark import paths


def test_paths_module_has_zero_internal_siftark_imports() -> None:
    source = Path(paths.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("siftark"), alias.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("siftark"), node.module


def test_darwin_preserves_exact_v01_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setenv("HOME", str(tmp_path))

    assert paths.default_config_path(expand=False) == Path(
        "~/Library/Application Support/Siftark/config.json"
    )
    assert paths.default_config_path() == (
        tmp_path / "Library/Application Support/Siftark/config.json"
    )
    assert paths.default_secrets_dir() == tmp_path / "Library/Application Support/Siftark/secrets"
    assert paths.default_sample_root() == (
        tmp_path / "Library/Application Support/Siftark/Sample Library"
    )
    assert paths.default_embedding_cache_dir() == (
        tmp_path / "Library/Application Support/Siftark/models/qwen3-embedding-0.6b"
    )
    assert paths.default_library_root() == tmp_path / "Documents/Siftark Library"
    assert paths.default_backup_root() == tmp_path / "Documents/Siftark Backups"
    assert (
        paths.claude_desktop_config_hint()
        == "~/Library/Application Support/Claude/claude_desktop_config.json"
    )


def test_linux_xdg_defaults_without_env_vars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)

    assert paths.default_config_path() == tmp_path / ".config/siftark/config.json"
    assert paths.default_secrets_dir() == tmp_path / ".config/siftark/secrets"
    assert paths.default_secrets_dir(expand=False) == Path("~/.config/siftark/secrets")
    assert paths.default_library_root() == tmp_path / ".local/share/siftark/library"
    assert paths.default_backup_root() == tmp_path / ".local/share/siftark/backups"
    assert paths.default_sample_root() == tmp_path / ".local/share/siftark/sample"
    assert paths.default_embedding_cache_dir() == (
        tmp_path / ".cache/siftark/models/qwen3-embedding-0.6b"
    )
    assert paths.claude_desktop_config_hint() == "~/.config/Claude/claude_desktop_config.json"


def test_linux_xdg_env_vars_evaluated_dynamically_and_reject_relative(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("HOME", str(tmp_path))

    cfg_base = tmp_path / "custom-cfg"
    data_base = tmp_path / "custom-data"
    cache_base = tmp_path / "custom-cache"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(cfg_base))
    monkeypatch.setenv("XDG_DATA_HOME", str(data_base))
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache_base))

    assert paths.default_config_path() == cfg_base / "siftark/config.json"
    assert paths.default_secrets_dir() == cfg_base / "siftark/secrets"
    assert paths.default_library_root() == data_base / "siftark/library"
    assert paths.default_backup_root() == data_base / "siftark/backups"
    assert paths.default_sample_root() == data_base / "siftark/sample"
    assert paths.default_embedding_cache_dir() == (
        cache_base / "siftark/models/qwen3-embedding-0.6b"
    )
    assert (
        paths.claude_desktop_config_hint()
        == f"{cfg_base.as_posix()}/Claude/claude_desktop_config.json"
    )

    # Relative XDG paths are ignored per XDG Base Directory Specification.
    monkeypatch.setenv("XDG_CONFIG_HOME", "relative/config")
    monkeypatch.setenv("XDG_DATA_HOME", "relative/data")
    monkeypatch.setenv("XDG_CACHE_HOME", "relative/cache")
    assert paths.default_config_path() == tmp_path / ".config/siftark/config.json"
    assert paths.default_library_root() == tmp_path / ".local/share/siftark/library"
    assert paths.default_embedding_cache_dir() == (
        tmp_path / ".cache/siftark/models/qwen3-embedding-0.6b"
    )
