"""service/video（R02-T16）：来源链接构造 + 媒体续看进度。

全离线 tmp 库（init_db 直达 v4——含 capture_progress 表），SQL 造数。
验收口径（任务卡 T16 + 契约 §1.1/v1.1 ④）：

- 原站链接只用登记公开 URL（canonical 重建 → resolved_page_url →
  submitted_url），零临时媒体 URL/凭证；B站 BV 页 ``?t=<秒>`` 时间定位，
  不支持平台如实 supports_time=False+说明（不伪装已定位播放）；
- 进度绑定 capture+媒体资产（错 capture 不串、错资产拒绑）；
  00:00/后半段/接近结尾保存恢复；重启持久（新连接重读）；
  超出 max(end_ms) / 无时长 / 资产消失 → needs_reposition=True 如实。
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from siftark.catalog import init_db
from siftark.service.capture_select import UnknownCapture
from siftark.service.video import (
    UnknownArtifact,
    UnknownResource,
    duration_ms,
    format_timecode,
    save_watch_position,
    source_link,
    watch_position,
)


def _mk_resource(
    conn,
    rid,
    *,
    platform="bilibili",
    native_id="BV1xx411c7mD",
    part_id=None,
):
    conn.execute("BEGIN")
    conn.execute(
        "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type)"
        " VALUES (?, ?, ?, ?, 'video')",
        (rid, platform, native_id, part_id),
    )
    conn.commit()


def _mk_capture(
    conn,
    cid,
    rid,
    *,
    submitted_url="https://b23.tv/abc-share-token",
    resolved_page_url=None,
    captured_at="2026-10-05T00:00:00.000Z",
):
    conn.execute("BEGIN")
    conn.execute(
        "INSERT INTO captures (capture_id, resource_id, submitted_url, resolved_page_url,"
        " captured_at, access_state, coverage_mode, dir)"
        " VALUES (?, ?, ?, ?, ?, 'public', 'full_text', 'objects/x')",
        (cid, rid, submitted_url, resolved_page_url, captured_at),
    )
    conn.commit()


def _mk_span(conn, cid, ord_, start_ms, end_ms, text="字幕段"):
    conn.execute("BEGIN")
    conn.execute(
        "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (f"doc-{cid}-{ord_}", cid, ord_, start_ms, end_ms, text),
    )
    conn.commit()


def _mk_media_artifact(conn, cid, aid, *, kind="video", path="captures/c1/kept.mp4"):
    conn.execute("BEGIN")
    conn.execute(
        "INSERT INTO artifacts (artifact_id, capture_id, kind, path, mime)"
        " VALUES (?, ?, ?, ?, 'video/mp4')",
        (aid, cid, kind, path),
    )
    conn.commit()


class TestSourceLinkCanonical:
    """原站链接：canonical 优先、登记 URL 回退、时间参数按平台。"""

    @pytest.fixture(autouse=True)
    def _register_test_bili_playback_plugin(self):
        from siftark.plugins import PlatformPlugin, Plugin, register_plugin

        def _build_bili_playback(
            native_id: str, part_id: str | None = None, *, content_type: str = ""
        ):
            del content_type
            if native_id.startswith("BV"):
                part_num = int(part_id) if part_id and part_id.isdigit() else None
                base = f"https://www.bilibili.com/video/{native_id}"
                watch = f"{base}?p={part_num}" if part_num and part_num > 1 else base
                return {
                    "provider": "bilibili",
                    "video_id": native_id,
                    "part": part_num,
                    "watch_url": watch,
                    "supports_time": True,
                }
            if native_id.startswith(("ep", "ss")):
                return {
                    "watch_url": f"https://www.bilibili.com/bangumi/play/{native_id}",
                    "supports_time": False,
                }
            if native_id.startswith("opus:"):
                return {
                    "watch_url": f"https://www.bilibili.com/opus/{native_id.split(':', 1)[1]}",
                    "supports_time": False,
                }
            if native_id.startswith("cv:"):
                return {
                    "watch_url": f"https://www.bilibili.com/read/cv{native_id.split(':', 1)[1]}",
                    "supports_time": False,
                }
            if native_id.startswith("dynamic:"):
                return {
                    "watch_url": f"https://t.bilibili.com/{native_id.split(':', 1)[1]}",
                    "supports_time": False,
                }
            return None

        register_plugin(
            Plugin(
                name="test-bili-playback",
                platforms=(
                    PlatformPlugin(
                        id="bilibili",
                        label="B站",
                        source_kind="bilibili",
                        is_video=True,
                        build_playback=_build_bili_playback,
                    ),
                ),
            )
        )

    def test_bilibili_bv_canonical_beats_share_link(self, tmp_path):
        conn = init_db(tmp_path / "catalog.sqlite")
        _mk_resource(conn, "r1")
        _mk_capture(conn, "c1", "r1")
        link = source_link(conn, "r1")
        assert link.url == "https://www.bilibili.com/video/BV1xx411c7mD"
        assert link.origin == "canonical"
        assert link.supports_time is True
        assert link.time_url is None and link.note is None
        conn.close()

    def test_bilibili_part_and_time_param(self, tmp_path):
        conn = init_db(tmp_path / "catalog.sqlite")
        _mk_resource(conn, "r1", part_id="3")
        _mk_capture(conn, "c1", "r1")
        link = source_link(conn, "r1", t_ms=90_000)
        assert link.url == "https://www.bilibili.com/video/BV1xx411c7mD?p=3"
        assert link.time_url == "https://www.bilibili.com/video/BV1xx411c7mD?p=3&t=90"
        assert link.t_label == "1:30"
        assert link.supports_time is True
        conn.close()

    def test_bilibili_time_only_and_zero(self, tmp_path):
        conn = init_db(tmp_path / "catalog.sqlite")
        _mk_resource(conn, "r1")
        _mk_capture(conn, "c1", "r1")
        assert source_link(conn, "r1", t_ms=0).time_url.endswith("?t=0")
        link = source_link(conn, "r1", t_ms=15_430_000)
        assert link.time_url.endswith("?t=15430")
        assert link.t_label == "4:17:10"
        conn.close()

    def test_bilibili_bangumi_no_time_support(self, tmp_path):
        conn = init_db(tmp_path / "catalog.sqlite")
        _mk_resource(conn, "r1", native_id="ep47")
        _mk_capture(conn, "c1", "r1")
        link = source_link(conn, "r1", t_ms=65_000)
        assert link.url == "https://www.bilibili.com/bangumi/play/ep47"
        assert link.supports_time is False
        assert link.time_url is None
        assert link.note and "时间" in link.note
        assert link.t_label == "1:05"
        conn.close()

    def test_registered_url_fallback_chain(self, tmp_path):
        """不可重建 canonical 的平台：resolved_page_url 优先于 submitted_url。"""
        conn = init_db(tmp_path / "catalog.sqlite")
        _mk_resource(conn, "r1", platform="douyin", native_id="7421895231008123")
        _mk_capture(
            conn,
            "c1",
            "r1",
            submitted_url="https://v.douyin.com/iAbCdEf/",
            resolved_page_url="https://www.douyin.com/video/7421895231008123",
        )
        link = source_link(conn, "r1")
        assert link.url == "https://www.douyin.com/video/7421895231008123"
        assert link.origin == "resolved_page_url"
        # 抖音未验证时间参数：如实不支持，绝不伪装已定位播放
        timed = source_link(conn, "r1", t_ms=30_000)
        assert timed.supports_time is False
        assert timed.time_url is None
        assert timed.note is not None
        assert timed.t_label == "0:30"
        conn.close()

    def test_submitted_url_used_when_no_resolved(self, tmp_path):
        conn = init_db(tmp_path / "catalog.sqlite")
        _mk_resource(conn, "r1", platform="weixin_mp", native_id="sn-abc123")
        _mk_capture(
            conn,
            "c1",
            "r1",
            submitted_url="https://mp.weixin.qq.com/s/sn-abc123?chksm=token",
        )
        link = source_link(conn, "r1")
        assert link.origin == "submitted_url"
        assert link.url.startswith("https://mp.weixin.qq.com/s/")
        assert link.supports_time is False
        conn.close()

    def test_web_platform_native_id_is_url(self, tmp_path):
        conn = init_db(tmp_path / "catalog.sqlite")
        _mk_resource(conn, "r1", platform="web", native_id="https://ex.com/a?keep=1")
        _mk_capture(conn, "c1", "r1")
        link = source_link(conn, "r1")
        assert link.url == "https://ex.com/a?keep=1"
        assert link.origin == "canonical"
        conn.close()

    def test_youtube_canonical_and_exact_time_support(self, tmp_path):
        """YouTube 可重建 watch?v= canonical，并支持 &t=<整秒> 精确定位。"""
        conn = init_db(tmp_path / "catalog.sqlite")
        _mk_resource(conn, "r1", platform="youtube", native_id="dQw4w9WgXcQ")
        _mk_capture(conn, "c1", "r1")
        for t_ms, sec in (
            (0, 0),
            (999, 0),
            (1000, 1),
            (65_555, 65),
            (3_661_000, 3661),
        ):
            link = source_link(conn, "r1", t_ms=t_ms)
            assert link.url == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
            assert link.supports_time is True
            assert link.time_url == f"https://www.youtube.com/watch?v=dQw4w9WgXcQ&t={sec}"
            assert link.note is None
        conn.close()

    def test_bilibili_time_floor_and_articles_no_time_support(self, tmp_path):
        """B站 BV 向下取整秒；opus/cv/dynamic 仅建公开页，不支持时间定位。"""
        conn = init_db(tmp_path / "catalog.sqlite")
        _mk_resource(conn, "r-bv", part_id="2")
        _mk_capture(conn, "c-bv", "r-bv")
        assert (
            source_link(conn, "r-bv", t_ms=999).time_url
            == "https://www.bilibili.com/video/BV1xx411c7mD?p=2&t=0"
        )
        assert (
            source_link(conn, "r-bv", t_ms=65_555).time_url
            == "https://www.bilibili.com/video/BV1xx411c7mD?p=2&t=65"
        )
        assert (
            source_link(conn, "r-bv", t_ms=3_661_000).time_url
            == "https://www.bilibili.com/video/BV1xx411c7mD?p=2&t=3661"
        )
        for rid, native_id, expected in (
            ("r-opus", "opus:123456", "https://www.bilibili.com/opus/123456"),
            ("r-cv", "cv:654321", "https://www.bilibili.com/read/cv654321"),
            ("r-dyn", "dynamic:987654", "https://t.bilibili.com/987654"),
        ):
            _mk_resource(conn, rid, native_id=native_id)
            _mk_capture(conn, f"c-{rid}", rid)
            link = source_link(conn, rid, t_ms=10_000)
            assert link.url == expected
            assert link.supports_time is False
            assert link.time_url is None
        conn.close()

    def test_playback_descriptor_contract(self, tmp_path):
        from siftark.service.video import playback_descriptor

        conn = init_db(tmp_path / "catalog.sqlite")
        _mk_resource(conn, "r-bili", part_id="2")
        _mk_capture(conn, "c-bili", "r-bili")
        cover_path = (
            tmp_path / "objects" / "r-bili" / "captures" / "c-bili" / "assets" / "cover.png"
        )
        cover_path.parent.mkdir(parents=True)
        cover_path.write_bytes(b"png")
        conn.execute("BEGIN")
        conn.execute(
            "INSERT INTO artifacts (artifact_id, capture_id, kind, path, mime)"
            " VALUES ('a-cov', 'c-bili', 'video_cover',"
            " 'captures/c-bili/assets/cover.png', 'image/png')"
        )
        conn.commit()
        pb = playback_descriptor(conn, "r-bili", "c-bili", library_root=tmp_path)
        assert pb == {
            "provider": "bilibili",
            "video_id": "BV1xx411c7mD",
            "part": 2,
            "watch_url": "https://www.bilibili.com/video/BV1xx411c7mD?p=2",
            "supports_time": True,
            "poster": {"path": str(cover_path.resolve()), "status": None, "caption": ""},
        }
        _mk_resource(conn, "r-yt", platform="youtube", native_id="dQw4w9WgXcQ")
        assert playback_descriptor(conn, "r-yt") == {
            "provider": "youtube",
            "video_id": "dQw4w9WgXcQ",
            "part": None,
            "watch_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "supports_time": True,
            "poster": None,
        }
        _mk_resource(conn, "r-opus", native_id="opus:123")
        _mk_resource(conn, "r-dy", platform="douyin", native_id="7421")
        _mk_resource(conn, "r-bg", native_id="ep47")
        assert playback_descriptor(conn, "r-opus") is None
        assert playback_descriptor(conn, "r-dy") is None
        assert playback_descriptor(conn, "r-bg") is None
        conn.close()

    def test_unknown_resource(self, tmp_path):
        conn = init_db(tmp_path / "catalog.sqlite")
        with pytest.raises(UnknownResource):
            source_link(conn, "nope")
        conn.close()

    def test_non_http_registered_url_rejected(self, tmp_path):
        """历史脏行防御：登记 URL 非 http(s)（如 javascript:）绝不外发。"""
        conn = init_db(tmp_path / "catalog.sqlite")
        _mk_resource(conn, "r1", platform="weixin_mp", native_id="sn-x")
        _mk_capture(conn, "c1", "r1", submitted_url="javascript:alert(1)")
        with pytest.raises(ValueError):
            source_link(conn, "r1")
        conn.close()

    def test_unrebuildable_and_no_capture_raises(self, tmp_path):
        """ml 合集 token 不可重建 canonical 且无 capture → 如实失败。"""
        conn = init_db(tmp_path / "catalog.sqlite")
        _mk_resource(conn, "r1", native_id="ml123456", part_id=None)
        with pytest.raises(ValueError, match="无可用的已登记公开 URL"):
            source_link(conn, "r1")
        conn.close()

    def test_bad_t_ms_rejected(self, tmp_path):
        conn = init_db(tmp_path / "catalog.sqlite")
        _mk_resource(conn, "r1")
        _mk_capture(conn, "c1", "r1")
        with pytest.raises(ValueError):
            source_link(conn, "r1", t_ms=-1)
        with pytest.raises(ValueError):
            source_link(conn, "r1", t_ms=True)
        conn.close()

    def test_latest_capture_urls_used(self, tmp_path):
        """取该资源最新 capture 的登记 URL（旧 capture 的短链不抢位）。"""
        conn = init_db(tmp_path / "catalog.sqlite")
        _mk_resource(conn, "r1", platform="douyin", native_id="7421")
        _mk_capture(
            conn,
            "old",
            "r1",
            submitted_url="https://v.douyin.com/old-token/",
            captured_at="2026-10-01T00:00:00.000Z",
        )
        _mk_capture(
            conn,
            "new",
            "r1",
            submitted_url="https://v.douyin.com/new-token/",
            resolved_page_url="https://www.douyin.com/video/7421",
            captured_at="2026-10-05T00:00:00.000Z",
        )
        assert source_link(conn, "r1").url == "https://www.douyin.com/video/7421"
        conn.close()


class TestFormatTimecode:
    def test_shapes(self):
        assert format_timecode(0) == "0:00"
        assert format_timecode(90_000) == "1:30"
        assert format_timecode(6_543_000) == "1:49:03"
        with pytest.raises(ValueError):
            format_timecode(-1)
        with pytest.raises(ValueError):
            format_timecode(True)  # type: ignore[arg-type]


class TestDurationMs:
    def test_max_end_ms_across_spans(self, tmp_path):
        conn = init_db(tmp_path / "catalog.sqlite")
        _mk_resource(conn, "r1")
        _mk_capture(conn, "c1", "r1")
        _mk_span(conn, "c1", 0, None, None, "无时间码的文章式段落")
        _mk_span(conn, "c1", 1, 0, 30_000)
        _mk_span(conn, "c1", 2, 30_000, 95_000)
        assert duration_ms(conn, "c1") == 95_000
        conn.close()

    def test_no_spans_or_all_null_is_none(self, tmp_path):
        conn = init_db(tmp_path / "catalog.sqlite")
        _mk_resource(conn, "r1")
        _mk_capture(conn, "empty", "r1")
        _mk_capture(conn, "nulls", "r1")
        _mk_span(conn, "nulls", 0, None, None)
        assert duration_ms(conn, "empty") is None
        assert duration_ms(conn, "nulls") is None
        conn.close()

    def test_unknown_capture(self, tmp_path):
        conn = init_db(tmp_path / "catalog.sqlite")
        with pytest.raises(UnknownCapture):
            duration_ms(conn, "ghost")
        conn.close()


class TestWatchPosition:
    def _seed_with_media(self, tmp_path):
        conn = init_db(tmp_path / "catalog.sqlite")
        _mk_resource(conn, "r1")
        _mk_capture(conn, "c1", "r1")
        _mk_span(conn, "c1", 0, 0, 30_000)
        _mk_span(conn, "c1", 1, 30_000, 600_000)  # 时长 10 分钟
        _mk_media_artifact(conn, "c1", "a-video")
        return conn

    def test_save_and_resume_zero_mid_near_end(self, tmp_path):
        conn = self._seed_with_media(tmp_path)
        for ms in (0, 480_000, 600_000):  # 00:00 / 后半段 / 恰好结尾
            pos = save_watch_position(conn, "c1", "a-video", ms)
            assert pos.ms == ms and pos.artifact_id == "a-video"
            assert pos.needs_reposition is False
            assert pos.note is None
            back = watch_position(conn, "c1")
            assert back is not None and back.ms == ms
            assert back.needs_reposition is False
            assert back.duration_ms == 600_000
        conn.close()

    def test_beyond_duration_needs_reposition(self, tmp_path):
        conn = self._seed_with_media(tmp_path)
        pos = save_watch_position(conn, "c1", "a-video", 600_001)
        assert pos.needs_reposition is True
        assert "超出" in (pos.note or "")
        back = watch_position(conn, "c1")
        assert back is not None
        assert back.ms == 600_001 and back.needs_reposition is True
        conn.close()

    def test_persisted_across_restart(self, tmp_path):
        """重启持久：新连接（新进程等价）重读 capture_progress。"""
        conn = self._seed_with_media(tmp_path)
        save_watch_position(conn, "c1", "a-video", 251_000)
        db_path = tmp_path / "catalog.sqlite"
        conn.close()
        fresh = sqlite3.connect(db_path)
        fresh.row_factory = sqlite3.Row
        back = watch_position(fresh, "c1")
        assert back is not None
        assert (back.ms, back.artifact_id) == (251_000, "a-video")
        assert back.needs_reposition is False
        assert isinstance(back.updated_at, str) and back.updated_at
        fresh.close()

    def test_wrong_capture_does_not_leak(self, tmp_path):
        """进度按 capture 主键隔离：错 capture 不串字幕/进度。"""
        conn = self._seed_with_media(tmp_path)
        _mk_capture(conn, "c2", "r1", captured_at="2026-10-06T00:00:00.000Z")
        save_watch_position(conn, "c1", "a-video", 120_000)
        assert watch_position(conn, "c2") is None
        # c2 的 span 独立（更短的时长），不影响 c1 的恢复判定
        _mk_span(conn, "c2", 0, 0, 90_000)
        back = watch_position(conn, "c1")
        assert back is not None and back.needs_reposition is False
        conn.close()

    def test_artifact_of_other_capture_rejected(self, tmp_path):
        conn = self._seed_with_media(tmp_path)
        _mk_capture(conn, "c2", "r1")
        with pytest.raises(UnknownArtifact):
            save_watch_position(conn, "c2", "a-video", 1_000)
        with pytest.raises(UnknownArtifact):
            save_watch_position(conn, "c1", "ghost", 1_000)
        conn.close()

    def test_non_media_artifact_rejected(self, tmp_path):
        conn = self._seed_with_media(tmp_path)
        _mk_media_artifact(conn, "c1", "a-text", kind="source_text")
        with pytest.raises(UnknownArtifact, match="可播放"):
            save_watch_position(conn, "c1", "a-text", 1_000)
        conn.close()

    def test_audio_artifact_bindable(self, tmp_path):
        conn = self._seed_with_media(tmp_path)
        _mk_media_artifact(conn, "c1", "a-audio", kind="audio")
        pos = save_watch_position(conn, "c1", "a-audio", 5_000)
        assert pos.needs_reposition is False
        conn.close()

    def test_unknown_capture_and_bad_ms(self, tmp_path):
        conn = self._seed_with_media(tmp_path)
        with pytest.raises(UnknownCapture):
            save_watch_position(conn, "ghost", "a-video", 1_000)
        with pytest.raises(UnknownCapture):
            watch_position(conn, "ghost")
        with pytest.raises(ValueError):
            save_watch_position(conn, "c1", "a-video", -5)
        conn.close()

    def test_pending_transaction_guard(self, tmp_path):
        conn = self._seed_with_media(tmp_path)
        conn.execute("BEGIN")
        try:
            with pytest.raises(RuntimeError):
                save_watch_position(conn, "c1", "a-video", 1_000)
        finally:
            conn.rollback()
        conn.close()

    def test_bound_artifact_disappeared(self, tmp_path):
        """保存后资产行被清（重抓/清理）：如实 needs_reposition。"""
        conn = self._seed_with_media(tmp_path)
        save_watch_position(conn, "c1", "a-video", 60_000)
        conn.execute("BEGIN")
        conn.execute("DELETE FROM artifacts WHERE artifact_id = 'a-video'")
        conn.commit()
        back = watch_position(conn, "c1")
        assert back is not None
        assert back.needs_reposition is True
        assert "资产已不存在" in (back.note or "")
        conn.close()

    def test_no_duration_needs_reposition(self, tmp_path):
        """无 span 即无时长：可保存但恢复时提示重新选择（契约 §1.1）。"""
        conn = init_db(tmp_path / "catalog.sqlite")
        _mk_resource(conn, "r1")
        _mk_capture(conn, "c1", "r1")
        _mk_media_artifact(conn, "c1", "a-video")
        pos = save_watch_position(conn, "c1", "a-video", 60_000)
        assert pos.duration_ms is None
        assert pos.needs_reposition is True
        assert "无有效时长" in (pos.note or "")
        conn.close()

    def test_corrupt_position_json_fails_closed(self, tmp_path):
        conn = self._seed_with_media(tmp_path)
        save_watch_position(conn, "c1", "a-video", 60_000)
        conn.execute("BEGIN")
        conn.execute(
            "UPDATE capture_progress SET position = '{broken' "
            "WHERE capture_id = 'c1' AND track = 'media'"
        )
        conn.commit()
        with pytest.raises(ValueError, match="损坏"):
            watch_position(conn, "c1")
        conn.execute("BEGIN")
        conn.execute(
            "UPDATE capture_progress SET position = ? WHERE capture_id = 'c1' AND track = 'media'",
            (json.dumps({"artifact_id": "a-video"}),),
        )
        conn.commit()
        with pytest.raises(ValueError, match="损坏"):
            watch_position(conn, "c1")
        conn.close()

    def test_upsert_overwrites_same_track(self, tmp_path):
        conn = self._seed_with_media(tmp_path)
        save_watch_position(conn, "c1", "a-video", 100_000)
        save_watch_position(conn, "c1", "a-video", 200_000)
        rows = conn.execute(
            "SELECT COUNT(*) AS n FROM capture_progress WHERE capture_id = 'c1'"
        ).fetchone()["n"]
        assert rows == 1
        assert watch_position(conn, "c1").ms == 200_000
        conn.close()


def test_media_track_isolated_from_article_track(tmp_path):
    """media 与 article 各占一行（复合主键 track 区分），互不干扰。"""
    conn = init_db(tmp_path / "catalog.sqlite")
    _mk_resource(conn, "r1")
    _mk_capture(conn, "c1", "r1")
    _mk_span(conn, "c1", 0, 0, 600_000)
    _mk_media_artifact(conn, "c1", "a-video")
    conn.execute("BEGIN")
    conn.execute(
        "INSERT INTO capture_progress (capture_id, track, position) VALUES ('c1', 'article', ?)",
        (json.dumps({"doc_id": "d0", "ord": 3}),),
    )
    conn.commit()
    save_watch_position(conn, "c1", "a-video", 42_000)
    tracks = {
        row["track"]
        for row in conn.execute("SELECT track FROM capture_progress WHERE capture_id = 'c1'")
    }
    assert tracks == {"article", "media"}
    assert watch_position(conn, "c1").ms == 42_000
    conn.close()
