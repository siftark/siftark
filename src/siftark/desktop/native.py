"""Launch a local Rust build from a source checkout. No service initialisation here."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from siftark.desktop.sample import SAMPLE_ROOT
from siftark.service import default_config


def launch(root: str | None, *, sample: bool) -> int:
    target = Path(__file__).resolve().parents[3] / "desktop-native" / "target"
    binary = next(
        (
            cand
            for cand in (
                target / "release" / "siftark-desktop",
                target / "debug" / "siftark-desktop",
                target / "release" / "super-clip",
                target / "debug" / "super-clip",
            )
            if cand.is_file()
        ),
        None,
    )
    if binary is None:
        print("请先运行 make native 构建 macOS 原生窗口。", file=sys.stderr)
        return 1
    env = os.environ.copy()
    env["CLIP_NATIVE_PYTHON"] = sys.executable
    env.pop("CLIP_NATIVE_SAMPLE_ROOT", None)
    if sample:
        env["CLIP_NATIVE_SAMPLE"] = "1"
        library = Path(root) if root else SAMPLE_ROOT
    else:
        env.pop("CLIP_NATIVE_SAMPLE", None)
        library = default_config(root).library_root
    resolved = str(library.expanduser().resolve())
    env["SIFTARK_LIBRARY_ROOT"] = resolved
    env["CLIP_LIBRARY_ROOT"] = resolved
    return subprocess.run([binary], env=env, check=False).returncode
