"""阅读/播放进度服务（R02-T15，契约 §1.1 ``capture_progress`` 表）。

进度**绑定 capture**（PRIMARY KEY ``(capture_id, track)``，契约冻结口径）：
文章进度定位 ``{"doc_id","ord"}``，指向该 capture ``documents`` 的一行。
重抓产生新 capture 后旧行不跟过去——``get_progress`` 在新 capture 上查不到
就是没有进度（如实，不猜、不跨 capture 套用）。这与 T05 的「展示版本
绑定 selected_capture」一致：进度描述的是「你在读的那一版读到哪」。

- ``save_article_progress``：UPSERT（同 capture 同 track 覆盖最新位置）；
  写前校验 capture 存在（否则 :class:`UnknownCapture`）且 doc 属于该
  capture（进度锚点必须真实存在，拒绝写入悬空定位）。
- ``get_progress``：读出 position JSON + ``updated_at``；无行 → None。
  position 为调用方写入的 JSON 原样透传（article=``{"doc_id","ord"}``，
  media=``{"artifact_id","ms"}``，media 写入方在 T16）；行内 JSON 损坏
  时如实抛 :class:`json.JSONDecodeError`，不吞错包装成「无进度」。

事务边界与 notes.py 同约定：方法内只 execute 不 commit，由调用方
统一提交/回滚。SQL 全部字面语句 + 参数绑定（Mimosa 闸门）。
"""

from __future__ import annotations

import json
import sqlite3

from siftark.service.capture_select import UnknownCapture

__all__ = ["TRACKS", "get_progress", "save_article_progress"]

#: capture_progress.track 的合法取值（自由 TEXT 列，服务层把关）
TRACKS = ("article", "media")

_UPSERT_ARTICLE_SQL = """
INSERT INTO capture_progress (capture_id, track, position, updated_at)
VALUES (?, 'article', ?, strftime('%Y-%m-%dT%H:%M:%fZ','now'))
ON CONFLICT (capture_id, track) DO UPDATE SET
  position = excluded.position,
  updated_at = excluded.updated_at
"""

_SELECT_SQL = """
SELECT position, updated_at FROM capture_progress
WHERE capture_id = ? AND track = ?
"""

_CAPTURE_EXISTS_SQL = """
SELECT 1 FROM captures WHERE capture_id = ?
"""

_DOC_BELONGS_SQL = """
SELECT 1 FROM documents WHERE doc_id = ? AND capture_id = ?
"""


def save_article_progress(conn: sqlite3.Connection, capture_id: str, doc_id: str, ord: int) -> None:
    """保存文章阅读进度：定位 = 该 capture documents 的 (doc_id, ord)。

    ``ord`` 参数名沿用契约/任务卡口径（Python 内建 ``ord`` 仅在函数作用域
    内被遮蔽）。校验失败：capture 不存在或不属于任何行 →
    :class:`UnknownCapture`；doc 不在该 capture → :class:`ValueError`。
    """
    if not capture_id or not doc_id:
        raise ValueError("capture_id 与 doc_id 均不能为空")
    if conn.execute(_CAPTURE_EXISTS_SQL, (capture_id,)).fetchone() is None:
        raise UnknownCapture(f"capture {capture_id} 不存在，进度无处绑定")
    if conn.execute(_DOC_BELONGS_SQL, (doc_id, capture_id)).fetchone() is None:
        raise ValueError(f"doc {doc_id} 不属于 capture {capture_id}（进度锚点必须在该 capture 内）")
    position = json.dumps(
        {"doc_id": doc_id, "ord": int(ord)}, ensure_ascii=False, separators=(",", ":")
    )
    conn.execute(_UPSERT_ARTICLE_SQL, (capture_id, position))


def get_progress(conn: sqlite3.Connection, capture_id: str, track: str) -> dict[str, object] | None:
    """读该 capture 该 track 的进度。

    返回 ``{**position, "updated_at": …}``；无行 → None（重抓后的新
    capture 即此形态——不自动套用旧 capture 进度，契约 §1.1 冻结）。
    track 不合法 → :class:`ValueError`；position JSON 损坏 → 如实抛
    :class:`json.JSONDecodeError`。
    """
    if track not in TRACKS:
        raise ValueError(f"track 必须是 {'/'.join(TRACKS)} 之一，收到 {track!r}")
    row = conn.execute(_SELECT_SQL, (capture_id, track)).fetchone()
    if row is None:
        return None
    data: dict[str, object] = json.loads(row["position"])
    if not isinstance(data, dict):
        raise ValueError(f"capture {capture_id} 的 {track} 进度 position 不是 JSON 对象")
    data["updated_at"] = row["updated_at"]
    return data
