"""R03-T22：视频体验数据模块（video_experience）。

全离线：tmp_path 临时库（init_db 直达 v5）、write_blocks + 字面 SQL 造数、
零网络、零真实库根、零凭证、零授权调用。

验收口径（简报「验收」= V29 后端半边）：

- 三 capture fixture（纯 manual 字幕 / ASR+OCR 混合 / 无字幕 needs_file）：
  content_sources / timecode_profile / makeup_status 三套断言；
- approximate 措辞含「近似」字样测试锁（措辞铁律：大段切分的 coarse
  粒度绝不展示成真实句级时间码）；
- 重转写隔离：``write_blocks(origins={'asr'})`` 后 content_sources 显示
  OCR 行保留（消费 T07 既有语义，不算新实现）；
- 全部函数只读：零网络/零子进程/零模型调用（monkeypatch 探针——
  subprocess/socket 全部布爆，五个入口跑完不触雷）；
- 旧 capture 显式传参照常工作（各函数不隐式取最新）。
"""

from __future__ import annotations

import socket
import sqlite3
import subprocess
from pathlib import Path

import pytest

from siftark.catalog import init_db
from siftark.contracts import ContentBlock
from siftark.service.indexing import write_blocks
from siftark.service.video import save_watch_position
from siftark.service.video_experience import (
    content_sources,
    makeup_status,
    playback_check,
    timecode_profile,
    vision_summary,
)

# ---------------------------------------------------------------------------
# 造数
# ---------------------------------------------------------------------------


@pytest.fixture
def conn(tmp_path: Path):
    c = init_db(tmp_path / "catalog.sqlite")
    yield c
    c.close()


def seed_resource(
    conn: sqlite3.Connection,
    rid: str,
    *,
    platform: str = "youtube",
    content_type: str = "video",
) -> None:
    conn.execute("BEGIN")
    conn.execute(
        "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type)"
        " VALUES (?, ?, ?, NULL, ?)",
        (rid, platform, f"native-{rid}", content_type),
    )
    conn.commit()


def seed_capture(
    conn: sqlite3.Connection,
    cid: str,
    rid: str,
    *,
    captured_at: str = "2026-10-06T00:00:00.000Z",
    missing: str = "[]",
) -> None:
    conn.execute("BEGIN")
    conn.execute(
        "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at,"
        " access_state, coverage_mode, dir, missing)"
        " VALUES (?, ?, ?, ?, 'public', 'full_text', ?, ?)",
        (cid, rid, f"https://example.com/{rid}", captured_at, f"objects/{rid}/{cid}", missing),
    )
    conn.commit()


def seed_job(
    conn: sqlite3.Connection,
    rid: str,
    *,
    kind: str = "capture",
    state: str = "completed",
    last_error: str | None = None,
) -> None:
    conn.execute("BEGIN")
    conn.execute(
        "INSERT INTO jobs (job_id, resource_id, kind, state, permissions, last_error)"
        " VALUES (?, ?, ?, ?, '{}', ?)",
        (f"job-{rid}-{kind}-{state}-{last_error}", rid, kind, state, last_error),
    )
    conn.commit()


def seed_frame_artifacts(conn: sqlite3.Connection, cid: str, n: int) -> None:
    conn.execute("BEGIN")
    for i in range(n):
        conn.execute(
            "INSERT INTO artifacts (artifact_id, capture_id, kind, path, mime)"
            " VALUES (?, ?, 'frame', ?, 'image/jpeg')",
            (f"art-frame-{cid}-{i}", cid, f"captures/{cid}/screenshots/frame-{i}.jpg"),
        )
    conn.commit()


def seed_media_artifact(
    conn: sqlite3.Connection, cid: str, aid: str, *, kind: str = "video"
) -> None:
    conn.execute("BEGIN")
    conn.execute(
        "INSERT INTO artifacts (artifact_id, capture_id, kind, path, mime)"
        " VALUES (?, ?, ?, ?, 'video/mp4')",
        (aid, cid, kind, f"captures/{cid}/kept.mp4"),
    )
    conn.commit()


def blk(
    text: str,
    ord_: int,
    *,
    origin: str,
    start_ms: int | None = None,
    end_ms: int | None = None,
    meta: dict | None = None,
    kind: str = "timeline_event",
) -> ContentBlock:
    return ContentBlock(
        text=text,
        kind=kind,
        origin=origin,
        ord=ord_,
        start_ms=start_ms,
        end_ms=end_ms,
        meta=meta or {},
    )


def write(conn: sqlite3.Connection, cid: str, blocks: list[ContentBlock], **kwargs) -> None:
    """write_blocks 只写不 commit（事务边界归调用方）——fixture 里即写即收。"""
    write_blocks(conn, cid, blocks, **kwargs)
    conn.commit()


@pytest.fixture
def three_captures(conn: sqlite3.Connection):
    """三 capture：纯 manual 字幕（r1/c1）/ ASR+OCR 混合（r2/c2，含旧版
    c2-old）/ 无字幕 needs_file（r3/c3）。"""
    # r1：纯人工字幕，3 块全部 exact
    seed_resource(conn, "r1")
    seed_capture(conn, "c1", "r1")
    write(
        conn,
        "c1",
        [
            blk("字幕第一句", 0, origin="manual_subtitle", start_ms=0, end_ms=4000,
                meta={"timecode_precision": "exact"}),
            blk("字幕第二句", 1, origin="manual_subtitle", start_ms=4000, end_ms=9000,
                meta={"timecode_precision": "exact"}),
            blk("字幕第三句", 2, origin="manual_subtitle", start_ms=9000, end_ms=15000,
                meta={"timecode_precision": "exact"}),
        ],
    )
    seed_job(conn, "r1", kind="capture", state="completed")

    # r2：ASR（近似 2 块 + 无 meta 键 1 块）+ OCR 2 块 + source 标题 1 块；
    # 视觉 job 完成 + 3 帧 artifacts（OCR 行 2 → partial=True）+ 已结算视频
    seed_resource(conn, "r2")
    seed_capture(conn, "c2", "r2", captured_at="2026-10-06T02:00:00.000Z")
    write(
        conn,
        "c2",
        [
            blk("标题：示例视频", 0, origin="source", kind="heading"),
            blk("转写近似段一", 1, origin="asr", start_ms=0, end_ms=120000,
                meta={"timecode_precision": "approximate"}),
            blk("转写近似段二", 2, origin="asr", start_ms=120000, end_ms=240000,
                meta={"timecode_precision": "approximate"}),
            blk("转写无 meta 键段", 3, origin="asr", start_ms=240000, end_ms=300000),
            blk("帧文字 0:00", 1_000_000, origin="ocr", start_ms=0, end_ms=0),
            blk("帧文字 4:10", 1_000_001, origin="ocr", start_ms=250000, end_ms=250000),
        ],
    )
    seed_job(conn, "r2", kind="vision", state="completed")
    seed_frame_artifacts(conn, "c2", 3)
    seed_media_artifact(conn, "c2", "art-media-c2", kind="video")
    # r2 的旧 capture（重抓前版本）：自带字幕块 + 老媒体，验证显式定位
    seed_capture(conn, "c2-old", "r2", captured_at="2026-10-05T00:00:00.000Z")
    write(
        conn,
        "c2-old",
        [
            blk("旧版字幕句", 0, origin="manual_subtitle", start_ms=0, end_ms=5000,
                meta={"timecode_precision": "exact"}),
        ],
    )
    seed_media_artifact(conn, "c2-old", "art-media-c2-old", kind="audio")

    # r3：无字幕 needs_file（YouTube 无字幕停深读门后的落点形态）
    seed_resource(conn, "r3", platform="youtube")
    seed_capture(conn, "c3", "r3", missing='["media_file", "transcript"]')
    write(
        conn,
        "c3",
        [blk("视频描述（来源正文）", 0, origin="source", kind="paragraph")],
    )
    seed_job(conn, "r3", kind="capture", state="needs_file", last_error="needs_file")
    seed_job(conn, "r3", kind="vision", state="needs_file", last_error="needs_file")
    return conn


# ---------------------------------------------------------------------------
# 1. 来源构成
# ---------------------------------------------------------------------------


class TestContentSources:
    def test_manual_subtitle_only(self, three_captures):
        got = content_sources(three_captures, "c1")
        assert got.total_blocks == 3
        assert got.counts["manual_subtitle"] == 3
        assert got.counts["ai_subtitle"] == 0
        assert got.counts["asr"] == 0
        assert got.counts["ocr"] == 0
        assert got.counts["source"] == 0
        assert got.has_subtitle is True
        assert got.has_asr is False
        assert got.has_ocr is False
        assert got.dominant == "manual_subtitle"

    def test_mixed_legacy_origins_count_every_source_block(self, conn):
        seed_resource(conn, "r-mixed")
        seed_capture(conn, "c-mixed", "r-mixed")
        origins = (None, None, "", "source", "asr", "asr")
        conn.executemany(
            "INSERT INTO documents (doc_id, capture_id, ord, text, origin) VALUES (?, ?, ?, ?, ?)",
            [(f"doc-{i}", "c-mixed", i, "示例块", origin) for i, origin in enumerate(origins)],
        )
        report = content_sources(conn, "c-mixed")
        assert report.counts["source"] == 4
        assert report.counts["asr"] == 2
        assert report.total_blocks == 6
        assert report.dominant == "source"

    def test_asr_ocr_mixed(self, three_captures):
        got = content_sources(three_captures, "c2")
        assert got.counts["asr"] == 3
        assert got.counts["ocr"] == 2
        assert got.counts["source"] == 1
        assert got.has_subtitle is False
        assert got.has_asr is True
        assert got.has_ocr is True
        assert got.dominant == "asr"

    def test_no_subtitle_needs_file(self, three_captures):
        got = content_sources(three_captures, "c3")
        assert got.has_subtitle is False
        assert got.has_asr is False
        assert got.has_ocr is False
        assert got.dominant == "source"

    def test_extra_origin_observed_not_dropped(self, conn):
        seed_resource(conn, "rx")
        seed_capture(conn, "cx", "rx")
        write(conn, "cx", [blk("用户改名", 0, origin="user_title", kind="paragraph")])
        got = content_sources(conn, "cx")
        assert got.counts["user_title"] == 1  # 六键之外的观察值按序追加
        assert got.total_blocks == 1
        assert got.dominant == "user_title"

    def test_unknown_capture_lookuperror_prefix_sanitized(self, three_captures):
        with pytest.raises(LookupError) as excinfo:
            content_sources(three_captures, "cap-does-not-exist-1234567890")
        # 脱敏：只展示前 8 位，不回显完整 id
        assert "cap-does" in str(excinfo.value)
        assert "cap-does-not-exist-1234567890" not in str(excinfo.value)

    def test_retranscribe_isolation_keeps_ocr(self, three_captures):
        """重转写隔离（消费 T07 既有语义）：origins={'asr'} 后 OCR 行保留。"""
        write(
            three_captures,
            "c2",
            [
                blk("转写近似段一（v2）", 1, origin="asr", start_ms=0, end_ms=120000,
                    meta={"timecode_precision": "approximate"}),
                blk("转写近似段二（v2）", 2, origin="asr", start_ms=120000, end_ms=240000,
                    meta={"timecode_precision": "approximate"}),
            ],
            origins={"asr"},
        )
        got = content_sources(three_captures, "c2")
        assert got.counts["ocr"] == 2  # OCR 行未被重转写清除
        assert got.counts["source"] == 1  # 来源行同样保留
        assert got.counts["asr"] == 2  # ASR 行被替换为本轮 2 块
        assert got.has_ocr is True
        assert got.dominant == "asr"


# ---------------------------------------------------------------------------
# 2. 时间码精度画像
# ---------------------------------------------------------------------------


class TestTimecodeProfile:
    def test_all_exact(self, three_captures):
        got = timecode_profile(three_captures, "c1")
        assert got.total_timecoded == 3
        assert got.counts == {"exact": 3, "approximate": 0, "unknown": 0, "missing": 0}
        assert got.label is not None
        assert got.label.startswith("精确")
        assert "近似" not in got.label

    def test_approximate_wording_lock(self, three_captures):
        """措辞铁律测试锁：approximate 必须明示「近似」，绝不冒充真实句级时间码。"""
        got = timecode_profile(three_captures, "c2")
        assert got.counts["approximate"] == 2
        # missing = 有时间码但 meta 无 precision 键：asr 1 块 + ocr 2 块
        assert got.counts["missing"] == 3
        assert got.total_timecoded == 5  # asr 3 + ocr 2（source 标题无时间码不计）
        assert got.label == "含近似定位（分句近似，非逐句真实时间码）"
        assert "近似" in got.label

    def test_no_timecoded_blocks_label_none(self, three_captures):
        got = timecode_profile(three_captures, "c3")
        assert got.total_timecoded == 0
        assert got.counts == {"exact": 0, "approximate": 0, "unknown": 0, "missing": 0}
        assert got.label is None

    def test_wordlist_outside_value_goes_unknown(self, conn):
        seed_resource(conn, "ry")
        seed_capture(conn, "cy", "ry")
        write(
            conn,
            "cy",
            [blk("脏值块", 0, origin="asr", start_ms=0, end_ms=1000,
                 meta={"timecode_precision": "somehow-bogus"})],
        )
        got = timecode_profile(conn, "cy")
        assert got.counts["unknown"] == 1  # 词表外值不猜 exact
        assert got.counts["exact"] == 0

    def test_unknown_capture_lookuperror(self, three_captures):
        with pytest.raises(LookupError):
            timecode_profile(three_captures, "no-such-capture")


# ---------------------------------------------------------------------------
# 3. 补件状态
# ---------------------------------------------------------------------------


class TestMakeupStatus:
    def test_subtitle_present_no_reasons(self, three_captures):
        got = makeup_status(three_captures, "r1")
        assert got.reasons == ()
        assert got.suggestions == ()
        assert got.can_makeup_locally is True
        assert got.latest_capture_id == "c1"

    def test_needs_file_capture_reasons(self, three_captures):
        got = makeup_status(three_captures, "r3")
        codes = [r.code for r in got.reasons]
        # 任务态（needs_file）→ missing 标记（media_missing + transcript→
        # no_subtitle）→ 来源构成（no_subtitle 已在，去重保留首条）
        assert codes == ["needs_file", "media_missing", "no_subtitle"]
        assert got.can_makeup_locally is True  # youtube ∈ PLATFORMS：import 路线可用
        assert len(got.suggestions) == 3
        assert "本地补件" in got.suggestions[0]
        assert any("重新获取媒体" in s for s in got.suggestions)
        # detail 脱敏：只含状态/类别/origin 词，不含正文
        for reason in got.reasons:
            assert "视频描述" not in reason.detail

    def test_rate_limited_job(self, three_captures):
        seed_job(three_captures, "r3", kind="capture", state="retryable_failure",
                 last_error="rate_limited")
        got = makeup_status(three_captures, "r3")
        codes = [r.code for r in got.reasons]
        assert "rate_limited" in codes
        assert any("稍后重试" in s for s in got.suggestions)

    def test_needs_login_state(self, three_captures):
        seed_job(three_captures, "r3", kind="capture", state="needs_login",
                 last_error="needs_login")
        got = makeup_status(three_captures, "r3")
        assert "needs_login" in [r.code for r in got.reasons]

    def test_unknown_category_honest(self, three_captures):
        seed_job(three_captures, "r3", kind="vision", state="retryable_failure",
                 last_error="network_error")
        got = makeup_status(three_captures, "r3")
        unknown = [r for r in got.reasons if r.code == "unknown"]
        assert len(unknown) == 1
        assert "network_error" in unknown[0].detail  # 词表外类别如实携带，不编造

    def test_asr_ocr_resource_no_reasons(self, three_captures):
        got = makeup_status(three_captures, "r2")
        assert got.reasons == ()  # 有转写+OCR 内容，job 全部 completed：无事可补

    def test_article_resource_no_subtitle_not_fabricated(self, conn):
        seed_resource(conn, "r-art", platform="web", content_type="article")
        seed_capture(conn, "c-art", "r-art")
        write(conn, "c-art", [blk("正文段", 0, origin="source", kind="paragraph")])
        seed_job(conn, "r-art", kind="capture", state="completed")
        got = makeup_status(conn, "r-art")
        assert got.reasons == ()  # 文章无字幕概念，不虚构 no_subtitle

    def test_video_resource_empty_set_reports_no_subtitle(self, conn):
        seed_resource(conn, "r-empty")
        seed_capture(conn, "c-empty", "r-empty")
        seed_job(conn, "r-empty", kind="capture", state="completed")
        got = makeup_status(conn, "r-empty")
        codes = [r.code for r in got.reasons]
        assert codes == ["no_subtitle"]
        assert "无内容块" in got.reasons[0].detail

    def test_duplicate_marker_job_not_a_reason(self, three_captures):
        seed_job(three_captures, "r1", kind="capture", state="completed",
                 last_error="duplicate")
        got = makeup_status(three_captures, "r1")
        assert got.reasons == ()  # duplicate 标记行不产出原因

    def test_unknown_resource_lookuperror(self, three_captures):
        with pytest.raises(LookupError) as excinfo:
            makeup_status(three_captures, "res-does-not-exist-9999")
        assert "res-does" in str(excinfo.value)


# ---------------------------------------------------------------------------
# 4. 视觉抽样概览
# ---------------------------------------------------------------------------


class TestVisionSummary:
    def test_none_without_vision_traces(self, three_captures):
        assert vision_summary(three_captures, "r1") is None

    def test_frames_coverage_partial(self, three_captures):
        got = vision_summary(three_captures, "r2")
        assert got is not None
        assert got.frames == 3
        assert got.frames_note is None  # 3 ≤ 60：不变量成立无异常注记
        # OCR 行时间码 min=0、max=250000 → "0:00 至 4:10"（抽样口径标注）
        assert got.coverage is not None
        assert got.coverage.startswith("0:00 至 4:10")
        assert "抽样" in got.coverage
        assert "非逐帧" in got.coverage
        assert got.partial is True  # 3 帧 > 2 OCR 行：有帧无 OCR 文本
        assert got.partial_note is not None
        assert got.partial_note.startswith("1 帧无 OCR 文本行")
        assert got.retranscribe_safe is True
        assert "重转写" in got.retranscribe_note
        assert got.job_states == ("completed",)

    def test_partial_false_when_all_frames_ocr(self, conn):
        seed_resource(conn, "r-full")
        seed_capture(conn, "c-full", "r-full")
        write(
            conn,
            "c-full",
            [
                blk("帧文字 A", 1_000_000, origin="ocr", start_ms=0, end_ms=0),
                blk("帧文字 B", 1_000_001, origin="ocr", start_ms=60000, end_ms=60000),
            ],
        )
        seed_frame_artifacts(conn, "c-full", 2)
        got = vision_summary(conn, "r-full")
        assert got is not None
        assert got.partial is False
        assert got.partial_note is None

    def test_frames_over_cap_marks_anomaly(self, conn):
        seed_resource(conn, "r-over")
        seed_capture(conn, "c-over", "r-over")
        seed_frame_artifacts(conn, "c-over", 61)  # 超管道硬上限 60：数据异常
        got = vision_summary(conn, "r-over")
        assert got is not None
        assert got.frames == 61
        assert got.frames_note is not None
        assert "异常" in got.frames_note

    def test_needs_file_vision_job_only(self, three_captures):
        got = vision_summary(three_captures, "r3")
        assert got is not None  # 有 vision job 即返回（无帧无 OCR 如实带 None）
        assert got.frames == 0
        assert got.coverage is None
        assert got.partial is None
        assert got.job_states == ("needs_file",)

    def test_unknown_resource_lookuperror(self, three_captures):
        with pytest.raises(LookupError):
            vision_summary(three_captures, "res-none-42")


# ---------------------------------------------------------------------------
# 5. 播放定位核查
# ---------------------------------------------------------------------------


class TestPlaybackCheck:
    def test_full_check(self, three_captures):
        got = playback_check(three_captures, "r2")
        assert got.capture_id == "c2"  # 默认最新 capture
        assert got.has_media is True
        assert got.media_kinds == ("video",)
        assert got.media_artifacts_n == 1
        assert got.duration_ms == 300000  # documents max(end_ms)
        assert got.watch_position is None
        assert got.seek_supported is True

    def test_watch_position_reuse(self, three_captures):
        save_watch_position(three_captures, "c2", "art-media-c2", 150000)
        got = playback_check(three_captures, "r2")
        assert got.watch_position is not None
        assert got.watch_position.ms == 150000
        assert got.watch_position.needs_reposition is False

    def test_no_timecodes_no_duration_no_seek(self, three_captures):
        got = playback_check(three_captures, "r3")
        assert got.has_media is False
        assert got.duration_ms is None  # 无时间码块 → 无有效时长
        assert got.seek_supported is False
        assert got.watch_position is None

    def test_explicit_old_capture_not_latest(self, three_captures):
        got = playback_check(three_captures, "r2", capture_id="c2-old")
        assert got.capture_id == "c2-old"
        assert got.media_kinds == ("audio",)  # 旧 capture 自己的媒体，不取最新
        assert got.duration_ms == 5000
        assert got.seek_supported is True

    def test_capture_of_other_resource_rejected(self, three_captures):
        with pytest.raises(LookupError):
            playback_check(three_captures, "r1", capture_id="c3")

    def test_resource_without_capture(self, conn):
        seed_resource(conn, "r-bare")
        with pytest.raises(LookupError):
            playback_check(conn, "r-bare")

    def test_unknown_resource(self, three_captures):
        with pytest.raises(LookupError):
            playback_check(three_captures, "res-absent-7")


# ---------------------------------------------------------------------------
# 6. 只读探针：零网络 / 零子进程 / 零模型调用
# ---------------------------------------------------------------------------


class TestReadOnlyProbes:
    def test_all_entries_no_network_no_subprocess(self, three_captures, monkeypatch):
        def boom(*args, **kwargs):  # pragma: no cover - 触雷即失败
            raise AssertionError("video_experience 不得触碰网络/子进程")

        monkeypatch.setattr(subprocess, "run", boom)
        monkeypatch.setattr(subprocess, "Popen", boom)
        monkeypatch.setattr(subprocess, "check_output", boom)
        monkeypatch.setattr(socket, "create_connection", boom)
        monkeypatch.setattr(socket.socket, "connect", boom)

        # 五个入口在布爆环境下全部照常返回（纯读库/纯计算）
        assert content_sources(three_captures, "c2").has_ocr is True
        assert timecode_profile(three_captures, "c2").label is not None
        assert makeup_status(three_captures, "r3").reasons
        assert vision_summary(three_captures, "r2").frames == 3
        assert playback_check(three_captures, "r2").has_media is True

    def test_module_makes_no_write_statements(self, three_captures):
        """模块自身零写库：经只读代理连接运行五个入口——任何写动词语句
        （INSERT/UPDATE/DELETE/BEGIN/REPLACE）都会让断言失败（fixture 造数
        在探针挂载前已完成）。"""

        class _ReadOnlyConn:
            """委托代理：只拦 execute 的语句动词，其余属性透传。"""

            def __init__(self, inner: sqlite3.Connection) -> None:
                self._inner = inner

            def execute(self, sql: str, *args):  # noqa: ANN001
                head = sql.lstrip().split(None, 1)[0].upper()
                assert head not in {
                    "INSERT", "UPDATE", "DELETE", "BEGIN", "REPLACE",
                }, f"video_experience 只读，出现写语句: {head}"
                return self._inner.execute(sql, *args)

            def __getattr__(self, name):  # noqa: ANN001
                return getattr(self._inner, name)

        guarded_conn = _ReadOnlyConn(three_captures)
        content_sources(guarded_conn, "c1")
        timecode_profile(guarded_conn, "c1")
        makeup_status(guarded_conn, "r1")
        vision_summary(guarded_conn, "r1")
        playback_check(guarded_conn, "r1")
