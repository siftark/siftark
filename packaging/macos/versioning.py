"""Single-source-of-truth version metadata helpers for macOS native packaging."""

from __future__ import annotations

import hashlib
import re
import subprocess
import tomllib
from pathlib import Path

SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")


def read_bundle_version(cargo_toml: Path) -> tuple[str, str]:
    """Read and validate semver version and positive integer build from Cargo.toml."""
    data = tomllib.loads(cargo_toml.read_text(encoding="utf-8"))
    package = data.get("package")
    if not isinstance(package, dict):
        raise ValueError("Cargo.toml 缺少 [package] 段。")
    version = package.get("version")
    if not isinstance(version, str) or not SEMVER_RE.fullmatch(version):
        raise ValueError(f"Cargo.toml 的 version 不是合法 X.Y.Z 版本号：{version!r}")
    metadata = package.get("metadata")
    bundle = metadata.get("bundle") if isinstance(metadata, dict) else None
    build = bundle.get("build") if isinstance(bundle, dict) else None
    if isinstance(build, bool) or not isinstance(build, int) or build <= 0:
        raise ValueError(f"Cargo.toml 缺少正整数 [package.metadata.bundle].build：{build!r}")
    return version, str(build)


def git_release_metadata(project_root: Path) -> dict[str, str | bool]:
    """Collect commit, branch, and dirty flag for release provenance."""

    def git(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            cwd=project_root,
            check=check,
            capture_output=True,
            text=True,
        )

    head = git("rev-parse", "--short=8", "HEAD", check=False)
    if head.returncode != 0:
        sym = git("symbolic-ref", "--short", "HEAD", check=False)
        branch = sym.stdout.strip() if sym.returncode == 0 and sym.stdout.strip() else "main"
        return {"commit": "unborn", "branch": branch, "dirty": True}

    commit = head.stdout.strip()
    branch = git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    dirty = bool(git("status", "--porcelain", "--untracked-files=all").stdout.strip())
    return {"commit": commit, "branch": branch, "dirty": dirty}


def sha256_file(path: Path) -> str:
    """Compute SHA-256 hex digest of a file without loading it fully into memory."""
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()
