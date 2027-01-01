"""Guards verifying macOS browser-host and launcher PATH enrichment."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BROWSER_HOST = ROOT / "packaging/macos/browser-host"
LAUNCHER = ROOT / "packaging/macos/siftark"


def _stage_fake_bundle(tmp_path: Path) -> tuple[Path, Path]:
    resources = tmp_path / "Siftark.app/Contents/Resources"
    host = resources / "browser/host"
    runtime_bin = resources / "runtime/bin"
    host.parent.mkdir(parents=True)
    runtime_bin.mkdir(parents=True)
    shutil.copy2(BROWSER_HOST, host)
    host.chmod(host.stat().st_mode | stat.S_IXUSR)
    stub_python = runtime_bin / "python3"
    stub_python.write_text("#!/bin/sh\nprintf '%s\\n' \"$PATH\"\n", encoding="utf-8")
    stub_python.chmod(0o755)
    return host, runtime_bin


def test_launcher_scripts_pass_shell_syntax_check() -> None:
    sh_res = subprocess.run(["sh", "-n", str(BROWSER_HOST)], capture_output=True, text=True)
    assert sh_res.returncode == 0, sh_res.stderr
    launcher_res = subprocess.run(["sh", "-n", str(LAUNCHER)], capture_output=True, text=True)
    assert launcher_res.returncode == 0, launcher_res.stderr


def test_browser_host_enriches_minimal_path(tmp_path: Path) -> None:
    host, runtime_bin = _stage_fake_bundle(tmp_path)
    fake_home = tmp_path / "home"
    local_bin = fake_home / ".local/bin"
    py312_bin = fake_home / "Library/Python/3.12/bin"
    local_bin.mkdir(parents=True)
    py312_bin.mkdir(parents=True)
    env = {
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(fake_home),
        "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
    }
    proc = subprocess.run(
        [str(host), "chrome-extension://example/"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    parts = proc.stdout.strip().split(":")
    assert parts[0] == "/usr/bin"
    for expected in (str(runtime_bin.resolve()), str(local_bin), str(py312_bin)):
        assert expected in parts, f"missing {expected} in {parts}"
        assert parts.index(expected) > parts.index("/usr/bin")
    assert len(parts) == len(set(parts))


def test_browser_host_handles_empty_isolated_home_without_glob_error(tmp_path: Path) -> None:
    host, runtime_bin = _stage_fake_bundle(tmp_path)
    empty_home = tmp_path / "empty-home"
    empty_home.mkdir()
    env = {
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(empty_home),
        "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
    }
    proc = subprocess.run(
        [str(host), "chrome-extension://example/"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    out = proc.stdout.strip()
    assert "*" not in out
    parts = out.split(":")
    assert parts[0] == "/usr/bin"
    assert str(runtime_bin.resolve()) in parts
