"""Locate yt-dlp binaries and finished downloads in an output template directory."""

from __future__ import annotations

import contextlib
import os
import shutil
import sys
import sysconfig
from pathlib import Path

__all__ = ["find_download", "find_ytdlp"]


def _is_executable_file(path: Path) -> bool:
    try:
        return path.is_file() and os.access(path, os.X_OK)
    except OSError:
        return False


def _candidate_ytdlp_paths() -> list[Path]:
    exe_name = "yt-dlp.exe" if os.name == "nt" else "yt-dlp"
    candidates: list[Path] = []
    # App runtime sibling binary (e.g. bundled .app/Contents/Resources/runtime/bin/yt-dlp).
    with contextlib.suppress(OSError):
        candidates.append(Path(sys.executable).resolve().parent / exe_name)
    # Trusted standard install locations independent of GUI launch PATH.
    if os.name == "posix":
        candidates.extend(
            [
                Path("/opt/homebrew/bin") / exe_name,
                Path("/usr/local/bin") / exe_name,
                Path.home() / ".local" / "bin" / exe_name,
            ]
        )
    # Active venv/system scripts and user-scheme Python scripts directory.
    scripts_dir = sysconfig.get_path("scripts")
    if scripts_dir:
        candidates.append(Path(scripts_dir) / exe_name)
    user_scheme = "nt_user" if os.name == "nt" else "posix_user"
    try:
        user_scripts = sysconfig.get_path("scripts", user_scheme)
    except KeyError:
        user_scripts = None
    if user_scripts:
        candidates.append(Path(user_scripts) / exe_name)
    return candidates


def find_ytdlp(explicit: str | Path | None = None) -> str | None:
    """Resolve ``yt-dlp`` from explicit config, app runtime, trusted bins, then ``PATH``.

    Returns an executable path string or ``None`` when no usable binary is found.
    When ``explicit`` is given, it is validated directly without silently falling back.
    """
    if explicit is not None:
        raw = str(explicit).strip()
        if not raw:
            return None
        cand = Path(raw).expanduser()
        return str(cand) if _is_executable_file(cand) else None
    env_bin = os.environ.get("SIFTARK_YTDLP_BIN", "").strip()
    if env_bin:
        cand = Path(env_bin).expanduser()
        if _is_executable_file(cand):
            return str(cand)
    seen: set[Path] = set()
    for cand in _candidate_ytdlp_paths():
        try:
            key = cand.resolve()
        except OSError:
            continue
        if key in seen:
            continue
        seen.add(key)
        if _is_executable_file(cand):
            return str(cand)
    found = shutil.which("yt-dlp")
    if found and _is_executable_file(Path(found)):
        return found
    return None


def find_download(dest: Path, *, subtitle_language: str | None = None) -> Path | None:
    """Prefer the requested subtitle language, then the first completed template match."""
    patterns = [f"{dest.name}.*"]
    if subtitle_language is not None:
        patterns.insert(0, f"{dest.name}.{subtitle_language}.*")
    for pattern in patterns:
        for path in sorted(dest.parent.glob(pattern)):
            if path.is_file() and not path.name.endswith(".part"):
                return path
    return None
