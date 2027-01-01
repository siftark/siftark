"""subtitles 单测：vtt/json3 判型、cue 解析（含内嵌标签剥离）、可读版转换。"""

from __future__ import annotations

import pytest

from siftark.adapters.youtube.subtitles import (
    Cue,
    SubtitleFormatError,
    parse_cues,
    read_payload,
    to_readable_markdown,
)


class TestReadPayload:
    def test_vtt_detected(self, tmp_path, load_fixture_text):
        f = tmp_path / "a.vtt"
        f.write_text(load_fixture_text("subtitle_sample.vtt"), encoding="utf-8")
        raw, fmt = read_payload(f)
        assert fmt == "vtt"
        assert raw.startswith("WEBVTT")

    def test_json3_detected(self, tmp_path):
        f = tmp_path / "a.json3"
        f.write_text('{"events": [{"tStartMs": 0, "segs": [{"utf8": "hi"}]}]}', encoding="utf-8")
        _, fmt = read_payload(f)
        assert fmt == "json3"

    @pytest.mark.parametrize(
        "content",
        [
            "随便一段文本",  # 两者都不像
            '{"body": [{"from": 0, "to": 1, "content": "b站形态"}]}',  # JSON 但无 events
            "[1, 2]",  # JSON 数组
        ],
    )
    def test_unsupported_formats_rejected(self, tmp_path, content):
        f = tmp_path / "a.txt"
        f.write_text(content, encoding="utf-8")
        with pytest.raises(SubtitleFormatError):
            read_payload(f)


class TestParseCuesVtt:
    def test_four_cues_with_exact_ms(self, load_fixture_text):
        cues = parse_cues(load_fixture_text("subtitle_sample.vtt"), "vtt")
        assert cues == (
            Cue(5000, 9200, "大家好，今天聊聊本地优先的收藏库。"),
            Cue(9200, 15500, "甩链接、抓取、总结、入库，四步一条龙。"),
            Cue(16000, 21480, "检索与引文定位都依赖字幕时间码，独有词玄圃芝田在这里。"),
            Cue(21480, 27000, "最后一条 cue 收尾，覆盖区间与视频时长对齐。"),
        )

    def test_hours_optional_timestamp(self):
        vtt = "WEBVTT\n\n00:05.000 --> 00:09.000\n分钟形态\n"
        assert parse_cues(vtt, "vtt") == (Cue(5000, 9000, "分钟形态"),)

    def test_multiline_cue_merged(self):
        vtt = "WEBVTT\n\n00:00:01.000 --> 00:00:04.000\n第一行\n第二行\n\n"
        assert parse_cues(vtt, "vtt") == (Cue(1000, 4000, "第一行 第二行"),)

    def test_inline_tags_stripped(self):
        """YouTube ASR vtt 的 <c>/<00:00:01.234> 内嵌标签剥离（渲染指令非台词）。"""
        vtt = (
            "WEBVTT\n\n"
            "00:00:01.000 --> 00:00:04.000\n"
            "<00:00:01.000><c>hello</c>\n"
            "<00:00:02.500><c> world</c>\n"
        )
        assert parse_cues(vtt, "vtt") == (Cue(1000, 4000, "hello world"),)

    def test_note_and_header_skipped(self):
        vtt = (
            "WEBVTT\nKind: captions\nNOTE 这是注释行\n\n"
            "00:00:01.000 --> 00:00:02.000\n正片\n"
        )
        assert parse_cues(vtt, "vtt") == (Cue(1000, 2000, "正片"),)

    def test_empty_vtt_is_empty_tuple(self):
        assert parse_cues("WEBVTT\n", "vtt") == ()

    def test_garbage_is_empty_tuple(self):
        assert parse_cues("not a vtt at all", "vtt") == ()
        assert parse_cues("anything", "unknown-fmt") == ()


class TestParseCuesJson3:
    def test_events_parsed_with_offsets(self, load_fixture_text):
        cues = parse_cues(load_fixture_text("subtitle_sample.json3"), "json3")
        assert cues == (
            Cue(1000, 3400, "hello world"),
            Cue(5200, 8300, "本地优先的收藏库"),
        )

    def test_internal_newline_normalized(self):
        """json3 utf8 段内换行（live 实证）→ cue 单行（空白归一，原件不动）。"""
        raw = (
            '{"events": [{"tStartMs": 0, "dDurationMs": 2000,'
            ' "segs": [{"utf8": "♪ line one\\nand line two ♪"}]}]}'
        )
        cues = parse_cues(raw, "json3")
        assert cues == (Cue(0, 2000, "♪ line one and line two ♪"),)

    def test_timing_marker_events_skipped(self):
        """无 segs / segs 全空白的事件是纯时间轴标记 → 不产 cue。"""
        raw = (
            '{"events": ['
            '{"tStartMs": 0, "dDurationMs": 100},'
            '{"tStartMs": 100, "dDurationMs": 200, "segs": [{"utf8": " "}]},'
            '{"tStartMs": 300, "dDurationMs": 400, "segs": [{"utf8": "词"}]}'
            "]}"
        )
        assert parse_cues(raw, "json3") == (Cue(300, 700, "词"),)

    def test_bad_json_is_empty_tuple(self):
        assert parse_cues('{"events": [broken', "json3") == ()


class TestReadableMarkdown:
    def test_header_and_lines(self):
        md = to_readable_markdown(
            (Cue(0, 2000, "第一句"), Cue(65_000, 68_000, "一分零五秒的句子")),
            subtitle_kind="manual",
        )
        assert "人工上传字幕（manual）" in md
        assert "[00:00] 第一句" in md
        assert "[01:05] 一分零五秒的句子" in md
        assert md.endswith("\n")

    def test_kind_labels_cover_three_kinds(self):
        for kind, label in (
            ("auto_generated", "平台自动字幕（自动语音识别）"),
            ("machine_translated", "平台机翻字幕"),
        ):
            md = to_readable_markdown((), subtitle_kind=kind)
            assert label in md

    def test_unknown_kind_rejected(self):
        with pytest.raises(ValueError, match="unknown subtitle kind"):
            to_readable_markdown((), subtitle_kind="mystery")

    def test_bom_meta_prefix_lines_and_angle_brackets_preserved(self, tmp_path):
        """ADAPT-BUG-14 / CDX-BUG-19: BOM stripped; cue body lines & generics kept."""
        vtt = (
            "\ufeffWEBVTT\nKind: captions\n\n"
            "NOTE standalone comment block\nsecond comment line\n\n"
            "00:00:01.000 --> 00:00:05.000\n"
            "Language: Python\n"
            "NOTE: not a comment inside cue\n"
            "Region: US\n"
            "Style: clean\n"
            "<00:00:02.000><c>Use List<String></c> and a < b && c > d\n"
        )
        f = tmp_path / "bom.vtt"
        f.write_bytes(vtt.encode("utf-8"))
        raw, fmt = read_payload(f)
        assert fmt == "vtt" and raw.startswith("WEBVTT")
        cues = parse_cues(raw, fmt)
        assert len(cues) == 1
        assert cues[0].text == (
            "Language: Python NOTE: not a comment inside cue "
            "Region: US Style: clean Use List<String> and a < b && c > d"
        )
