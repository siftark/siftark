"""Synthetic audit events only. No desktop command is executed, even on failure."""

import re
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    "argv",
    [
        ["ego-browser", "nodejs"],
        ["/usr/local/bin/ego-browser", "--version"],
        ["/usr/bin/env", "LANG=C", "ego-browser", "nodejs"],
        ["/usr/bin/open", "-Ra", "example.app"],
        ["/bin/sh", "-c", "open example.app"],
        ["zsh", "-lc", "ego-browser nodejs"],
        ["osascript", "-e", "ignored"],
        ["fixture.app/Contents/MacOS/siftark-desktop"],
        ["fixture.app/Contents/MacOS/Google Chrome"],
        ["desktop-native/target/release/super-clip"],
    ],
)
def test_desktop_commands_rejected_before_launch(argv):
    for event in ("subprocess.Popen", "os.exec", "os.posix_spawn"):
        with pytest.raises(AssertionError, match="后台测试禁止"):
            sys.audit(event, argv[0], argv, None, None)


@pytest.mark.parametrize("event", ["webbrowser.open", "os.system"])
def test_browser_and_shell_events_are_rejected(event):
    with pytest.raises(AssertionError, match="后台测试禁止"):
        sys.audit(event, b"unused")


def test_guard_intercepts_real_subprocess_boundary(tmp_path):
    # A nonexistent absolute path cannot run anything if the guard regresses.
    with pytest.raises(AssertionError, match="后台测试禁止"):
        subprocess.run([tmp_path / "ego-browser", "nodejs"], check=True)


def test_verification_scripts_do_not_drive_desktop():
    root = Path(__file__).parents[1]
    files = [root / "Makefile", root / "packaging/macos/build_native.py"]
    files.extend(
        path
        for path in (root / "scripts").rglob("*")
        if path.suffix in {".sh", ".py", ".mjs", ".js", ".swift"}
    )
    # Trace the old failure path even when the shell command would run outside pytest.
    unsafe = re.compile(
        r"\b(ego-browser|osascript|createTaskSpace|useTaskSpace|webbrowser\.open)\b"
        r"|(?:^|[\s;/])open\s+-[A-Za-z]"
    )
    for path in files:
        if not path.exists():
            continue
        for number, line in enumerate(path.read_text().splitlines(), 1):
            if not line.lstrip().startswith(("#", "//")):
                assert not unsafe.search(line), f"{path.name}:{number} 请改用离屏或只读验收"


def test_legacy_installer_has_no_applications_write_path():
    source = (Path(__file__).parents[1] / "packaging/macos/build_native.py").read_text()
    assert "/Applications/" not in source
