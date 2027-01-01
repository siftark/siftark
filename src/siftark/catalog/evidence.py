"""Source projections for queries using aliases r (resource) and c (capture).

Older manual imports used the capture note as their fallback title. The catalog
does not record which fallback was used, so only treat a matching note on a
manually imported resource as private. This also covers older, inactive notes.
Keep the display name and every original row intact. The subquery is uncorrelated
with the outer query so a long article does not cause a scan per block.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

SOURCE_TITLE_SQL = """CASE WHEN r.resource_id IN (
    SELECT n.resource_id FROM user_notes n
    JOIN resources original ON original.resource_id=n.resource_id
    WHERE n.kind='note'
      AND trim(original.title, char(9,10,11,12,13,32,12288))=n.body
      AND EXISTS (SELECT 1 FROM captures imported
                  WHERE imported.resource_id=n.resource_id
                    AND (imported.adapter_revision='manual' OR imported.adapter='local_import'))
) THEN NULL ELSE r.title END"""

# A locally imported still image has two generated layout blocks. Neither is
# a transcript or OCR. Embedded images within real articles remain untouched.
TEXT_CAPTURE_SQL = " AND c.coverage_mode IS NOT 'image_content'"

_MAX_SPLIT_WALK_DOCS = 16
_MAX_SPLIT_SCAN_DOCS = 256
_MAX_SPLIT_CONTEXT_CHARS = 65_536
_LEGACY_HARD_CUT_MIN_LEN = 3800


def _row_get(row: Any, key: str, default: Any = None) -> Any:
    if isinstance(row, Mapping):
        return row.get(key, default)
    try:
        return row[key]
    except (KeyError, IndexError):
        return default


def _parse_meta(meta_raw: Any) -> dict[str, Any]:
    if isinstance(meta_raw, dict):
        return meta_raw
    if isinstance(meta_raw, str) and "truncated_chars" in meta_raw:
        try:
            parsed = json.loads(meta_raw)
        except (TypeError, ValueError):
            return {}
        if isinstance(parsed, dict):
            return parsed
    return {}


def _split_overflow(meta: dict[str, Any]) -> int | None:
    tc = meta.get("truncated_chars")
    if isinstance(tc, int) and not isinstance(tc, bool) and tc > 0:
        return tc
    return None


def _same_split_neighbor(
    neighbor_meta: dict[str, Any],
    neighbor_kind: Any,
    cur_meta: dict[str, Any],
    cur_kind: Any,
    overflow: int,
    *,
    direction: int,
    neighbor_text: str | None = None,
    cur_text: str | None = None,
) -> bool:
    if _split_overflow(neighbor_meta) != overflow:
        return False
    if cur_kind is not None and neighbor_kind is not None and neighbor_kind != cur_kind:
        return False
    cur_sg = cur_meta.get("split_group")
    nbr_sg = neighbor_meta.get("split_group")
    if cur_sg is not None or nbr_sg is not None:
        if cur_sg != nbr_sg:
            return False
        cur_sp = cur_meta.get("split_part")
        nbr_sp = neighbor_meta.get("split_part")
        if isinstance(cur_sp, int) and isinstance(nbr_sp, int):
            return nbr_sp == cur_sp + direction
        return False
    cur_rg = cur_meta.get("row_group")
    nbr_rg = neighbor_meta.get("row_group")
    if cur_rg is not None or nbr_rg is not None:
        if cur_rg != nbr_rg:
            return False
        cur_rp = cur_meta.get("row_part")
        nbr_rp = neighbor_meta.get("row_part")
        if isinstance(cur_rp, int) and isinstance(nbr_rp, int):
            return nbr_rp == cur_rp + direction
        return False
    # Legacy split rows without split_group: a hard-cut non-final chunk always fills the budget.
    if (
        direction == -1
        and neighbor_text is not None
        and neighbor_text
        and not neighbor_text[-1].isspace()
        and len(neighbor_text) < _LEGACY_HARD_CUT_MIN_LEN
    ):
        return False
    return not (
        direction == 1
        and cur_text
        and not cur_text[-1].isspace()
        and len(cur_text) < _LEGACY_HARD_CUT_MIN_LEN
    )


def _last_ws_index(text: str) -> int:
    for idx in range(len(text) - 1, -1, -1):
        if text[idx].isspace():
            return idx
    return -1


def _first_scheme_pos(lower_text: str) -> int:
    p1 = lower_text.find("http://")
    p2 = lower_text.find("https://")
    if p1 >= 0 and p2 >= 0:
        return min(p1, p2)
    return p1 if p1 >= 0 else p2


def _inspect_scan_chunk(
    chunk: str,
    right_head: str,
    any_q_right: bool,
    found_scheme: bool,
    has_q_after_scheme: bool,
) -> tuple[bool, str, bool, bool, bool]:
    """Update unbroken-token URL state moving backward through ``chunk``.

    Always walks to the true start of the unbroken non-whitespace token (rather than
    stopping at an inner nested ``https://``) so outer query/fragment state like
    ``https://outer.example/?next=https://inner.example/...`` is never lost.

    Returns ``(reached_token_start, new_right_head, new_any_q_right, found_scheme,
    has_q_after_scheme)``.
    """
    ws = _last_ws_index(chunk)
    seg = chunk[ws + 1 :] if ws >= 0 else chunk
    seam = seg[-16:] + right_head
    pos_seg = _first_scheme_pos(seg.lower())
    pos_seam = _first_scheme_pos(seam.lower())
    if pos_seg >= 0:
        after_scheme = seg[pos_seg:]
        found_scheme = True
        has_q_after_scheme = any_q_right or ("?" in after_scheme) or ("#" in after_scheme)
    elif pos_seam >= 0:
        after_seam = seam[pos_seam:]
        found_scheme = True
        has_q_after_scheme = any_q_right or ("?" in after_seam) or ("#" in after_seam)
    new_any_q_right = any_q_right or ("?" in seg) or ("#" in seg)
    new_right_head = (seg + right_head)[:16]
    return ws >= 0, new_right_head, new_any_q_right, found_scheme, has_q_after_scheme


def _scan_truncated_split_prefix(
    prefix: str,
    *,
    partial_head: str = "",
    start_step: int,
    step_meta: dict[str, Any],
    cur_kind: Any,
    overflow: int,
    fetch_prev: Callable[[int], tuple[str, dict[str, Any], Any] | None],
) -> str:
    """Resolve URL origin beyond the 16-chunk/64KB buffer with O(1) memory, failing closed."""
    if not prefix or any(ch.isspace() for ch in prefix):
        return ""
    right_head = prefix[:16]
    any_q_right = ("?" in prefix) or ("#" in prefix)
    found_scheme = False
    has_q_after_scheme = False
    # Check whether prefix itself already starts with a scheme (e.g. inner nested URL
    # inside prefix while outer URL lives in partial_head or earlier chunks).
    prefix_pos = _first_scheme_pos(prefix.lower())
    if prefix_pos >= 0:
        found_scheme = True
        after_p = prefix[prefix_pos:]
        has_q_after_scheme = ("?" in after_p) or ("#" in after_p)

    def _result() -> str:
        if not found_scheme:
            return ""
        return (
            "https://undetermined.invalid/?"
            if has_q_after_scheme
            else "https://undetermined.invalid/"
        )

    if partial_head:
        reached_start, right_head, any_q_right, found_scheme, has_q_after_scheme = (
            _inspect_scan_chunk(
                partial_head, right_head, any_q_right, found_scheme, has_q_after_scheme
            )
        )
        if reached_start:
            return _result()
    meta_cursor = step_meta
    for step in range(start_step, _MAX_SPLIT_SCAN_DOCS + 1):
        fetched = fetch_prev(step)
        if fetched is None:
            return _result()
        nbr_text, nbr_meta, nbr_kind = fetched
        if not nbr_text or not _same_split_neighbor(
            nbr_meta,
            nbr_kind,
            meta_cursor,
            cur_kind,
            overflow,
            direction=-1,
            neighbor_text=nbr_text,
        ):
            return _result()
        reached_start, right_head, any_q_right, found_scheme, has_q_after_scheme = (
            _inspect_scan_chunk(nbr_text, right_head, any_q_right, found_scheme, has_q_after_scheme)
        )
        if reached_start:
            return _result()
        meta_cursor = nbr_meta
    # Still inside an unbroken non-whitespace token past the scan cap: fail closed.
    return "https://undetermined.invalid/?"


def _collect_split_prefix(
    cur_meta: dict[str, Any],
    cur_kind: Any,
    overflow: int,
    fetch_prev: Callable[[int], tuple[str, dict[str, Any], Any] | None],
) -> str:
    prefix_parts: list[str] = []
    prefix_len = 0
    step_meta = cur_meta
    exhausted_budget = False
    partial_head = ""
    last_step = 0
    for step in range(1, _MAX_SPLIT_WALK_DOCS + 1):
        if prefix_len >= _MAX_SPLIT_CONTEXT_CHARS:
            exhausted_budget = True
            break
        fetched = fetch_prev(step)
        if fetched is None:
            break
        nbr_text, nbr_meta, nbr_kind = fetched
        if not nbr_text or not _same_split_neighbor(
            nbr_meta,
            nbr_kind,
            step_meta,
            cur_kind,
            overflow,
            direction=-1,
            neighbor_text=nbr_text,
        ):
            break
        last_step = step
        nl = nbr_text.rfind("\n")
        if nl >= 0:
            chunk = nbr_text[nl + 1 :]
            if chunk:
                prefix_parts.append(chunk)
            break
        remaining = _MAX_SPLIT_CONTEXT_CHARS - prefix_len
        if len(nbr_text) > remaining:
            partial_head = nbr_text[:-remaining]
            prefix_parts.append(nbr_text[-remaining:])
            step_meta = nbr_meta
            exhausted_budget = True
            break
        prefix_parts.append(nbr_text)
        prefix_len += len(nbr_text)
        step_meta = nbr_meta
    else:
        exhausted_budget = True

    prefix_parts.reverse()
    prefix = "".join(prefix_parts)
    if exhausted_budget and prefix:
        synthetic = _scan_truncated_split_prefix(
            prefix,
            partial_head=partial_head,
            start_step=last_step + 1,
            step_meta=step_meta,
            cur_kind=cur_kind,
            overflow=overflow,
            fetch_prev=fetch_prev,
        )
        if synthetic:
            prefix = synthetic + prefix
    return prefix


def split_runs_for_blocks(blocks: list[dict[str, Any]]) -> list[list[int]]:
    """Group contiguous ``finalize_blocks`` split chunks (modern or legacy) into index runs."""
    runs: list[list[int]] = []
    cur_run: list[int] = []
    prev_meta: dict[str, Any] = {}
    prev_kind: Any = None
    prev_overflow: int | None = None
    prev_text = ""
    for index, block in enumerate(blocks):
        meta = _parse_meta(block.get("meta"))
        overflow = _split_overflow(meta)
        kind = block.get("kind")
        text = str(block.get("text") or "")
        if (
            cur_run
            and overflow is not None
            and prev_overflow == overflow
            and _same_split_neighbor(
                prev_meta,
                prev_kind,
                meta,
                kind,
                overflow,
                direction=-1,
                neighbor_text=prev_text,
                cur_text=text,
            )
        ):
            cur_run.append(index)
        else:
            if cur_run:
                runs.append(cur_run)
            cur_run = [index]
        prev_meta = meta
        prev_kind = kind
        prev_overflow = overflow
        prev_text = text
    if cur_run:
        runs.append(cur_run)
    return runs


def split_prefix_for_blocks(
    blocks: list[dict[str, Any]],
    index: int,
    *,
    cell_index: int | None = None,
) -> str:
    """Reconstruct preceding split-block context for in-memory ``reader_nav`` blocks or cells."""
    cur = blocks[index]
    cur_meta = _parse_meta(cur.get("meta"))
    overflow = _split_overflow(cur_meta)
    if overflow is None:
        return ""
    cur_kind = cur.get("kind")

    def _fetch(step: int) -> tuple[str, dict[str, Any], Any] | None:
        target = index - step
        if target < 0:
            return None
        blk = blocks[target]
        bmeta = _parse_meta(blk.get("meta"))
        if cell_index is not None:
            cells = bmeta.get("cells")
            if not isinstance(cells, list) or cell_index >= len(cells):
                return None
            return str(cells[cell_index]), bmeta, blk.get("kind")
        return str(blk.get("text") or ""), bmeta, blk.get("kind")

    return _collect_split_prefix(cur_meta, cur_kind, overflow, _fetch)


def _split_prefix_and_suffix(
    conn: sqlite3.Connection,
    row: Any,
    *,
    prev_row: Any = None,
    next_row: Any = None,
) -> tuple[str, str]:
    """Reconstruct adjacent line/token context only across true ``finalize_blocks`` splits."""
    cur_meta = _parse_meta(_row_get(row, "meta"))
    overflow = _split_overflow(cur_meta)
    ord_val = _row_get(row, "ord")
    capture_id = _row_get(row, "capture_id")
    if overflow is None or ord_val is None or not capture_id:
        return "", ""
    cur_ord = int(ord_val)
    cur_origin = _row_get(row, "origin")
    cur_deriv = _row_get(row, "derivation_id")
    cur_kind = _row_get(row, "kind")
    cur_text = str(_row_get(row, "text") or "")

    def _fetch(target_ord: int, hint: Any) -> tuple[str, dict[str, Any], Any] | None:
        if target_ord < 0:
            return None
        if (
            hint is not None
            and _row_get(hint, "capture_id") == capture_id
            and _row_get(hint, "ord") is not None
            and int(_row_get(hint, "ord")) == target_ord
            and _row_get(hint, "origin") == cur_origin
            and _row_get(hint, "derivation_id") == cur_deriv
        ):
            return (
                str(_row_get(hint, "text") or ""),
                _parse_meta(_row_get(hint, "meta")),
                _row_get(hint, "kind"),
            )
        found = conn.execute(
            "SELECT text, meta, kind FROM documents "
            "WHERE capture_id=? AND ord=? AND origin IS ? AND derivation_id IS ? LIMIT 1",
            (capture_id, target_ord, cur_origin, cur_deriv),
        ).fetchone()
        if found is None:
            return None
        return str(found["text"] or ""), _parse_meta(found["meta"]), found["kind"]

    prefix = _collect_split_prefix(
        cur_meta,
        cur_kind,
        overflow,
        lambda step: _fetch(cur_ord - step, prev_row if step == 1 else None),
    )

    suffix_parts: list[str] = []
    suffix_len = 0
    if cur_text and not cur_text.endswith("\n"):
        step_meta = cur_meta
        step_text = cur_text
        for step in range(1, _MAX_SPLIT_WALK_DOCS + 1):
            if suffix_len >= _MAX_SPLIT_CONTEXT_CHARS:
                break
            fetched = _fetch(cur_ord + step, next_row if step == 1 else None)
            if fetched is None:
                break
            nbr_text, nbr_meta, nbr_kind = fetched
            if not nbr_text or not _same_split_neighbor(
                nbr_meta,
                nbr_kind,
                step_meta,
                cur_kind,
                overflow,
                direction=1,
                neighbor_text=nbr_text,
                cur_text=step_text,
            ):
                break
            nl = nbr_text.find("\n")
            if nl >= 0:
                chunk = nbr_text[:nl]
                if chunk:
                    remaining = _MAX_SPLIT_CONTEXT_CHARS - suffix_len
                    suffix_parts.append(chunk[:remaining])
                break
            remaining = _MAX_SPLIT_CONTEXT_CHARS - suffix_len
            if len(nbr_text) > remaining:
                suffix_parts.append(nbr_text[:remaining])
                break
            suffix_parts.append(nbr_text)
            suffix_len += len(nbr_text)
            step_meta = nbr_meta
            step_text = nbr_text
    suffix = "".join(suffix_parts)
    return prefix, suffix


def safe_document_excerpt(
    conn: sqlite3.Connection,
    row: Any,
    begin: int,
    end: int,
    library_root: str | Path | None = None,
    *,
    prev_row: Any = None,
    next_row: Any = None,
) -> str:
    """Sanitize a document slice using cross-chunk URL/credential context for split blocks."""
    # Lazy import avoids package __init__ cycle: export.__init__ -> service -> catalog/search/qa.
    from siftark.export.public_text import safe_excerpt

    text = str(_row_get(row, "text") or "")
    lo = max(0, min(begin, len(text)))
    hi = max(lo, min(end, len(text)))
    prefix, suffix = _split_prefix_and_suffix(conn, row, prev_row=prev_row, next_row=next_row)
    if prefix or suffix:
        combined = prefix + text + suffix
        offset = len(prefix)
        return safe_excerpt(combined, offset + lo, offset + hi, library_root)
    return safe_excerpt(text, lo, hi, library_root)


def safe_document_text(
    conn: sqlite3.Connection,
    row: Any,
    library_root: str | Path | None = None,
    *,
    prev_row: Any = None,
    next_row: Any = None,
) -> str:
    """Sanitize an entire document block's text with cross-chunk split-URL context."""
    text = str(_row_get(row, "text") or "")
    return safe_document_excerpt(
        conn, row, 0, len(text), library_root, prev_row=prev_row, next_row=next_row
    )
