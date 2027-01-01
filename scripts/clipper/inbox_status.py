"""Read only the bookmark totals shown by the local inbox. No browser or app launch."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from siftark.desktop.browser import _CLIPS
from siftark.service.browser_clips import BOOKMARK_TAG, CLIP_TAG
from siftark.service.config import default_config


def totals(catalog: Path) -> dict:
    uri = catalog.absolute().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        return dict(
            db.execute(
                _CLIPS
                + """SELECT count(*) AS bookmarks,
                       count(*) FILTER(WHERE waiting) AS waiting,
                       count(*) FILTER(WHERE EXISTS(
                           SELECT 1 FROM documents d WHERE d.capture_id=clips.cid
                           AND d.origin='source' AND length(trim(d.text))>0
                       )) AS with_source_text,
                       max(received) AS latest_local_change
                    FROM clips WHERE bookmarked""",
                {"x": BOOKMARK_TAG, "browser": CLIP_TAG},
            ).fetchone()
        )


if __name__ == "__main__":
    try:
        print(json.dumps(totals(default_config().catalog_path)))
    except sqlite3.Error as error:
        raise SystemExit(
            f"无法只读查询 Siftark 资料库，未启动浏览器或初始化资料库。{error}"
        ) from error
