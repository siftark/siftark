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


def test_secret_is_available_enforces_default_secrets_dir_confinement(
    tmp_path, monkeypatch
):
    from siftark.policy.secrets import secret_is_available

    sdir = tmp_path / "app-secrets"
    sdir.mkdir()
    inside = sdir / "ok"
    inside.write_text("val", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("nope", encoding="utf-8")
    escape_link = sdir / "escape"
    escape_link.symlink_to(outside)

    monkeypatch.setenv("SIFTARK_SECRETS_DIR", str(sdir))
    assert secret_is_available(str(inside)) is True
    assert secret_is_available(str(outside)) is False
    assert secret_is_available(str(escape_link)) is False


def test_macos_keychain_set_uses_stdin_never_argv(monkeypatch):
    from types import SimpleNamespace

    from siftark.policy import secrets as sec

    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(sec.sys, "platform", "darwin")
    monkeypatch.setattr(sec.subprocess, "run", fake_run)

    backend = sec.MacOSKeychainBackend()
    secret_val = "sk-super-secret-value-999"
    backend.set("app.siftark.desktop", "openai", secret_val)

    assert len(calls) == 1
    cmd, kwargs = calls[0]
    assert cmd == ["/usr/bin/security", "-i"]
    assert secret_val not in " ".join(cmd)
    assert secret_val.encode("utf-8").hex() in kwargs["input"]
    assert "add-generic-password" in kwargs["input"]
    assert secret_val not in kwargs["input"]  # hex-encoded on stdin, never plaintext argv


def test_secret_is_available_checks_keychain_existence(monkeypatch):
    from types import SimpleNamespace

    from siftark.policy import secrets as sec

    seen = []

    def fake_run(cmd, **kwargs):
        seen.append(cmd)
        return SimpleNamespace(returncode=1, stdout="", stderr="not found")

    monkeypatch.setattr(sec.sys, "platform", "darwin")
    monkeypatch.setattr(sec.subprocess, "run", fake_run)

    assert sec.secret_is_available("keychain:missing") is False
    assert seen == [
        ["/usr/bin/security", "find-generic-password", "-s", sec.KEYCHAIN_SERVICE, "-a", "missing"]
    ]
