"""Unit tests for shared subtitle timing & coverage completeness checks."""

from __future__ import annotations

import json

from siftark.adapters.video_completeness import (
    COVERED_MIN_RATIO,
    TAIL_GAP_RATIO,
    TAIL_GAP_WARN_S,
    SubtitleCoverage,
    check,
    parse_subtitle_timings,
)

JSON_SUBS = json.dumps(
    {
        "body": [
            {"from": 5.0, "to": 8.2, "content": "first"},
            {"from": 65.0, "to": 69.5, "content": "second"},
        ]
    }
)

VTT_SUBS = (
    "WEBVTT\n\n"
    "00:00:03.500 --> 00:00:06.000\nfirst\n\n"
    "00:01:02.000 --> 00:01:05.250 align:start\nsecond\n"
)


def test_parse_subtitle_timings_vtt_and_json() -> None:
    assert parse_subtitle_timings(JSON_SUBS, "json") == ((5.0, 8.2), (65.0, 69.5))
    assert parse_subtitle_timings(VTT_SUBS, "vtt") == ((3.5, 6.0), (62.0, 65.25))
    assert parse_subtitle_timings("{bad json", "json") == ()
    assert parse_subtitle_timings("WEBVTT", "unknown") == ()


def test_check_coverage_thresholds_and_overlaps() -> None:
    full = check(100.0, [(0.0, 60.0), (50.0, 95.0)])
    assert isinstance(full, SubtitleCoverage)
    assert full.missing == ()
    assert full.covered_ratio == 0.95
    assert full.tail_gap_s == 5.0

    tail = check(600.0, [(0.0, 400.0)])
    assert "subtitle_tail" in tail.missing
    assert tail.tail_gap_s > max(TAIL_GAP_WARN_S, TAIL_GAP_RATIO * 600.0)

    sparse = check(100.0, [(0.0, 20.0), (80.0, 95.0)])
    assert sparse.covered_ratio < COVERED_MIN_RATIO
    assert "subtitle_sparse" in sparse.missing

    empty = check(100.0, [])
    assert empty.missing == ("subtitle_empty",)

    unknown = check(None, [(0.0, 10.0)])
    assert unknown.missing == ("duration_unknown",)
    assert unknown.covered_ratio == -1.0
