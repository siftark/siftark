"""Guards keeping native client version, build number, changelog, and packager in sync."""

from __future__ import annotations

import importlib.util
import re
import subprocess
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CARGO_TOML = ROOT / "desktop-native/Cargo.toml"
CARGO_LOCK = ROOT / "desktop-native/Cargo.lock"
CHANGELOG = ROOT / "CHANGELOG.md"
BUILD_NATIVE = ROOT / "packaging/macos/build_native.py"
VERSIONING = ROOT / "packaging/macos/versioning.py"


def _load_versioning():
    spec = importlib.util.spec_from_file_location("clip_macos_versioning", VERSIONING)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_cargo_manifest_lock_changelog_and_packager_stay_in_sync() -> None:
    versioning = _load_versioning()
    version, build = versioning.read_bundle_version(CARGO_TOML)
    assert re.fullmatch(r"\d+\.\d+\.\d+", version)
    assert int(build) > 0

    lock_data = tomllib.loads(CARGO_LOCK.read_text(encoding="utf-8"))
    packages = [pkg for pkg in lock_data["package"] if pkg["name"] == "siftark-desktop"]
    assert len(packages) == 1
    assert packages[0]["version"] == version

    if CHANGELOG.exists():
        changelog_text = CHANGELOG.read_text(encoding="utf-8")
        first_heading = re.search(r"^## v[^\n]+$", changelog_text, flags=re.MULTILINE)
        assert first_heading is not None
        assert first_heading.group(0).startswith(f"## v{version} (Build {build})")

    packager_text = BUILD_NATIVE.read_text(encoding="utf-8")
    assert "read_bundle_version" in packager_text
    assert 'dist" / f"Siftark-{version}"' in packager_text
    assert "version_manifest.exists()" in packager_text
    assert re.search(r'CFBundleVersion\s*=\s*"\d+"', packager_text) is None


def test_git_release_metadata_detects_untracked_even_when_hidden(tmp_path: Path) -> None:
    versioning = _load_versioning()
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "--quiet"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "status.showUntrackedFiles", "no"], cwd=repo, check=True)
    (repo / "tracked.txt").write_text("ok\n", encoding="utf-8")
    subprocess.run(["git", "add", "tracked.txt"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "--quiet", "-m", "init"], cwd=repo, check=True)
    assert versioning.git_release_metadata(repo)["dirty"] is False
    (repo / "new.py").write_text("x = 1\n", encoding="utf-8")
    assert versioning.git_release_metadata(repo)["dirty"] is True


@pytest.mark.parametrize(
    "content",
    [
        '[package]\nname = "super-clip"\nversion = "0.7"\n[package.metadata.bundle]\nbuild = 11\n',
        '[package]\nname = "super-clip"\nversion = "0.7.0"\n',
        '[package]\nname = "super-clip"\nversion = "0.7.0"\n[package.metadata.bundle]\nbuild = 0\n',
        (
            '[package]\nname = "super-clip"\nversion = "0.7.0"\n'
            "[package.metadata.bundle]\nbuild = true\n"
        ),
        (
            '[package]\nname = "super-clip"\nversion = "0.7.0"\n'
            '[package.metadata.bundle]\nbuild = "11"\n'
        ),
    ],
)
def test_read_bundle_version_rejects_invalid_metadata(tmp_path: Path, content: str) -> None:
    versioning = _load_versioning()
    cargo = tmp_path / "Cargo.toml"
    cargo.write_text(content, encoding="utf-8")
    with pytest.raises(ValueError):
        versioning.read_bundle_version(cargo)
