"""Local reading queue and notebook. Read the existing catalog, never generate a new summary."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from collections import OrderedDict
from datetime import date
from typing import Annotated, Literal

from pydantic import Field

from siftark.application.brief import excerpt
from siftark.application.workspace import Workspace
from siftark.contracts.enums import NON_SOURCE_ORIGINS
from siftark.desktop.views import PageNumber, reading_language, source_label
from siftark.i18n import current_locale, tr
from siftark.service import topics

_EN_MONTHS = (
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)
_EN_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _format_today_date(day: date) -> str:
    if current_locale() == "en-US":
        return f"{_EN_WEEKDAYS[day.weekday()]}, {_EN_MONTHS[day.month - 1]} {day.day}"
    return f"{day.month} 月 {day.day} 日   周{'一二三四五六日'[day.weekday()]}"

_EXCLUDED = json.dumps(sorted(NON_SOURCE_ORIGINS))
# A reading position belongs to the exact version the reader chose. A fresh
# capture of the same URL must not move this shortcut to a newer passage.
_CONTINUE = """
SELECT r.resource_id AS rid, c.capture_id AS cid, d.doc_id AS anchor, d.ord,
       coalesce(s.title_override,r.title) AS title, r.native_id, r.platform,
       substr(d.text,1,180) AS preview, p.updated_at
FROM capture_progress p
JOIN captures c USING(capture_id) JOIN resources r USING(resource_id)
LEFT JOIN resource_user_state s USING(resource_id)
JOIN documents d ON d.capture_id=c.capture_id AND d.doc_id=CASE WHEN json_valid(p.position)
    THEN json_extract(p.position,'$.doc_id') END
WHERE p.track='article' AND s.removed_at IS NULL AND s.read_status IS NOT 'read'
  AND c.coverage_mode IS NOT 'image_content'
  AND coalesce(d.origin,'') NOT IN (SELECT value FROM json_each(:excluded))
ORDER BY p.updated_at DESC, c.capture_id DESC LIMIT 1
"""


def _card(row: sqlite3.Row) -> dict:
    host = source_label(row["native_id"] or "", row["platform"])
    return {
        "target": {"id": row["rid"], "capture": row["cid"], "doc": row["anchor"]},
        "title": row["title"] or host,
        "host": host,
        "excerpt": excerpt(" ".join(row["preview"].split()), 126),
    }


_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_READING_MINUTES_LOCK = threading.Lock()
_READING_MINUTES_CACHE: OrderedDict[tuple[str, int], int] = OrderedDict()
_MAX_READING_MINUTES_CACHE = 512


def _estimate_reading_minutes(cjk_chars: int, other_chars: int) -> int:
    # CJK reads around ~400 chars/min; Latin/code-heavy text averages ~1,100 chars/min.
    raw = (cjk_chars / 400.0) + (other_chars / 1100.0)
    return max(1, int(raw + 0.999))


def _batch_reading_minutes(db: sqlite3.Connection, rows: list[sqlite3.Row]) -> dict[str, int]:
    result: dict[str, int] = {}
    pending: dict[tuple[str, int], list[str]] = {}
    for row in rows:
        rid = row["rid"]
        cid = row["cid"]
        total_chars = int(row["chars"] or 0)
        if not cid or total_chars <= 0:
            result[rid] = max(1, (total_chars + 399) // 400)
            continue
        key = (cid, total_chars)
        with _READING_MINUTES_LOCK:
            cached = _READING_MINUTES_CACHE.get(key)
            if cached is not None:
                _READING_MINUTES_CACHE.move_to_end(key)
                result[rid] = cached
                continue
        pending.setdefault(key, []).append(rid)
    if not pending:
        return result
    uncached_cids = list(dict.fromkeys(cid for cid, _chars in pending))
    sample_texts: dict[str, list[str]] = {}
    for sample_row in db.execute(
        """WITH target_cids AS (
               SELECT value AS cid FROM json_each(?)
           ), ranked AS (
               SELECT d.capture_id, d.text,
                      ROW_NUMBER() OVER (PARTITION BY d.capture_id ORDER BY d.ord) AS rn
               FROM documents d
               LEFT JOIN derived_sets x
                 ON x.derivation_id=d.derivation_id AND x.capture_id=d.capture_id
               WHERE d.capture_id IN (SELECT cid FROM target_cids)
                 AND (d.derivation_id IS NULL OR (x.kind='extraction' AND x.is_current=1))
                 AND coalesce(d.origin,'') NOT IN (SELECT value FROM json_each(?))
           )
           SELECT capture_id, text FROM ranked WHERE rn <= 12 ORDER BY capture_id, rn""",
        (json.dumps(uncached_cids), _EXCLUDED),
    ):
        text = sample_row["text"]
        if text:
            sample_texts.setdefault(sample_row["capture_id"], []).append(text)
    new_entries: dict[tuple[str, int], int] = {}
    for (cid, total_chars), rids in pending.items():
        sample_text = "\n".join(sample_texts.get(cid, ()))
        if not sample_text:
            minutes = max(1, (total_chars + 399) // 400)
        else:
            cjk_ratio = len(_CJK_RE.findall(sample_text)) / max(1, len(sample_text))
            cjk_chars = round(total_chars * cjk_ratio)
            minutes = _estimate_reading_minutes(cjk_chars, total_chars - cjk_chars)
        new_entries[(cid, total_chars)] = minutes
        for rid in rids:
            result[rid] = minutes
    with _READING_MINUTES_LOCK:
        for key, minutes in new_entries.items():
            _READING_MINUTES_CACHE[key] = minutes
            _READING_MINUTES_CACHE.move_to_end(key)
        while len(_READING_MINUTES_CACHE) > _MAX_READING_MINUTES_CACHE:
            _READING_MINUTES_CACHE.popitem(last=False)
    return result


def today(
    workspace: Workspace,
    minutes: Literal[0, 5, 15] = 0,
    offset: Annotated[int, Field(ge=0, le=1_000_000)] = 0,
) -> dict:
    """A local shortlist. A short session is a per-article budget, not total reading time."""
    day = date.today()
    with workspace.reading_index.snapshot() as (db, pool):
        saved = db.execute(_CONTINUE, {"excluded": _EXCLUDED}).fetchone()
        notes = _notebook(db, "", "linked", 1, 1)
        resume = None
        if saved:
            resume = {**_card(saved), "position": (saved["ord"] or 0) + 1}
        options = [row for row in pool if not saved or row["rid"] != saved["rid"]]
        est_minutes = _batch_reading_minutes(db, options)
        eligible = [row for row in options if not minutes or est_minutes[row["rid"]] <= minutes]
        # When the library only has long articles, offer a passage separately.
        # Never present a long article as fitting the selected time budget.
        passage_only = bool(minutes and not eligible and options and not saved)
        candidates = options if passage_only else eligible
        # Rotate per day, keeping unread and pinned material ahead of old items.
        # Small collections can always be revisited, without relabeling them as unread.
        if candidates:
            pivot = day.toordinal() % len(candidates)
            candidates = candidates[pivot:] + candidates[:pivot]
            candidates.sort(key=lambda x: (x["finished"], -x["pinned"]))
            pivot = offset % len(candidates)
            candidates = candidates[pivot:] + candidates[:pivot]
        picks = [
            {
                **_card(row),
                "minutes": est_minutes[row["rid"]],
                "read": bool(row["finished"]),
                "pinned": bool(row["pinned"]),
            }
            for row in candidates[: 1 if passage_only else 4]
        ]
        return {
            "date": _format_today_date(day),
            "resume": resume,
            "passage": {**picks[0], "passage": True} if passage_only else None,
            "picks": [] if passage_only else picks,
            "eligible": len(eligible),
            "readable": len(pool),
            "recall": next(iter(notes["items"]), None),
            "review_count": notes["total"],
        }


# An excerpt is a normal, exportable user note whose text exactly matches the
# paragraph it is anchored to. Existing manual notes with the same text qualify.
# Never infer a source from a title, personal note or Agent suggestion.
# Review each physical passage once. If the reader opens a different note on the
# same passage, show that note but keep the first note's order in the review set.
_NOTEBOOK = """
WITH notes AS (
  SELECT n.note_id AS id, n.resource_id AS rid, c.capture_id AS cid, d.doc_id AS anchor,
         n.body, d.ord, d.text AS original, substr(n.created_at,1,10) AS created,
         c.captured_at AS captured,
         coalesce(s.title_override,r.title) AS title, r.native_id, r.platform,
         coalesce(n.body=trim(d.text,char(9,10,11,12,13,32,12288)),0) AS exact,
         n.created_at
  FROM user_notes n JOIN resources r USING(resource_id)
  LEFT JOIN resource_user_state s USING(resource_id)
  LEFT JOIN captures c ON c.capture_id=n.capture_id AND c.resource_id=r.resource_id
  LEFT JOIN documents d ON d.doc_id=n.doc_id AND d.capture_id=c.capture_id
    AND coalesce(d.origin,'') NOT IN (SELECT value FROM json_each(:excluded))
    AND c.coverage_mode IS NOT 'image_content'
  WHERE n.kind='note' AND n.status='active' AND n.author='user' AND s.removed_at IS NULL
)
, candidates AS (
  SELECT *, row_number() OVER (
       PARTITION BY CASE WHEN :kind='linked' THEN anchor ELSE id END
       ORDER BY (id IS :chosen) DESC, created_at, id
  ) AS preferred,
  first_value(id) OVER (
       PARTITION BY CASE WHEN :kind='linked' THEN anchor ELSE id END
       ORDER BY created_at, id
  ) AS sort_id,
  min(created_at) OVER (
       PARTITION BY CASE WHEN :kind='linked' THEN anchor ELSE id END
  ) AS sort_time
  FROM notes
  WHERE (:kind='all' OR (:kind='extract' AND exact=1) OR (:kind='comment' AND exact=0)
         OR (:kind='linked' AND anchor IS NOT NULL))
    AND (:text='' OR instr(lower(title),lower(:text)) OR instr(lower(body),lower(:text))
         OR instr(lower(original),lower(:text)))
)
, queue AS (
SELECT id,rid,cid,anchor,ord,created,captured,title,native_id,platform,exact,
       substr(body,1,8000) AS body, substr(original,1,8000) AS original,
       length(body)>8000 OR coalesce(length(original)>8000,0) AS clipped, count(*) OVER() AS total,
       lead(id) OVER (ORDER BY sort_time DESC,sort_id DESC) AS next_id,
       row_number() OVER (ORDER BY sort_time DESC,sort_id DESC) AS sequence
FROM candidates WHERE preferred=1
)
SELECT * FROM queue WHERE :chosen IS NULL OR id=:chosen
ORDER BY sequence LIMIT :limit OFFSET :offset
"""


def _notebook(
    db: sqlite3.Connection, text: str, kind: str, page: int, limit: int, chosen: str | None = None
) -> dict:
    rows = db.execute(
        _NOTEBOOK,
        {
            "excluded": _EXCLUDED,
            "kind": kind,
            "text": text.strip(),
            "limit": limit,
            "offset": (page - 1) * limit,
            "chosen": chosen,
        },
    ).fetchall()
    if not rows and page > 1:
        return _notebook(db, text, kind, 1, limit)
    total = rows[0]["total"] if rows else 0
    items = []
    for row in rows:
        source = source_label(row["native_id"] or "", row["platform"])
        items.append(
            {
                "id": row["id"],
                "target": {"id": row["rid"], "capture": row["cid"], "doc": row["anchor"]},
                "host": source,
                "title": row["title"] or source,
                "date": row["created"],
                "captured": row["captured"] or "",
                "position": row["ord"] + 1 if row["ord"] is not None else None,
                "body": "" if row["exact"] else row["body"],
                "quote": row["original"],
                "clipped": bool(row["clipped"]),
                "next_id": row["next_id"],
                "sequence": row["sequence"],
            }
        )
    return {"items": items, "total": total, "pages": max(1, -(-total // limit)), "page": page}


def notebook(
    workspace: Workspace,
    text: Annotated[str, Field(max_length=1000)] = "",
    kind: Literal["all", "extract", "comment", "linked"] = "all",
    page: PageNumber = 1,
) -> dict:
    with workspace.service.search_connection() as db:
        return _notebook(db, text, kind, page, 24)


def review(workspace: Workspace, note: str) -> dict:
    """Resolve again after navigation. Never advance to another note if this one disappeared."""
    with workspace.service.search_connection() as db:
        db.execute("BEGIN")
        result = _notebook(db, "", "linked", 1, 1, note)
        if not result["items"]:
            raise LookupError(note)
        card = result["items"][0]
        target = card["target"]
        # Reuse the reader's full source/version check. Never enqueue a translation
        # or use a user annotation as a hint.
        block = {"id": target["doc"], "text": card["quote"], "kind": "paragraph"}
        reading_language(
            db, workspace.service.cfg.library_root, target["id"], target["capture"], [block]
        )
        hint = block.get("translated")
        if hint and hint.strip() == card["quote"].strip():
            hint = None
        if hint and len(hint) > 600:
            hint = hint[:600] + "…"
        return {"card": card, "total": result["total"], "hint": hint}


def compare_passages(workspace: Workspace, left: str, right: str) -> dict:
    """Read two explicitly chosen notebook entries in a single catalog snapshot."""
    with workspace.service.search_connection() as db:
        db.execute("BEGIN")
        pair = {}
        for side, note in (("left", left), ("right", right)):
            result = _notebook(db, "", "linked", 1, 1, note)
            if not result["items"]:
                raise LookupError(note)
            pair[side] = result["items"][0]
    if pair["left"]["target"] == pair["right"]["target"]:
        raise ValueError("select two different passages")
    return pair


def collect_passage(workspace: Workspace, rid: str, capture: str, doc: str) -> dict:
    """Save the exact original under the normal annotation contract, even in bilingual view."""
    with workspace.service.catalog_connection() as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            """SELECT d.text FROM documents d JOIN captures c USING(capture_id)
               LEFT JOIN resource_user_state s USING(resource_id)
               WHERE d.doc_id=? AND c.capture_id=? AND c.resource_id=? AND s.removed_at IS NULL
                 AND c.coverage_mode IS NOT 'image_content'
                 AND coalesce(d.origin,'') NOT IN (SELECT value FROM json_each(?))""",
            (doc, capture, rid, _EXCLUDED),
        ).fetchone()
        if not row or not row["text"].strip():
            raise LookupError(doc)
        text = row["text"].strip()
        if len(text) > 8000:
            return {
                "message": tr(
                    "这段原文超过 8,000 字。可以改用批注，保留段落位置。",
                    "This passage exceeds 8,000 characters. "
                    "Add a note instead to keep the paragraph anchor.",
                )
            }
        note, created = _record(db, rid, capture, doc, text)
        return {
            "id": note,
            "message": (
                tr("原文已存入摘录本", "Passage saved to notebook")
                if created
                else tr("此段已在摘录本中", "Passage is already in notebook")
            ),
        }


def _record(db: sqlite3.Connection, rid: str, cid: str, doc: str, text: str) -> tuple[str, bool]:
    found = db.execute(
        """SELECT note_id FROM user_notes WHERE doc_id=? AND capture_id=? AND resource_id=?
           AND body=? AND kind='note' AND author='user' AND status='active' LIMIT 1""",
        (doc, cid, rid, text),
    ).fetchone()
    if found:
        return found[0], False
    return topics.annotate(db, resource_id=rid, capture_id=cid, doc_id=doc, body=text), True


def save_reflection(workspace: Workspace, note: str, text: Annotated[str, Field(max_length=8000)]):
    """Explicitly save one answer as a local annotation on the reviewed original."""
    text = text.strip()
    if not text:
        raise ValueError("empty reflection")
    with workspace.service.catalog_connection() as db, db:
        db.execute("BEGIN IMMEDIATE")
        result = _notebook(db, "", "linked", 1, 1, note)
        if not result["items"]:
            raise LookupError(note)
        target = result["items"][0]["target"]
        saved, created = _record(db, target["id"], target["capture"], target["doc"], text)
        return {
            "id": saved,
            "message": (
                tr("已存为原段批注", "Saved as a note on the original passage")
                if created
                else tr("这段内容已在摘录本中", "This reflection is already in notebook")
            ),
        }
