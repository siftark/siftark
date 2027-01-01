"""阅读进度服务测试（R02-T15，契约 §1.1 capture_progress）。

核心口径：进度绑定 capture——重抓新 capture 查不到=无进度（不跨 capture
套用）；同 capture UPSERT 覆盖；重启（重开连接）持久。全离线 tmp 库。
"""

from __future__ import annotations

import json

import pytest

from siftark.catalog import init_db
from siftark.service.capture_select import UnknownCapture
from siftark.service.progress import get_progress, save_article_progress


def _mk(tmp_path):
    """建库 + 一个资源两个 capture（c1 有三段，c2 一段），返回 conn。"""
    conn = init_db(tmp_path / "catalog.sqlite")
    conn.execute("BEGIN")
    conn.execute(
        "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type)"
        " VALUES ('r1', 'web', 'ex.com/a', NULL, 'article')"
    )
    for cid in ("c1", "c2"):
        conn.execute(
            "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at,"
            " access_state, coverage_mode, dir)"
            " VALUES (?, 'r1', 'https://ex.com/a', '2026-10-01T00:00:00.000Z',"
            " 'public', 'full_text', 'objects/r1/captures/'||?)",
            (cid, cid),
        )
    for i in range(3):
        conn.execute(
            "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text)"
            " VALUES (?, 'c1', ?, NULL, NULL, ?)",
            (f"d1-{i}", i, f"第一版段落 {i}"),
        )
    conn.execute(
        "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text)"
        " VALUES ('d2-0', 'c2', 0, NULL, NULL, '重抓后的新段落')"
    )
    conn.commit()
    return conn


class TestSaveAndGet:
    def test_roundtrip_article(self, tmp_path):
        conn = _mk(tmp_path)
        save_article_progress(conn, "c1", "d1-2", 2)
        conn.commit()
        got = get_progress(conn, "c1", "article")
        assert got == {"doc_id": "d1-2", "ord": 2, "updated_at": got["updated_at"]}
        assert got["updated_at"]
        conn.close()

    def test_upsert_overwrites_same_track(self, tmp_path):
        conn = _mk(tmp_path)
        save_article_progress(conn, "c1", "d1-0", 0)
        conn.commit()
        save_article_progress(conn, "c1", "d1-2", 2)
        conn.commit()
        rows = conn.execute(
            "SELECT COUNT(*) AS n FROM capture_progress WHERE capture_id='c1'"
        ).fetchone()["n"]
        assert rows == 1  # UPSERT 不增行
        got = get_progress(conn, "c1", "article")
        assert got["doc_id"] == "d1-2" and got["ord"] == 2
        conn.close()

    def test_rollback_keeps_old_progress(self, tmp_path):
        """调用方管事务：回滚后进度不被污染。"""
        conn = _mk(tmp_path)
        save_article_progress(conn, "c1", "d1-0", 0)
        conn.commit()
        conn.execute("BEGIN")
        save_article_progress(conn, "c1", "d1-2", 2)
        conn.rollback()
        assert get_progress(conn, "c1", "article")["doc_id"] == "d1-0"
        conn.close()

    def test_persists_across_reconnect(self, tmp_path):
        """重启持久：关连接重开，进度仍在。"""
        db = tmp_path / "catalog.sqlite"
        conn = _mk(tmp_path)
        save_article_progress(conn, "c1", "d1-1", 1)
        conn.commit()
        conn.close()
        reopened = init_db(db)
        got = get_progress(reopened, "c1", "article")
        assert got is not None and got["doc_id"] == "d1-1" and got["ord"] == 1
        reopened.close()


class TestCaptureBinding:
    def test_new_capture_has_no_progress(self, tmp_path):
        """契约 §1.1：重抓新 capture 不自动套用旧进度——查不到=无进度。"""
        conn = _mk(tmp_path)
        save_article_progress(conn, "c1", "d1-2", 2)
        conn.commit()
        assert get_progress(conn, "c2", "article") is None
        conn.close()

    def test_unknown_capture_rejected(self, tmp_path):
        conn = _mk(tmp_path)
        with pytest.raises(UnknownCapture):
            save_article_progress(conn, "nope", "d1-0", 0)
        conn.close()

    def test_doc_from_other_capture_rejected(self, tmp_path):
        """进度锚点必须属于同一 capture——跨 capture 的 doc 拒绝写入。"""
        conn = _mk(tmp_path)
        with pytest.raises(ValueError, match="不属于"):
            save_article_progress(conn, "c2", "d1-2", 2)
        assert get_progress(conn, "c2", "article") is None  # 拒绝即零残留
        conn.close()

    def test_no_progress_for_unknown_capture_is_none(self, tmp_path):
        conn = _mk(tmp_path)
        assert get_progress(conn, "ghost", "article") is None
        conn.close()


class TestContract:
    def test_invalid_track_rejected(self, tmp_path):
        conn = _mk(tmp_path)
        with pytest.raises(ValueError, match="track"):
            get_progress(conn, "c1", "timeline")
        conn.close()

    def test_media_track_readable(self, tmp_path):
        """media=``{"artifact_id","ms"}``（写入方在 T16），读侧原样透传。"""
        conn = _mk(tmp_path)
        position = json.dumps({"artifact_id": "a1", "ms": 1543000})
        conn.execute(
            "INSERT INTO capture_progress (capture_id, track, position) VALUES ('c1', 'media', ?)",
            (position,),
        )
        conn.commit()
        got = get_progress(conn, "c1", "media")
        assert got == {"artifact_id": "a1", "ms": 1543000, "updated_at": got["updated_at"]}
        conn.close()

    def test_corrupt_position_raises(self, tmp_path):
        """行内 JSON 损坏如实抛错，不吞成「无进度」。"""
        conn = _mk(tmp_path)
        conn.execute(
            "INSERT INTO capture_progress (capture_id, track, position)"
            " VALUES ('c1', 'article', 'not-json')"
        )
        conn.commit()
        with pytest.raises(json.JSONDecodeError):
            get_progress(conn, "c1", "article")
        conn.close()

    def test_position_json_shape(self, tmp_path):
        """article track 的 position 形态 = 契约冻结的 {"doc_id","ord"}。"""
        conn = _mk(tmp_path)
        save_article_progress(conn, "c1", "d1-1", 1)
        conn.commit()
        raw = conn.execute(
            "SELECT position FROM capture_progress WHERE capture_id='c1' AND track='article'"
        ).fetchone()["position"]
        assert set(json.loads(raw)) == {"doc_id", "ord"}
        conn.close()
