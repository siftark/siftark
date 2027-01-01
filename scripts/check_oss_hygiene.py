#!/usr/bin/env python3
"""Automated OSS hygiene, host-path, and governance guard for Siftark.

Runs generic public-repository hygiene checks by default. For private local
audits with an additional denylist, pass one or more ``--patterns-file`` files
(one regex per line, or ``rule_id<TAB>regex``; blank lines and ``#`` comments
are ignored).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

REQUIRED_GOVERNANCE_FILES = (
    "LICENSE",
    "NOTICE",
    "TRADEMARKS.md",
    "THIRD_PARTY_NOTICES.txt",
    "SECURITY.md",
    "CONTRIBUTING.md",
    "CHANGELOG.md",
    "README.md",
    "README_zh.md",
)

SKIP_DIRS = frozenset(
    {
        ".git",
        ".venv",
        ".pytest_cache",
        ".ruff_cache",
        "__pycache__",
        "dist",
        "build",
        "target",
        "node_modules",
    }
)

SKIP_FILES = frozenset({"uv.lock", "Cargo.lock"})

BINARY_SUFFIXES = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
        ".icns",
        ".ico",
        ".gif",
        ".pdf",
        ".zip",
        ".dmg",
        ".tar",
        ".gz",
        ".whl",
        ".pyc",
        ".pyo",
        ".dylib",
        ".so",
        ".a",
        ".o",
        ".sqlite",
        ".woff",
        ".woff2",
        ".ttf",
        ".otf",
    }
)

_PLACEHOLDER_USERS = "example/|private/|alice/|bob/|demo/|user/|you/|test/"

# Generic public OSS checks (zero personal identifiers embedded in this file).
GENERIC_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "hardcoded_macos_user_path",
        re.compile(rf"/Users/(?!(?:<|{_PLACEHOLDER_USERS}))[A-Za-z0-9._-]+/"),
    ),
)

# Concrete private RFC 1918 / CGNAT host IP literals (excluding CIDR ranges like /16
# and excluding unit-test SSRF fixtures under tests/).
PRIVATE_HOST_IP_RE = re.compile(
    r"(?<![0-9.])("
    r"192\.168\.\d{1,3}\.\d{1,3}"
    r"|10\.\d{1,3}\.\d{1,3}\.\d{1,3}"
    r"|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}"
    r"|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}"
    r")(?![0-9./])"
)

NON_CORE_EXTENSION_HOSTS = (
    "bilibili.com",
    "mp.weixin.qq.com",
    "xiaohongshu.com",
    "douyin.com",
)

FORBIDDEN_PYPROJECT_DEPS = ("pywebview", "pyobjc")


def load_patterns_files(paths: list[Path]) -> list[tuple[str, re.Pattern[str]]]:
    loaded: list[tuple[str, re.Pattern[str]]] = []
    for raw_path in paths:
        path = raw_path.expanduser().resolve()
        if not path.is_file():
            raise SystemExit(f"Patterns file not found: {path}")
        for idx, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if "\t" in line:
                rule_id, expr = line.split("\t", 1)
                rule_id = rule_id.strip() or f"custom_{path.stem}_{idx}"
                expr = expr.strip()
            else:
                rule_id = f"custom_{path.stem}_{idx}"
                expr = line
            if expr:
                loaded.append((rule_id, re.compile(expr, re.IGNORECASE)))
    return loaded


def _iter_scannable_files(root: Path) -> list[Path]:
    self_path = Path(__file__).resolve()
    files: list[Path] = []
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if any(part in SKIP_DIRS for part in rel.parts):
            continue
        if not path.is_file() or path.is_symlink():
            continue
        if path.resolve() == self_path:
            continue
        if path.name in SKIP_FILES or path.suffix.lower() in BINARY_SUFFIXES:
            continue
        files.append(path)
    return files


def run_checks(
    root: Path,
    extra_patterns: list[tuple[str, re.Pattern[str]]] | None = None,
) -> list[dict[str, object]]:
    violations: list[dict[str, object]] = []
    active_patterns = [*GENERIC_PATTERNS, *(extra_patterns or ())]

    for rel_name in REQUIRED_GOVERNANCE_FILES:
        target = root / rel_name
        if not target.is_file() or target.stat().st_size == 0:
            violations.append(
                {
                    "rule": "missing_governance_file",
                    "file": rel_name,
                    "line": 0,
                    "detail": f"Required file missing or empty: {rel_name}",
                }
            )

    pyproject = root / "pyproject.toml"
    if pyproject.is_file():
        pyproject_text = pyproject.read_text(encoding="utf-8").lower()
        for dep in FORBIDDEN_PYPROJECT_DEPS:
            if re.search(rf'["\']{re.escape(dep)}\b', pyproject_text):
                violations.append(
                    {
                        "rule": "forbidden_dependency",
                        "file": "pyproject.toml",
                        "line": 0,
                        "detail": f"Legacy GUI dependency present in pyproject.toml: {dep}",
                    }
                )

    manifest = root / "browser-extension" / "manifest.json"
    if manifest.is_file():
        manifest_text = manifest.read_text(encoding="utf-8")
        for host in NON_CORE_EXTENSION_HOSTS:
            if host in manifest_text:
                violations.append(
                    {
                        "rule": "non_core_extension_host",
                        "file": "browser-extension/manifest.json",
                        "line": 0,
                        "detail": f"Non-core platform host found in manifest.json: {host}",
                    }
                )

    for file_path in _iter_scannable_files(root):
        try:
            raw = file_path.read_bytes()
        except OSError:
            continue
        if b"\x00" in raw[:8192]:
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue
        rel_path = file_path.relative_to(root)
        rel_str = rel_path.as_posix()
        in_tests = bool(rel_path.parts and rel_path.parts[0] == "tests")
        for lineno, line in enumerate(text.splitlines(), 1):
            for rule_id, pattern in active_patterns:
                if pattern.search(line):
                    violations.append(
                        {
                            "rule": rule_id,
                            "file": rel_str,
                            "line": lineno,
                            "detail": f"Matched forbidden pattern ({rule_id})",
                        }
                    )
            if not in_tests and PRIVATE_HOST_IP_RE.search(line):
                violations.append(
                    {
                        "rule": "private_lan_ip",
                        "file": rel_str,
                        "line": lineno,
                        "detail": "Concrete private LAN/CGNAT IP literal found outside tests/",
                    }
                )

    return violations


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument(
        "--patterns-file",
        type=Path,
        action="append",
        default=[],
        help="Optional local denylist file (one regex or 'rule_id<TAB>regex' per line; repeatable)",
    )
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(argv)
    root = args.root.expanduser().resolve()
    extra_patterns = load_patterns_files(args.patterns_file)
    violations = run_checks(root, extra_patterns=extra_patterns)
    if args.as_json:
        print(
            json.dumps(
                {"ok": not violations, "violations": violations, "count": len(violations)},
                ensure_ascii=False,
                indent=2,
            )
        )
    elif violations:
        print(f"OSS hygiene check FAILED with {len(violations)} violation(s):", file=sys.stderr)
        for item in violations:
            loc = f"{item['file']}:{item['line']}" if item["line"] else str(item["file"])
            print(f"  - [{item['rule']}] {loc}: {item['detail']}", file=sys.stderr)
    else:
        print(
            f"OSS hygiene check PASSED (0 violations; "
            f"{len(REQUIRED_GOVERNANCE_FILES)} governance files verified)."
        )
    return 1 if violations else 0


if __name__ == "__main__":
    raise SystemExit(main())
