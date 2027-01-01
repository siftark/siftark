"""Reject desktop launch attempts before pytest hands control to the OS."""

import os
from pathlib import Path

_DESKTOP = {
    "ego-browser",
    "open",
    "osascript",
    "automator",
    "google chrome",
    "google chrome for testing",
    "chrome",
    "chromium",
    "chromedriver",
    "safari",
    "safaridriver",
    "firefox",
    "geckodriver",
    "xdg-open",
    "super-clip",
    "superclip",
    "siftark",
    "siftark-desktop",
    "siftarkdemo",
}
_SHELLS = {"bash", "sh", "zsh", "dash", "fish", "ksh"}
_MESSAGE = "后台测试禁止启动桌面程序或执行内联 shell。请模拟启动调用或使用隔离容器。"


def check_launch(event, args):
    if event in ("webbrowser.open", "os.system"):
        raise AssertionError(_MESSAGE)
    if event not in ("subprocess.Popen", "os.exec", "os.posix_spawn"):
        return
    executable, argv = args[:2]
    program = Path(os.fsdecode(executable)).name.casefold()
    if program in _DESKTOP:
        raise AssertionError(_MESSAGE)
    if isinstance(argv, (str, bytes)):
        return
    if program == "env":
        for i, value in enumerate(argv[1:], 1):
            word = os.fsdecode(value)
            if not word.startswith("-") and "=" not in word:
                check_launch(event, (word, argv[i:]))
                return
    if program in _SHELLS and any(
        os.fsdecode(arg).startswith("-") and "c" in os.fsdecode(arg) for arg in argv[1:2]
    ):
        raise AssertionError(_MESSAGE)
