"""A window-scoped read-only shortlist, invalidated by SQLite catalog commits."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from siftark.catalog.db import _CatalogConnection
from siftark.contracts.enums import NON_SOURCE_ORIGINS
from siftark.service.backup import WriteCoordinator

_EXCLUDED = json.dumps(sorted(NON_SOURCE_ORIGINS))
# Aggregate each version before ranking. Avoid a scan of documents per resource.
# The anchor is the first non-heading block in the chosen extraction, not the
# first block across all revisions. Fetch only its preview, never all article text.
_PICKS = """
WITH blocks AS (
    SELECT d.capture_id, sum(length(d.text)) AS chars,
           min(printf('%016d',coalesce(d.ord,0))||d.doc_id)
             FILTER (WHERE d.kind IS NOT 'heading') AS first_block
    FROM documents d
    LEFT JOIN derived_sets x ON x.derivation_id=d.derivation_id AND x.capture_id=d.capture_id
    WHERE (d.derivation_id IS NULL OR (x.kind='extraction' AND x.is_current=1))
      AND coalesce(d.origin,'') NOT IN (SELECT value FROM json_each(:excluded))
      AND trim(d.text,char(9,10,13,32,12288))<>''
    GROUP BY d.capture_id
), versions AS (
    SELECT c.resource_id, c.capture_id, c.captured_at, b.chars,
           substr(b.first_block,17) AS anchor,
           row_number() OVER (PARTITION BY c.resource_id
                              ORDER BY c.captured_at DESC,c.capture_id DESC) AS version
    FROM captures c JOIN blocks b USING(capture_id)
    WHERE b.first_block IS NOT NULL AND c.coverage_mode IS NOT 'image_content'
)
SELECT r.resource_id AS rid, v.capture_id AS cid, v.chars, v.anchor,
       r.native_id, r.platform, coalesce(s.title_override,r.title) AS title,
       coalesce(s.read_status,'unread')='read' AS finished, coalesce(s.pinned,0) AS pinned,
       r.created_at, substr(d.text,1,220) AS preview
FROM versions v JOIN resources r USING(resource_id)
JOIN documents d ON d.doc_id=v.anchor
LEFT JOIN resource_user_state s USING(resource_id)
WHERE v.version=1 AND s.removed_at IS NULL AND r.content_type NOT IN ('site','file','image')
  AND r.save_intent IS NOT 'site_entry' AND r.save_intent IS NOT 'file_register'
ORDER BY pinned DESC, r.created_at DESC, r.resource_id
"""


_SIGNATURE_SQL = """
SELECT
  (SELECT COUNT(*) FROM resources),
  (SELECT COALESCE(MAX(rowid), 0) FROM resources),
  (SELECT COALESCE(MAX(created_at), '') FROM resources),
  (SELECT COALESCE(SUM(
      COALESCE(LENGTH(title), -1) + LENGTH(content_type) + COALESCE(LENGTH(save_intent), 0)
  ), 0) FROM resources),
  (SELECT COALESCE(MAX(title), '') FROM resources),
  (SELECT COUNT(*) FROM captures),
  (SELECT COALESCE(MAX(rowid), 0) FROM captures),
  (SELECT COALESCE(MAX(captured_at), '') FROM captures),
  (SELECT COALESCE(MAX(capture_id), '') FROM captures),
  (SELECT COALESCE(SUM(CASE WHEN coverage_mode IS NOT 'image_content' THEN 1 ELSE 0 END), 0)
   FROM captures),
  (SELECT COUNT(*) FROM documents),
  (SELECT COALESCE(MAX(rowid), 0) FROM documents),
  (SELECT COUNT(*) FROM derived_sets),
  (SELECT COALESCE(MAX(rowid), 0) FROM derived_sets),
  (SELECT COALESCE(SUM(is_current), 0) FROM derived_sets),
  (SELECT COUNT(*) FROM resource_user_state),
  (SELECT COALESCE(MAX(updated_at), '') FROM resource_user_state),
  (SELECT COALESCE(SUM(pinned), 0) FROM resource_user_state),
  (SELECT COALESCE(SUM(CASE WHEN read_status = 'read' THEN 1 ELSE 0 END), 0)
   FROM resource_user_state),
  (SELECT COALESCE(SUM(CASE WHEN removed_at IS NOT NULL THEN 1 ELSE 0 END), 0)
   FROM resource_user_state),
  (SELECT COALESCE(MAX(title_override), '') FROM resource_user_state),
  (SELECT COALESCE(SUM(COALESCE(LENGTH(title_override), -1)), 0) FROM resource_user_state),
  (SELECT COUNT(*) FROM topic_members),
  (SELECT COALESCE(MAX(rowid), 0) FROM topic_members),
  (SELECT COALESCE(MAX(added_at), '') FROM topic_members),
  (SELECT COUNT(*) FROM user_notes),
  (SELECT COALESCE(MAX(rowid), 0) FROM user_notes),
  (SELECT COALESCE(MAX(created_at), '') FROM user_notes),
  (SELECT COALESCE(MAX(updated_at), '') FROM user_notes)
"""


class ReadingIndex:
    """One connection for version comparisons. No transaction is held between requests."""

    def __init__(self, path: Path, coordinator: WriteCoordinator):
        self.path = path
        self.coordinator = coordinator
        self._lock = threading.Lock()
        self._db: _CatalogConnection | None = None
        self._file: tuple[int, int] | None = None
        self._version: int | None = None
        self._sig: tuple[object, ...] | None = None
        self._pool: list[sqlite3.Row] = []

    def close(self) -> None:
        with self._lock:
            if self._db is not None:
                self._db.close()
                self._db = None
            self._pool = []
            self._version = None
            self._sig = None

    @contextmanager
    def snapshot(self) -> Iterator[tuple[sqlite3.Connection, list[sqlite3.Row]]]:
        # data_version is comparable only on this same connection. All writes,
        # including those from our own Workspace, happen on other connections.
        with self.coordinator.session_guard(), self._lock:
            stat = self.path.stat()
            identity = (stat.st_dev, stat.st_ino)
            if self._db is None or self._file != identity:
                if self._db is not None:
                    self._db.close()
                db = sqlite3.connect(
                    self.path.resolve().as_uri() + "?mode=ro",
                    uri=True,
                    check_same_thread=False,
                    timeout=30.0,
                    factory=_CatalogConnection,
                )
                db._siftark_persistent_ro = True
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA temp_store=MEMORY")
                db.execute("PRAGMA cache_size=-16384")
                db.execute("PRAGMA mmap_size=134217728")
                self._db = db
                self._version = None
                self._sig = None
                self._file = identity
            with self._db as db:
                db.execute("BEGIN")
                version = db.execute("PRAGMA data_version").fetchone()[0]
                if self._version != version:
                    sig = tuple(db.execute(_SIGNATURE_SQL).fetchone())
                    if sig != self._sig:
                        self._pool = db.execute(_PICKS, {"excluded": _EXCLUDED}).fetchall()
                        self._sig = sig
                    self._version = version
                yield db, self._pool
