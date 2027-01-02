#!/usr/bin/env python3
"""Static Rust i18n guard for Siftark native desktop (`desktop-native/src/**/*.rs`).

Detects naked CJK string literals outside ``t(...)`` localization helpers and
``UiLocale::ZhCn`` match arms, as well as accidental CJK leakage inside English
arguments/arms.

Usage:
  python3 -B scripts/check_i18n.py               # full scan (all desktop-native/src)
  python3 -B scripts/check_i18n.py --engine-only # engine/core files only (excludes src/ui*)
  python3 -B scripts/check_i18n.py --json
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\u3001-\u303f\uff01-\uff5e]")

# Persisted DB / protocol invariants that must remain exact strings.
PERSISTED_INVARIANTS = frozenset(
    {
        "X 书签",
        "[来源",
        "来源",
        "引用帖 ",
        "作者回复",
    }
)

EXCLUDED_RELPATHS = frozenset(
    {
        "desktop-native/src/i18n.rs",
        "desktop-native/src/ui_test.rs",
        "desktop-native/src/ui/layout_audit.rs",
    }
)


@dataclass(frozen=True, slots=True)
class Token:
    kind: str  # "ident", "str", "punct", "other"
    text: str
    value: str  # decoded content for "str", else text
    line: int


def _decode_rust_string(raw: str) -> str:
    """Extract inner text of a Rust normal or raw string literal."""
    if raw.startswith(("br", "r")):
        prefix_end = raw.index('"')
        hashes = raw[raw.index("r") + 1 : prefix_end]
        return raw[prefix_end + 1 : len(raw) - 1 - len(hashes)]
    inner = raw[2:-1] if raw.startswith('b"') else raw[1:-1]
    return inner.replace(r"\"", '"').replace(r"\\", "\\")


def tokenize_rust(source: str) -> list[Token]:
    tokens: list[Token] = []
    n = len(source)
    i = 0
    line = 1

    while i < n:
        ch = source[i]

        # Whitespace
        if ch in " \t\r\n":
            if ch == "\n":
                line += 1
            i += 1
            continue

        # Line comment
        if ch == "/" and i + 1 < n and source[i + 1] == "/":
            end = source.find("\n", i + 2)
            if end == -1:
                break
            line += 1
            i = end + 1
            continue

        # Nested block comment
        if ch == "/" and i + 1 < n and source[i + 1] == "*":
            depth = 1
            i += 2
            while i < n and depth > 0:
                if source[i] == "\n":
                    line += 1
                    i += 1
                elif source[i] == "/" and i + 1 < n and source[i + 1] == "*":
                    depth += 1
                    i += 2
                elif source[i] == "*" and i + 1 < n and source[i + 1] == "/":
                    depth -= 1
                    i += 2
                else:
                    i += 1
            continue

        # Raw string literal: r"...", r#"..."#, br"...", br#"..."#
        if (ch == "r" and i + 1 < n and source[i + 1] in '"#') or (
            ch == "b" and i + 2 < n and source[i + 1] == "r" and source[i + 2] in '"#'
        ):
            start = i
            start_line = line
            j = i + (2 if ch == "b" else 1)
            hashes = 0
            while j < n and source[j] == "#":
                hashes += 1
                j += 1
            if j < n and source[j] == '"':
                j += 1
                closing = '"' + ("#" * hashes)
                end_idx = source.find(closing, j)
                if end_idx == -1:
                    end_idx = n
                else:
                    end_idx += len(closing)
                raw = source[start:end_idx]
                line += raw.count("\n")
                tokens.append(Token("str", raw, _decode_rust_string(raw), start_line))
                i = end_idx
                continue

        # Normal or byte string literal: "...", b"..."
        if ch == '"' or (ch == "b" and i + 1 < n and source[i + 1] == '"'):
            start = i
            start_line = line
            i += 2 if ch == "b" else 1
            while i < n:
                c = source[i]
                if c == "\\":
                    if i + 1 < n and source[i + 1] == "\n":
                        line += 1
                    i += 2
                    continue
                if c == "\n":
                    line += 1
                if c == '"':
                    i += 1
                    break
                i += 1
            raw = source[start:i]
            tokens.append(Token("str", raw, _decode_rust_string(raw), start_line))
            continue

        # Char literal vs lifetime: 'a', '\'', '\u{...}', b'a'
        if ch == "'" or (ch == "b" and i + 1 < n and source[i + 1] == "'"):
            start = i
            j = i + (2 if ch == "b" else 1)
            if j < n and source[j] == "\\":
                # Escaped char literal
                j += 2
                while j < n and source[j] not in "'\n":
                    j += 1
                if j < n and source[j] == "'":
                    tokens.append(Token("other", source[start : j + 1], "", line))
                    i = j + 1
                    continue
            elif j + 1 < n and source[j + 1] == "'":
                tokens.append(Token("other", source[start : j + 2], "", line))
                i = j + 2
                continue
            # Lifetime token (e.g. 'a, 'static, '_)
            tokens.append(Token("punct", "'", "'", line))
            i += 1
            continue

        # Identifier
        if ch.isalpha() or ch == "_":
            start = i
            i += 1
            while i < n and (source[i].isalnum() or source[i] == "_"):
                i += 1
            ident = source[start:i]
            tokens.append(Token("ident", ident, ident, line))
            continue

        # Two-char punctuation we care about: "::", "=>"
        if ch == ":" and i + 1 < n and source[i + 1] == ":":
            tokens.append(Token("punct", "::", "::", line))
            i += 2
            continue
        if ch == "=" and i + 1 < n and source[i + 1] == ">":
            tokens.append(Token("punct", "=>", "=>", line))
            i += 2
            continue

        tokens.append(Token("punct", ch, ch, line))
        i += 1

    return tokens


def _find_matching(tokens: list[Token], open_idx: int, open_ch: str, close_ch: str) -> int:
    depth = 0
    for idx in range(open_idx, len(tokens)):
        t = tokens[idx]
        if t.kind == "punct":
            if t.text == open_ch:
                depth += 1
            elif t.text == close_ch:
                depth -= 1
                if depth == 0:
                    return idx
    return len(tokens) - 1


def _compute_excluded_indices(tokens: list[Token]) -> set[int]:
    """Skip items annotated with #[cfg(test)], #[cfg(all(test, ...))], or ui-test."""
    excluded: set[int] = set()
    i = 0
    n = len(tokens)
    while i < n:
        if (
            tokens[i].kind == "punct"
            and tokens[i].text == "#"
            and i + 1 < n
            and tokens[i + 1].kind == "punct"
            and tokens[i + 1].text == "["
        ):
            attr_end = _find_matching(tokens, i + 1, "[", "]")
            attr_tokens = tokens[i + 2 : attr_end]
            is_cfg = bool(
                attr_tokens
                and attr_tokens[0].kind == "ident"
                and attr_tokens[0].text == "cfg"
            )
            attr_idents = {t.text for t in attr_tokens if t.kind == "ident"}
            attr_strs = {t.value for t in attr_tokens if t.kind == "str"}
            is_test_cfg = is_cfg and ("test" in attr_idents or "ui-test" in attr_strs)
            if is_test_cfg:
                # Advance past chained attributes #[...] on the same item.
                j = attr_end + 1
                while (
                    j + 1 < n
                    and tokens[j].kind == "punct"
                    and tokens[j].text == "#"
                    and tokens[j + 1].kind == "punct"
                    and tokens[j + 1].text == "["
                ):
                    j = _find_matching(tokens, j + 1, "[", "]") + 1
                # Skip the annotated item up to its matching `{ ... }` or `;`.
                item_end = j
                while item_end < n:
                    tk = tokens[item_end]
                    if tk.kind == "punct" and tk.text == "{":
                        item_end = _find_matching(tokens, item_end, "{", "}")
                        break
                    if tk.kind == "punct" and tk.text == ";":
                        break
                    item_end += 1
                excluded.update(range(i, min(item_end + 1, n)))
                i = item_end + 1
                continue
        i += 1
    return excluded


def _split_call_args(
    tokens: list[Token], open_paren: int, close_paren: int
) -> list[tuple[int, int]]:
    """Return list of (start_idx, end_idx_exclusive) token ranges for each top-level call arg."""
    args: list[tuple[int, int]] = []
    depth_p = depth_b = depth_sq = 0
    arg_start = open_paren + 1
    for idx in range(open_paren + 1, close_paren):
        t = tokens[idx]
        if t.kind == "punct":
            if t.text == "(":
                depth_p += 1
            elif t.text == ")":
                depth_p -= 1
            elif t.text == "{":
                depth_b += 1
            elif t.text == "}":
                depth_b -= 1
            elif t.text == "[":
                depth_sq += 1
            elif t.text == "]":
                depth_sq -= 1
            elif t.text == "," and depth_p == 0 and depth_b == 0 and depth_sq == 0:
                if idx > arg_start:
                    args.append((arg_start, idx))
                arg_start = idx + 1
    if close_paren > arg_start:
        args.append((arg_start, close_paren))
    return args


def _mark_locale_match_arms(tokens: list[Token]) -> tuple[set[int], set[int]]:
    """Return (zh_arm_indices, en_arm_indices) for `UiLocale::ZhCn => ...` / `EnUs => ...`."""
    zh_indices: set[int] = set()
    en_indices: set[int] = set()
    n = len(tokens)
    i = 0
    while i < n:
        if (
            tokens[i].kind == "ident"
            and tokens[i].text in ("UiLocale", "Self")
            and i + 3 < n
            and tokens[i + 1].kind == "punct"
            and tokens[i + 1].text == "::"
            and tokens[i + 2].kind == "ident"
            and tokens[i + 2].text in ("ZhCn", "EnUs")
        ):
            variant = tokens[i + 2].text
            # Scan forward to `=>` at depth 0 (allowing `|` or pattern guards).
            arrow = i + 3
            while arrow < n and not (
                tokens[arrow].kind == "punct" and tokens[arrow].text in ("=>", ";", "}", ",")
            ):
                arrow += 1
            if arrow < n and tokens[arrow].kind == "punct" and tokens[arrow].text == "=>":
                body_start = arrow + 1
                if (
                    body_start < n
                    and tokens[body_start].kind == "punct"
                    and tokens[body_start].text == "{"
                ):
                    body_end = _find_matching(tokens, body_start, "{", "}")
                else:
                    # Single expression arm up to `,` or `}` at depth 0.
                    dp = db = ds = 0
                    j = body_start
                    while j < n:
                        tk = tokens[j]
                        if tk.kind == "punct":
                            if tk.text == "(":
                                dp += 1
                            elif tk.text == ")":
                                dp -= 1
                            elif tk.text == "{":
                                db += 1
                            elif tk.text == "}":
                                if dp == 0 and db == 0 and ds == 0:
                                    break
                                db -= 1
                            elif tk.text == "[":
                                ds += 1
                            elif tk.text == "]":
                                ds -= 1
                            elif tk.text == "," and dp == 0 and db == 0 and ds == 0:
                                break
                        j += 1
                    body_end = max(body_start, j - 1)
                target = zh_indices if variant == "ZhCn" else en_indices
                target.update(range(body_start, min(body_end + 1, n)))
                i = body_end + 1
                continue
        i += 1
    return zh_indices, en_indices


def _mark_t_calls(tokens: list[Token]) -> tuple[set[int], set[int]]:
    """Return (allowed_zh_indices, en_arg_indices) for `.t(zh, en)` and `t(locale, zh, en)`."""
    allowed_zh: set[int] = set()
    en_arg_indices: set[int] = set()
    n = len(tokens)
    for i in range(n):
        if (
            tokens[i].kind == "ident"
            and tokens[i].text == "t"
            and i + 1 < n
            and tokens[i + 1].kind == "punct"
            and tokens[i + 1].text == "("
        ):
            is_method = i > 0 and tokens[i - 1].kind == "punct" and tokens[i - 1].text == "."
            is_path_fn = i > 0 and tokens[i - 1].kind == "punct" and tokens[i - 1].text == "::"
            is_bare_fn = not is_method and not is_path_fn and (
                i == 0
                or not (tokens[i - 1].kind == "ident" and tokens[i - 1].text == "fn")
            )
            close_paren = _find_matching(tokens, i + 1, "(", ")")
            args = _split_call_args(tokens, i + 1, close_paren)
            if is_method and len(args) == 2:
                zh_range, en_range = args[0], args[1]
                allowed_zh.update(range(zh_range[0], zh_range[1]))
                en_arg_indices.update(range(en_range[0], en_range[1]))
            elif (is_path_fn or is_bare_fn) and len(args) == 3:
                zh_range, en_range = args[1], args[2]
                allowed_zh.update(range(zh_range[0], zh_range[1]))
                en_arg_indices.update(range(en_range[0], en_range[1]))
    return allowed_zh, en_arg_indices


def scan_rust_file(path: Path, rel_str: str) -> list[dict[str, object]]:
    text = path.read_text(encoding="utf-8")
    tokens = tokenize_rust(text)
    excluded = _compute_excluded_indices(tokens)
    zh_arms, en_arms = _mark_locale_match_arms(tokens)
    allowed_t_zh, en_t_args = _mark_t_calls(tokens)

    violations: list[dict[str, object]] = []
    for idx, tk in enumerate(tokens):
        if idx in excluded or tk.kind != "str":
            continue
        val = tk.value
        if val in PERSISTED_INVARIANTS:
            continue
        if not CJK_RE.search(val):
            continue
        if idx in en_t_args:
            violations.append(
                {
                    "rule": "en_arg_cjk_leak",
                    "file": rel_str,
                    "line": tk.line,
                    "literal": val[:80],
                    "detail": "CJK character found inside English argument of t(...)",
                }
            )
            continue
        if idx in en_arms:
            violations.append(
                {
                    "rule": "en_arm_cjk_leak",
                    "file": rel_str,
                    "line": tk.line,
                    "literal": val[:80],
                    "detail": "CJK character found inside UiLocale::EnUs match arm",
                }
            )
            continue
        if idx in allowed_t_zh or idx in zh_arms:
            continue
        violations.append(
            {
                "rule": "naked_cjk_literal",
                "file": rel_str,
                "line": tk.line,
                "literal": val[:80],
                "detail": "Naked CJK string literal outside t(...) or UiLocale::ZhCn arm",
            }
        )
    return violations


def iter_target_files(root: Path, *, engine_only: bool) -> list[tuple[Path, str]]:
    src_root = root / "desktop-native" / "src"
    if not src_root.is_dir():
        return []
    targets: list[tuple[Path, str]] = []
    for path in sorted(src_root.rglob("*.rs")):
        rel = path.relative_to(root).as_posix()
        if rel in EXCLUDED_RELPATHS or rel.startswith("desktop-native/src/ui_test/"):
            continue
        if engine_only and (
            rel == "desktop-native/src/ui.rs" or rel.startswith("desktop-native/src/ui/")
        ):
            continue
        targets.append((path, rel))
    return targets


def run_check(root: Path, *, engine_only: bool) -> tuple[int, list[dict[str, object]]]:
    targets = iter_target_files(root, engine_only=engine_only)
    violations: list[dict[str, object]] = []
    for path, rel in targets:
        violations.extend(scan_rust_file(path, rel))
    return len(targets), violations


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument(
        "--engine-only",
        action="store_true",
        help="Check only desktop-native engine/core files (exclude src/ui.rs and src/ui/**)",
    )
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(argv)
    root = args.root.expanduser().resolve()
    file_count, violations = run_check(root, engine_only=args.engine_only)
    if args.as_json:
        print(
            json.dumps(
                {
                    "ok": not violations,
                    "files_scanned": file_count,
                    "engine_only": args.engine_only,
                    "count": len(violations),
                    "violations": violations,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    elif violations:
        mode = "engine-only" if args.engine_only else "full"
        print(
            f"Rust i18n check ({mode}) FAILED with {len(violations)} violation(s) "
            f"across {file_count} file(s):",
            file=sys.stderr,
        )
        for v in violations:
            print(f"  - [{v['rule']}] {v['file']}:{v['line']}: {v['literal']!r}", file=sys.stderr)
    else:
        mode = "engine-only" if args.engine_only else "full"
        print(f"Rust i18n check ({mode}) PASSED (0 violations across {file_count} file(s)).")
    return 1 if violations else 0


if __name__ == "__main__":
    raise SystemExit(main())
