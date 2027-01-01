"""备注持久化集成测试（R02-T04，对应 R01-7）：

URL/文件/视频导入入口的 note 必须落到 user_notes；重复 URL 新备注不丢；
同请求重放幂等；重启（新服务实例）仍在。全离线 MockTransport + 临时库。
"""

from __future__ import annotations

import contextlib
import sqlite3

from siftark.service import ClipService

ARTICLE_URL = "https://blog.example.com/posts/local-first-library"

NOTE_1 = "收藏时的第一句备注"
NOTE_2 = "后来补的第二句（含中文、换行\n与 <script> 特殊字符）"


def _notes_of(cfg, resource_id: str) -> list[str]:
    conn = sqlite3.connect(cfg.catalog_path)
    try:
        return [
            row[0]
            for row in conn.execute(
                "SELECT body FROM user_notes WHERE resource_id=? ORDER BY created_at, note_id",
                (resource_id,),
            )
        ]
    finally:
        conn.close()


class TestCaptureUrlNote:
    def test_new_capture_persists_note(self, cfg, make_transport):
        svc = ClipService(cfg, transport=make_transport())
        result = svc.capture_url(ARTICLE_URL, note=NOTE_1)
        assert _notes_of(cfg, result.resource_id) == [NOTE_1]

    def test_duplicate_url_new_note_is_kept(self, cfg, make_transport):
        svc = ClipService(cfg, transport=make_transport())
        first = svc.capture_url(ARTICLE_URL, note=NOTE_1)
        second = svc.capture_url(ARTICLE_URL, note=NOTE_2)
        assert second.duplicate is True
        assert second.resource_id == first.resource_id
        assert _notes_of(cfg, first.resource_id) == [NOTE_1, NOTE_2]

    def test_replay_same_note_is_idempotent(self, cfg, make_transport):
        svc = ClipService(cfg, transport=make_transport())
        first = svc.capture_url(ARTICLE_URL, note=NOTE_1)
        svc.capture_url(ARTICLE_URL, note=NOTE_1)  # 重放：不产生第二条
        assert _notes_of(cfg, first.resource_id) == [NOTE_1]

    def test_note_survives_restart(self, cfg, make_transport):
        svc = ClipService(cfg, transport=make_transport())
        first = svc.capture_url(ARTICLE_URL, note=NOTE_1)
        svc2 = ClipService(cfg, transport=make_transport())  # 新实例=重启
        again = svc2.capture_url(ARTICLE_URL, note=None)  # 无备注重复提交不动笔记
        assert again.resource_id == first.resource_id
        assert _notes_of(cfg, first.resource_id) == [NOTE_1]

    def test_no_note_means_no_row(self, cfg, make_transport):
        svc = ClipService(cfg, transport=make_transport())
        svc.capture_url(ARTICLE_URL)
        conn = sqlite3.connect(cfg.catalog_path)
        try:
            assert conn.execute("SELECT COUNT(*) FROM user_notes").fetchone()[0] == 0
        finally:
            conn.close()

    def test_blank_note_means_no_row(self, cfg, make_transport):
        svc = ClipService(cfg, transport=make_transport())
        svc.capture_url(ARTICLE_URL, note="   ")
        conn = sqlite3.connect(cfg.catalog_path)
        try:
            assert conn.execute("SELECT COUNT(*) FROM user_notes").fetchone()[0] == 0
        finally:
            conn.close()


class TestImportNote:
    def test_import_manual_file_persists_note(self, cfg, make_transport, tmp_path):
        (tmp_path / "page.md").write_text("# 标题\n\n导入正文段落。", encoding="utf-8")
        svc = ClipService(cfg, transport=make_transport())
        result = svc.import_manual_file(tmp_path / "page.md", ARTICLE_URL, note=NOTE_1)
        assert _notes_of(cfg, result.resource_id) == [NOTE_1]

    def test_import_video_file_persists_note(self, cfg, make_transport, tmp_path):
        media = tmp_path / "clip.mp4"
        media.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64)
        svc = ClipService(cfg, transport=make_transport())
        result = svc.import_video_file(media, "https://channels.example.com/x", note=NOTE_1)
        assert _notes_of(cfg, result.resource_id) == [NOTE_1]

    def test_import_failure_leaves_no_note(self, cfg, make_transport, tmp_path):
        svc = ClipService(cfg, transport=make_transport())
        # ImportFileError 透传即可，本测试只断言无 note 落库
        with contextlib.suppress(Exception):
            svc.import_manual_file(tmp_path / "missing.md", ARTICLE_URL, note=NOTE_1)
        conn = sqlite3.connect(cfg.catalog_path)
        try:
            assert conn.execute("SELECT COUNT(*) FROM user_notes").fetchone()[0] == 0
        finally:
            conn.close()
