"""extract 单测：dump-single-json 解析、视频号判定、选轨优先序（zh>en>首轨）。"""

from __future__ import annotations

import pytest

from siftark.adapters.youtube.extract import (
    AUTO_GENERATED,
    MACHINE_TRANSLATED,
    MANUAL,
    YtTrack,
    is_video_id,
    parse_dump_json,
    select_subtitle_track,
    watch_url,
)


class TestIsVideoId:
    @pytest.mark.parametrize(
        "value",
        ["dQw4w9WgXcQ", "aBcD3fGhIjK", "11char-_-ok", "00000000000"],
    )
    def test_eleven_char_video_ids(self, value):
        assert is_video_id(value)

    @pytest.mark.parametrize(
        "value",
        [
            "PLxyz1234567890abcde",  # 播放列表 token
            "WL",  # 稍后观看（2 字符）
            "RDdQw4w9WgXcQ",  # Mix（RD 前缀，13 字符）
            "dQw4w9WgXc",  # 10 字符（少一位）
            "dQw4w9WgXcQQ",  # 12 字符（多一位）
            "视频号不是ascii",  # 非法字符集
            "",
        ],
    )
    def test_non_video_tokens_rejected(self, value):
        assert not is_video_id(value)

    def test_watch_url_rebuild(self):
        assert watch_url("dQw4w9WgXcQ") == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


class TestParseDumpJson:
    def test_full_projection(self, load_fixture_json):
        meta = parse_dump_json(load_fixture_json("dump_manual.json"))
        assert meta.video_id == "dQw4w9WgXcQ"
        assert meta.title == "本地优先收藏库设计谈（YouTube 期）"
        assert meta.uploader == "示例科技频道"
        assert meta.duration_s == 28.0
        assert meta.is_live is False
        # 轨道：manual 2（zh-Hans/en）+ auto 1（en 原生）+ 翻译 1（zh-Hans-en）
        kinds = {(t.lang_key, t.kind) for t in meta.tracks}
        assert ("zh-Hans", MANUAL) in kinds
        assert ("en", MANUAL) in kinds
        assert ("en", AUTO_GENERATED) in kinds
        assert ("zh-Hans-en", MACHINE_TRANSLATED) in kinds

    def test_missing_fields_never_fabricated(self):
        meta = parse_dump_json({"id": "dQw4w9WgXcQ"})
        assert meta.title == "" and meta.uploader == "" and meta.duration_s == 0.0
        assert meta.tracks == () and meta.is_live is False

    @pytest.mark.parametrize(
        ("payload", "expected"),
        [
            ({"is_live": True}, True),
            ({"live_status": "is_live"}, True),
            ({"live_status": "is_upcoming"}, True),  # 首播（premiere）同样无稳定字幕
            ({"live_status": "post_live"}, True),  # 刚下播（VOD 未就绪）
            ({"live_status": "not_live"}, False),
            ({}, False),
        ],
    )
    def test_live_marker_detection(self, payload, expected):
        assert parse_dump_json(payload).is_live is expected

    def test_two_segment_auto_pairs_stay_auto_generated(self):
        """两段翻译对（de-en 形态）拿不准 → 如实归 auto_generated，不猜成翻译。"""
        meta = parse_dump_json({"automatic_captions": {"de-en": [{"ext": "json3"}]}})
        assert meta.tracks[0].kind == AUTO_GENERATED


class TestSelectSubtitleTrack:
    def test_empty_is_none(self):
        assert select_subtitle_track(()) is None

    def test_zh_manual_wins_all(self):
        tracks = (
            YtTrack("en", "English", MANUAL, "vtt"),
            YtTrack("zh", "中文", AUTO_GENERATED, "json3"),
            YtTrack("ja", "日本語", MANUAL, "vtt"),
        )
        assert select_subtitle_track(tracks).lang_key == "zh"

    def test_zh_priority_order_within_kind(self):
        tracks = (
            YtTrack("zh", "中文", AUTO_GENERATED, "json3"),
            YtTrack("zh-Hans", "简体", AUTO_GENERATED, "json3"),
            YtTrack("zh-Hant", "繁体", AUTO_GENERATED, "json3"),
        )
        assert select_subtitle_track(tracks).lang_key == "zh-Hans"

    def test_zh_beats_en_across_kinds(self):
        """语言优先于属性：zh 的 ASR 轨优先于 en 的人工轨（任务卡「zh>en>首轨」）。"""
        tracks = (
            YtTrack("en", "English", MANUAL, "vtt"),
            YtTrack("zh-Hans", "简体", AUTO_GENERATED, "json3"),
        )
        picked = select_subtitle_track(tracks)
        assert (picked.lang_key, picked.kind) == ("zh-Hans", AUTO_GENERATED)

    def test_no_zh_no_en_falls_back_deterministic(self):
        tracks = (
            YtTrack("ja", "日本語", AUTO_GENERATED, "json3"),
            YtTrack("fr", "Français", MANUAL, "vtt"),
        )
        # 同语言组内 manual > auto：fr 人工优先
        assert select_subtitle_track(tracks).lang_key == "fr"

    def test_original_beats_translated_zh(self):
        """Original/manual tracks beat machine-translated tracks; zh wins among translated."""
        tracks = (
            YtTrack("zh-Hans-en", "简体（机翻）", MACHINE_TRANSLATED, "json3"),
            YtTrack("en", "English", MANUAL, "vtt"),
        )
        assert select_subtitle_track(tracks).lang_key == "en"
        translated_only = (
            YtTrack("fr-en", "Français (machine)", MACHINE_TRANSLATED, "json3"),
            YtTrack("zh-Hans-en", "简体（机翻）", MACHINE_TRANSLATED, "json3"),
        )
        assert select_subtitle_track(translated_only).lang_key == "zh-Hans-en"
        with_native_zh = tracks + (YtTrack("zh", "中文", AUTO_GENERATED, "json3"),)
        assert select_subtitle_track(with_native_zh).lang_key == "zh"


class TestExtractSubtitleUrl:
    def test_prefers_json3_and_filters_unsafe_urls(self):
        from siftark.adapters.youtube.extract import extract_subtitle_url

        raw = {
            "subtitles": {
                "zh-Hans": [
                    {"ext": "vtt", "url": "https://www.youtube.com/api/timedtext?lang=zh-Hans"},
                    {"ext": "json3", "url": "https://www.youtube.com/api/timedtext?fmt=json3"},
                ],
                "evil": [
                    {"ext": "json3", "url": "http://www.youtube.com/insecure"},
                    {"ext": "json3", "url": "https://evil.example/sub.json3"},
                    {"ext": "vtt", "url": "https://user:pass@www.youtube.com/sub.vtt"},
                ],
            }
        }
        assert extract_subtitle_url(raw, "zh-Hans", auto=False) == (
            "https://www.youtube.com/api/timedtext?fmt=json3"
        )
        assert extract_subtitle_url(raw, "evil", auto=False) is None
