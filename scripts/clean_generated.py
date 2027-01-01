#!/usr/bin/env python3
"""清理本仓库可重建的构建/测试缓存；不扫描库数据、依赖环境或验收原件。"""

from __future__ import annotations

import argparse
import os
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GENERATED = (
    "dist",
    "build",
    ".pytest_cache",
    ".ruff_cache",
    "htmlcov",
    ".coverage",
    ":memory:.ses",
)


def candidates() -> list[Path]:
    paths = [
        ROOT / name
        for name in GENERATED
        if (ROOT / name).exists() or (ROOT / name).is_symlink()
    ]
    for name in ("src", "tests", "scripts", "packaging"):
        base = ROOT / name
        if base.is_symlink():
            continue
        for current, dirs, _files in os.walk(base, followlinks=False):
            for dirname in list(dirs):
                path = Path(current) / dirname
                if path.is_symlink():
                    dirs.remove(dirname)
                elif dirname == "__pycache__":
                    paths.append(path)
                    dirs.remove(dirname)
    for name, pattern in (("src", "*.egg-info"), ("packaging/macos", "*.iconset")):
        base = ROOT / name
        if any(parent.is_symlink() for parent in (base, *base.parents) if parent != ROOT):
            continue
        paths.extend(sorted(base.glob(pattern)))
    return paths


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="仅列出，不删除")
    args = parser.parse_args()
    paths = candidates()
    for path in paths:
        print(path.relative_to(ROOT))
        if args.dry_run:
            continue
        if path.is_symlink() or path.is_file():
            path.unlink()
        else:
            shutil.rmtree(path)
    print(f"{'可清理' if args.dry_run else '已清理'} {len(paths)} 项。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
