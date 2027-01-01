"""Locate finished yt-dlp files in the directory of an output template."""

from pathlib import Path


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
