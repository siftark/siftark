"""清理脚本的删除边界：临时仓库、原件/依赖保护、目录外链接。"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "clean_generated.py"


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "scripts").mkdir(parents=True)
    shutil.copyfile(SCRIPT, root / "scripts" / SCRIPT.name)
    return root


def _write(root: Path, name: str) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("preserve this content")
    return path


def _run(root: Path, *args: str) -> None:
    subprocess.run(
        [sys.executable, "-B", str(root / "scripts" / SCRIPT.name), *args],
        check=True,
        capture_output=True,
        text=True,
    )


def test_clean_preserves_assets_dependencies_and_evidence(tmp_path):
    root = _repo(tmp_path)
    keep = [
        _write(root, name)
        for name in (
            ".venv/lib/pkg.py",
            ".tools/f2-venv/bin/f2",
            "docs/verification-assets/original.txt",
            "logs/desktop-app.log",
            "articles/saved.md",
            "tests/fixtures/sample.egg-info/original.txt",
            "tests/fixtures/sample.iconset/original.png",
        )
    ]
    generated = [
        _write(root, name)
        for name in ("dist/app", ".pytest_cache/nodeids", "src/pkg/__pycache__/pkg.pyc")
    ]
    _run(root, "--dry-run")
    assert all(path.is_file() for path in generated)
    _run(root)
    assert not any(path.exists() for path in generated)
    assert all(path.read_text() == "preserve this content" for path in keep)
    _run(root)  # 重复清理仍保持原件
    assert all(path.is_file() for path in keep)


def test_clean_does_not_follow_directory_symlinks(tmp_path):
    root = _repo(tmp_path)
    outside = tmp_path / "outside"
    asset = _write(outside, "__pycache__/precious.pyc")
    (root / "dist").symlink_to(outside, target_is_directory=True)
    (root / "src").symlink_to(outside, target_is_directory=True)
    (root / "tests").mkdir()
    (root / "tests" / "linked").symlink_to(outside, target_is_directory=True)
    _run(root)
    assert asset.read_text() == "preserve this content"
    assert not (root / "dist").is_symlink()
    assert (root / "src").is_symlink()
    assert (root / "tests" / "linked").is_symlink()
