"""凭证引用读取（铁律 3）：secrets_dir 全部注入临时目录，绝不碰真实 ~/.secrets。"""

from __future__ import annotations

from pathlib import Path

import pytest

from siftark.policy.secrets import SecretRefError, read_secret


@pytest.fixture
def secrets_dir(tmp_path: Path) -> Path:
    d = tmp_path / "secrets"
    d.mkdir()
    (d / "api_key").write_text("  sk-test-123456  \n", encoding="utf-8")
    return d


def test_reads_and_strips(secrets_dir):
    assert read_secret(str(secrets_dir / "api_key"), secrets_dir=secrets_dir) == "sk-test-123456"


def test_tilde_expansion_respects_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    root = tmp_path / ".secrets"
    root.mkdir()
    (root / "k").write_text(" v \n", encoding="utf-8")
    assert read_secret("~/.secrets/k", secrets_dir="~/.secrets") == "v"


def test_relative_ref_rejected(secrets_dir):
    with pytest.raises(SecretRefError):
        read_secret("api_key", secrets_dir=secrets_dir)


def test_dotdot_escape_rejected(secrets_dir):
    outside = secrets_dir.parent / "outside"
    outside.write_text("x", encoding="utf-8")
    with pytest.raises(SecretRefError):
        read_secret(str(secrets_dir / ".." / "outside"), secrets_dir=secrets_dir)


def test_absolute_path_outside_root_rejected(secrets_dir):
    with pytest.raises(SecretRefError):
        read_secret("/etc/passwd", secrets_dir=secrets_dir)


def test_missing_file_rejected(secrets_dir):
    with pytest.raises(SecretRefError):
        read_secret(str(secrets_dir / "nope"), secrets_dir=secrets_dir)


def test_directory_ref_rejected(secrets_dir):
    with pytest.raises(SecretRefError):
        read_secret(str(secrets_dir), secrets_dir=secrets_dir)


def test_error_message_contains_no_secret_content(secrets_dir):
    (secrets_dir / "real").write_text("TOPSECRET-VALUE-XYZ", encoding="utf-8")
    with pytest.raises(SecretRefError) as excinfo:
        read_secret(str(secrets_dir / "missing"), secrets_dir=secrets_dir)
    assert "TOPSECRET-VALUE-XYZ" not in str(excinfo.value)
    assert "sk-test-123456" not in str(excinfo.value)
