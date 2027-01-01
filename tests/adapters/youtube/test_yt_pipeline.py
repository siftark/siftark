"""capture_youtube_video 端到端单测：tmp_path 假库根 + FakeRunner（零网络零 yt-dlp）。

任务卡三类离线 fixture 全覆盖：

1. **带字幕**：manual zh-Hans 轨全链 → completed / platform_subtitle /
   documents 带时间码 / FTS 检索命中；
2. **无字幕**：零轨 → awaiting_deep_read（零下载零转写，含 grep 程序化证据）；
3. **不可用**：私有/删除/年龄墙/区域/超时 → 状态与类别如实落点 +
   旧内容零触碰。

另补：播放列表 needs_client、直播 unavailable、json3 轨、完整性
subtitle_sparse、幂等重入、半成品纪律、平台守卫。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import siftark.adapters.youtube as yt_pkg
from siftark.adapters.youtube.pipeline import (
    PLAYLIST_NEEDS_VIDEO_ACTION,
    capture_youtube_video,
)
from siftark.adapters.youtube.runner import YtDlpCallError
from siftark.identity.types import CanonicalIdentity, UrlIdentity
from siftark.jobs import IllegalTransition, JobState
from siftark.objects.manifest import validate_manifest
from siftark.search.keyword import search_keyword

VIDEO_ID = "dQw4w9WgXcQ"
WATCH_URL = f"https://www.youtube.com/watch?v={VIDEO_ID}"
YT_SUBMITTED_URL = f"https://youtu.be/{VIDEO_ID}?t=42"

_COUNT_SQL: dict[str, str] = {
    "resources": "SELECT COUNT(*) AS n FROM resources",
    "captures": "SELECT COUNT(*) AS n FROM captures",
    "artifacts": "SELECT COUNT(*) AS n FROM artifacts",
    "documents": "SELECT COUNT(*) AS n FROM documents",
    "jobs": "SELECT COUNT(*) AS n FROM jobs",
}


def _count(conn, table: str) -> int:
    # 表名是结构标识不能绑定参数：只查上面的字面 SQL 白名单
    sql = _COUNT_SQL.get(table)
    if sql is None:
        raise ValueError(f"unknown table: {table!r}")
    return int(conn.execute(sql).fetchone()["n"])


def _job(conn, job_id: str):
    return conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()


def _capture(conn, capture_id: str):
    return conn.execute("SELECT * FROM captures WHERE capture_id=?", (capture_id,)).fetchone()


def _artifact_names(conn, capture_id: str) -> set[str]:
    return {
        row["path"].rsplit("/", 1)[-1]
        for row in conn.execute(
            "SELECT path FROM artifacts WHERE capture_id=?", (capture_id,)
        )
    }


def _manifest(tmp_path: Path, db, capture_id: str) -> dict:
    """captures.dir（objects/<rid>/captures/<cid>）→ resource 级 manifest。"""
    conn, _ = db
    row = conn.execute("SELECT dir FROM captures WHERE capture_id=?", (capture_id,)).fetchone()
    rid = row["dir"].split("/")[1]
    return json.loads(
        (tmp_path / "objects" / rid / "manifest.json").read_text(encoding="utf-8")
    )


# ---------------------------------------------------------------------------
# 类别 1：带字幕（manual zh-Hans）全链 completed
# ---------------------------------------------------------------------------


class TestWithSubtitleFullChain:
    def test_completed_with_platform_subtitle(
        self, db, tmp_path, fake_runner, run_capture, submit_yt, load_fixture_text
    ):
        result = submit_yt()
        conn, queue = db
        runner = fake_runner()  # dump_manual：zh-Hans 人工轨 + en 人工轨 + auto 轨
        outcome = run_capture(result, runner=runner)
        rid, cid = result.resource_id, outcome.capture_id

        assert outcome.state is JobState.COMPLETED
        assert outcome.coverage_mode == "platform_subtitle"
        assert outcome.error_category is None

        # 探测 URL 用视频号重建的规范 watch 页；zh-Hans 人工轨 → auto=False
        assert runner.dump_calls[0]["url"] == WATCH_URL
        assert runner.download_calls[0]["lang"] == "zh-Hans"
        assert runner.download_calls[0]["auto"] is False

        # manifest：schema 校验过 + provenance 编码字幕属性 + coverage 完整
        manifest = _manifest(tmp_path, db, cid)
        validate_manifest(manifest)
        assert manifest["provenance"] == {
            "adapter": "youtube",
            "adapter_revision": "yt-dlp 2026.07.04",
            "method": "platform_subtitle_manual",
        }
        assert manifest["coverage"] == {
            "mode": "platform_subtitle",
            "complete": True,
            "missing": [],
        }
        assert manifest["content_type"] == "video"
        assert manifest["canonical_identity"] == {
            "platform": "youtube",
            "native_id": VIDEO_ID,
            "part_id": None,
        }
        assert manifest["access_state"] == "public"  # 零凭证适配器
        assert manifest["published_at"] is None  # upload_date 无时区，不虚构
        assert [a["kind"] for a in manifest["artifacts"]] == [
            "subtitle_raw",
            "transcript_readable",
            "video_metadata",
        ]

        # catalog 三表 + resources 回填
        assert _count(conn, "captures") == 1
        cap = _capture(conn, cid)
        assert cap["coverage_mode"] == "platform_subtitle"
        assert cap["coverage_complete"] == 1
        assert cap["adapter"] == "youtube"
        assert cap["adapter_revision"] == "yt-dlp 2026.07.04"
        assert cap["access_state"] == "public"
        assert cap["dir"] == f"objects/{rid}/captures/{cid}"
        assert cap["resolved_page_url"] == WATCH_URL
        assert _artifact_names(conn, cid) == {
            "subtitle.raw.vtt",
            "transcript.readable.md",
            "video-metadata.json",
        }
        res = conn.execute("SELECT * FROM resources WHERE resource_id=?", (rid,)).fetchone()
        assert res["title"] == "本地优先收藏库设计谈（YouTube 期）"
        assert res["author"] == "示例科技频道"
        assert res["content_type"] == "video"

        # documents：字幕 cue 落检索单元，带精确时间码（引文定位口径）；
        # R03-T16：origin 按字幕属性写入（此样本为 AI 轨）
        docs = conn.execute(
            "SELECT ord, start_ms, end_ms, text, origin, meta FROM documents "
            "WHERE capture_id=? ORDER BY ord",
            (cid,),
        ).fetchall()
        assert [d["ord"] for d in docs] == [0, 1, 2, 3]
        assert docs[0]["start_ms"] == 5000 and docs[0]["end_ms"] == 9200
        assert docs[2]["text"].endswith("独有词玄圃芝田在这里。")
        assert all(d["origin"] == "manual_subtitle" for d in docs)  # 样本为 manual 轨
        meta_prec = {json.loads(d["meta"])["timecode_precision"] for d in docs}
        assert meta_prec == {"exact"}  # R03-T22：平台字幕 cue=真实时间码

        # 落盘产物：原文逐字 + 可读版 [mm:ss] 与属性标注
        capture_dir = tmp_path / "objects" / rid / "captures" / cid
        raw = (capture_dir / "subtitle.raw.vtt").read_text(encoding="utf-8")
        assert raw == load_fixture_text("subtitle_sample.vtt")
        readable = (capture_dir / "transcript.readable.md").read_text(encoding="utf-8")
        assert "人工上传字幕（manual）" in readable
        assert "[00:05] 大家好，今天聊聊本地优先的收藏库。" in readable

        # job 终态
        job = queue.get(result.job_id)
        assert job.state is JobState.COMPLETED
        assert job.capture_id == cid

    def test_subtitle_documents_searchable(self, db, fake_runner, run_capture, submit_yt):
        """带字幕 fixture 验收：cue 文本进 FTS，独有词可检索命中（时间码随行）。"""
        result = submit_yt()
        conn, _ = db
        outcome = run_capture(result, runner=fake_runner())
        assert outcome.state is JobState.COMPLETED
        hits = search_keyword(conn, "玄圃芝田")
        assert hits.hits
        hit = next(h for h in hits.hits if h.doc_id is not None)
        row = conn.execute(
            "SELECT start_ms, end_ms FROM documents WHERE doc_id=?", (hit.doc_id,)
        ).fetchone()
        assert row["start_ms"] == 16000 and row["end_ms"] == 21480

    def test_json3_track_full_chain(self, db, tmp_path, fake_runner, run_capture, submit_yt):
        """json3 产物（auto 轨形态）：mime/artifact 名/documents 都按 json3 落。"""
        result = submit_yt()
        conn, _ = db
        runner = fake_runner(subtitle_name="subtitle_sample.json3")
        # dump_manual 的 zh-Hans 人工轨 + json3 产物（格式由产物内容判型）
        outcome = run_capture(result, runner=runner)
        assert outcome.state is JobState.COMPLETED
        assert _artifact_names(conn, outcome.capture_id) == {
            "subtitle.raw.json3",
            "transcript.readable.md",
            "video-metadata.json",
        }
        docs = conn.execute(
            "SELECT start_ms, end_ms, text FROM documents WHERE capture_id=? ORDER BY ord",
            (outcome.capture_id,),
        ).fetchall()
        assert docs[0]["start_ms"] == 1000 and docs[0]["end_ms"] == 3400
        assert docs[0]["text"] == "hello world"

    def test_auto_track_method_encoding(self, db, tmp_path, run_capture, submit_yt, fake_runner):
        """无人工轨、auto zh 原生轨：method=platform_subtitle_auto + write-auto-subs。"""
        result = submit_yt()
        meta = {"id": VIDEO_ID, "subtitles": {}, "automatic_captions": {"zh": [{"ext": "json3"}]}}
        runner = fake_runner(meta=meta, subtitle_name="subtitle_sample.json3")
        outcome = run_capture(result, runner=runner)
        assert outcome.state is JobState.COMPLETED
        assert runner.download_calls[0]["lang"] == "zh"
        assert runner.download_calls[0]["auto"] is True
        manifest = _manifest(tmp_path, db, outcome.capture_id)
        assert manifest["provenance"]["method"] == "platform_subtitle_auto"

    def test_sparse_subtitle_lands_honest_missing(
        self, db, tmp_path, run_capture, submit_yt, fake_runner
    ):
        """覆盖比例 <0.5（错集形态）：coverage_complete=0 + missing=subtitle_sparse，
        job 仍 completed（内容已取得；完整性是质量标注不是失败）。"""
        result = submit_yt()
        sparse_vtt = (
            "WEBVTT\n\n00:00:05.000 --> 00:00:09.200\n唯一一条 cue，覆盖远小于时长。\n"
        )
        runner = fake_runner(subtitle_text=sparse_vtt)
        outcome = run_capture(result, runner=runner)
        assert outcome.state is JobState.COMPLETED
        conn, _ = db
        cap = _capture(conn, outcome.capture_id)
        assert cap["coverage_complete"] == 0
        assert json.loads(cap["missing"]) == ["subtitle_sparse"]
        manifest = _manifest(tmp_path, db, outcome.capture_id)
        assert manifest["coverage"]["complete"] is False
        assert manifest["coverage"]["missing"] == ["subtitle_sparse"]

    def test_language_priority_zh_over_en_manual(
        self, db, run_capture, submit_yt, fake_runner
    ):
        """语言优先 zh>en：en 人工轨在场仍选 zh 的 auto 轨。"""
        result = submit_yt()
        meta = {
            "id": VIDEO_ID,
            "subtitles": {"en": [{"ext": "vtt"}]},
            "automatic_captions": {"zh": [{"ext": "json3"}]},
        }
        runner = fake_runner(meta=meta, subtitle_name="subtitle_sample.json3")
        run_capture(result, runner=runner)
        assert runner.download_calls[0]["lang"] == "zh"
        assert runner.download_calls[0]["auto"] is True


# ---------------------------------------------------------------------------
# 类别 2：无字幕 → awaiting_deep_read（零下载零转写）
# ---------------------------------------------------------------------------


class TestNoSubtitleAwaitingDeepRead:
    def test_metadata_only_package(self, db, tmp_path, fake_runner, run_capture, submit_yt):
        result = submit_yt()
        conn, queue = db
        runner = fake_runner(meta_fixture="dump_no_subs.json")
        outcome = run_capture(result, runner=runner)
        rid = result.resource_id

        assert outcome.state is JobState.AWAITING_DEEP_READ
        assert outcome.coverage_mode == "metadata_only"
        assert outcome.capture_id is not None

        # 零下载零转写断言：探测成功但无轨 → 只有 1 次探测调用，零字幕下载
        assert len(runner.dump_calls) == 1
        assert runner.download_calls == []

        # 资料包：只有 resource 级 manifest（metadata_only，零 artifact）
        manifest = _manifest(tmp_path, db, outcome.capture_id)
        validate_manifest(manifest)
        assert manifest["coverage"] == {
            "mode": "metadata_only",
            "complete": False,
            "missing": ["subtitle"],
        }
        assert [a["kind"] for a in manifest["artifacts"]] == ["video_metadata"]

        # catalog：captures 行登记 + resources 回填 + 仅 video_metadata artifact、零 documents 行
        assert _count(conn, "captures") == 1
        assert _count(conn, "artifacts") == 1
        assert _count(conn, "documents") == 0
        cap = _capture(conn, outcome.capture_id)
        assert cap["coverage_mode"] == "metadata_only"
        assert cap["coverage_complete"] == 0
        assert json.loads(cap["missing"]) == ["subtitle"]
        res = conn.execute("SELECT * FROM resources WHERE resource_id=?", (rid,)).fetchone()
        assert res["title"] == "无字幕的野外录音素材" and res["content_type"] == "video"

        # job 停在 awaiting_deep_read（无 last_error——这不是失败）
        job = queue.get(result.job_id)
        assert job.state is JobState.AWAITING_DEEP_READ
        assert job.last_error is None
        assert job.capture_id == outcome.capture_id

    def test_youtube_package_has_zero_deep_read_call_paths(self):
        """铁律 1 程序化证据：youtube 适配包源码零语音转写调用引用（grep 断言）。"""
        pkg_dir = Path(yt_pkg.__file__).parent
        sources = sorted(pkg_dir.glob("*.py"))
        assert len(sources) >= 4  # __init__/runner/extract/subtitles/pipeline
        for source in sources:
            text = source.read_text(encoding="utf-8").casefold()
            assert "asr" not in text, f"{source.name} 含语音识别调用引用（铁律 1 违规）"
            assert "transcription" not in text, f"{source.name} 含转写调用引用（铁律 1 违规）"

    def test_pipeline_has_no_media_download_path(self):
        """未授权不下载媒体：包内没有媒体/音频下载调用（字幕文件除外）。"""
        pkg_dir = Path(yt_pkg.__file__).parent
        pipeline_src = (pkg_dir / "pipeline.py").read_text(encoding="utf-8")
        assert "download_audio" not in pipeline_src
        assert "bestaudio" not in pipeline_src
        assert "ensure_audio_media" not in pipeline_src


# ---------------------------------------------------------------------------
# 类别 3：不可用（私有/删除/年龄墙/区域）+ 网络超时
# ---------------------------------------------------------------------------


class TestUnavailableAndFailures:
    @pytest.mark.parametrize(
        ("reason", "state", "last_error"),
        [
            ("private_video", JobState.UNAVAILABLE, "upstream_gone"),
            ("video_removed", JobState.UNAVAILABLE, "upstream_gone"),
            ("age_restricted", JobState.UNAVAILABLE, "policy_refused"),
            ("geo_blocked", JobState.UNAVAILABLE, "cdn_refused"),
            ("network_error", JobState.RETRYABLE_FAILURE, "network_error"),
            ("rate_limited", JobState.RETRYABLE_FAILURE, "rate_limited"),
            ("ytdlp_failed", JobState.RETRYABLE_FAILURE, "internal_error"),
            ("ytdlp_missing", JobState.UNAVAILABLE, "ytdlp_missing"),
            ("bot_check", JobState.NEEDS_CLIENT, "needs_client"),
            ("ytdlp_env_broken", JobState.UNAVAILABLE, "internal_error"),
        ],
    )
    def test_probe_failure_landings(
        self, db, run_capture, submit_yt, fake_runner, reason, state, last_error
    ):
        """失败如实分类：私有/删除/区域/年龄墙 → unavailable（类别各有语义）；
        网络/频控 → 自动重试类别；环境缺失/未识别 → 如实旁路。"""
        result = submit_yt()
        outcome = run_capture(result, runner=fake_runner(probe_error=YtDlpCallError(reason)))
        assert outcome.state is state
        assert outcome.error_category == last_error
        assert outcome.capture_id is None
        conn, _ = db
        assert _job(conn, result.job_id)["last_error"] == last_error
        assert _count(conn, "captures") == 0

    def test_private_removed_age_distinguishable_at_classifier(self):
        """「三种 note 区分」的类别层证据：分类器对三种错误串各归其因。"""
        from siftark.adapters.youtube.runner import classify_stderr

        assert classify_stderr("ERROR: [youtube] x: Private video".lower()) == "private_video"
        assert classify_stderr("ERROR: [youtube] x: Video unavailable".lower()) == "video_removed"
        assert (
            classify_stderr("ERROR: [youtube] x: Sign in to confirm your age".lower())
            == "age_restricted"
        )

    def test_unavailable_keeps_existing_capture_untouched(
        self, db, tmp_path, fake_runner, run_capture, submit_yt
    ):
        """旧内容零触碰：先成功入库一次，再对新 job 探测失败 → 旧 capture
        行/文件/manifest 原样，新失败零 capture 登记。"""
        result = submit_yt()
        conn, queue = db
        first = run_capture(result, runner=fake_runner())
        assert first.state is JobState.COMPLETED
        rid = result.resource_id
        capture_dir = tmp_path / "objects" / rid / "captures" / first.capture_id
        files_before = sorted(p.name for p in capture_dir.iterdir())
        manifest_before = (tmp_path / "objects" / rid / "manifest.json").read_text("utf-8")

        # refetch 形态：同资源新 job，探测私有视频失败
        from types import SimpleNamespace

        second_job = queue.new_job(rid)
        outcome = run_capture(
            SimpleNamespace(job_id=second_job, resource_id=rid),
            runner=fake_runner(probe_error=YtDlpCallError("private_video")),
        )
        assert outcome.state is JobState.UNAVAILABLE
        assert outcome.error_category == "upstream_gone"
        # 旧 capture 唯一且原样
        assert _count(conn, "captures") == 1
        assert _capture(conn, first.capture_id)["coverage_mode"] == "platform_subtitle"
        assert sorted(p.name for p in capture_dir.iterdir()) == files_before
        assert (tmp_path / "objects" / rid / "manifest.json").read_text("utf-8") == manifest_before

    def test_live_video_unavailable(self, db, run_capture, submit_yt, fake_runner):
        """直播/首播没有稳定字幕轨 → 如实 unavailable（不等待不猜）。"""
        result = submit_yt()
        meta = {"id": VIDEO_ID, "title": "正在直播", "is_live": True}
        outcome = run_capture(result, runner=fake_runner(meta=meta))
        assert outcome.state is JobState.UNAVAILABLE
        assert outcome.error_category == "upstream_gone"
        conn, _ = db
        assert _count(conn, "captures") == 0

    def test_subtitle_download_failure_is_retryable(
        self, db, run_capture, submit_yt, fake_runner
    ):
        """探测到轨但下载失败（subtitle_not_found）→ retryable_failure。"""
        result = submit_yt()
        runner = fake_runner(download_error=YtDlpCallError("subtitle_not_found"))
        outcome = run_capture(result, runner=runner)
        assert outcome.state is JobState.RETRYABLE_FAILURE
        assert outcome.error_category == "internal_error"
        conn, _ = db
        assert _count(conn, "captures") == 0

    def test_unparsable_subtitle_is_retryable_not_empty_completed(
        self, db, run_capture, submit_yt, fake_runner
    ):
        """判型失败/零 cue：如实 retryable_failure，不落空壳 completed。"""
        result = submit_yt()
        runner = fake_runner(subtitle_text="WEBVTT\n\n00:00:01.000 --> 00:00:02.000\n")
        outcome = run_capture(result, runner=runner)
        assert outcome.state is JobState.RETRYABLE_FAILURE
        assert outcome.error_category == "internal_error"


# ---------------------------------------------------------------------------
# 单条限制：播放列表 / 守卫 / 幂等 / 半成品
# ---------------------------------------------------------------------------


class TestSingleVideoOnlyAndGuards:
    def test_playlist_url_needs_client(self, db, tmp_path):
        """播放列表 native_id（list token）→ 零探测零 capture，needs_client。"""
        from siftark.identity import parse

        conn, queue = db
        result = queue.submit(parse("https://www.youtube.com/playlist?list=PLxyz1234567890abcde"))
        outcome = capture_youtube_video(conn, queue, result.job_id, library_root=tmp_path)
        assert outcome.state is JobState.NEEDS_CLIENT
        assert outcome.error_category == "needs_client"
        assert _count(conn, "captures") == 0

    def test_non_youtube_platform_rejected_before_transition(self, db, policy_obj, tmp_path):
        conn, queue = db
        identity = UrlIdentity(
            submitted_url="https://blog.example.com/posts/x",
            resolved_page_url=None,
            identity=CanonicalIdentity("web", "https://blog.example.com/posts/x", None),
        )
        result = queue.submit(identity)
        with pytest.raises(ValueError, match="youtube adapter"):
            capture_youtube_video(conn, queue, result.job_id, library_root=tmp_path)
        assert queue.get(result.job_id).state is JobState.QUEUED  # 状态未被污染

    def test_completed_rerun_does_not_reprobe(self, db, run_capture, submit_yt, fake_runner):
        result = submit_yt()
        runner = fake_runner()
        first = run_capture(result, runner=runner)
        assert first.state is JobState.COMPLETED
        calls, downloads = len(runner.dump_calls), len(runner.download_calls)

        second = run_capture(result, runner=runner)
        assert second.state is JobState.COMPLETED
        assert second.capture_id == first.capture_id
        assert len(runner.dump_calls) == calls  # 零重探测
        assert len(runner.download_calls) == downloads

    def test_non_queued_job_rejected(self, db, run_capture, submit_yt, fake_runner):
        result = submit_yt()
        run_capture(result, runner=fake_runner(probe_error=YtDlpCallError("network_error")))
        with pytest.raises(IllegalTransition):
            run_capture(result, runner=fake_runner())

    def test_failed_job_link_rolls_back_entire_subtitle_registration(
        self, db, run_capture, submit_yt, fake_runner
    ):
        result = submit_yt()
        conn, queue = db
        original_resource = tuple(conn.execute(
            "SELECT title, author, content_type FROM resources WHERE resource_id=?",
            (result.resource_id,),
        ).fetchone())
        conn.execute(
            "CREATE TEMP TRIGGER reject_capture_link BEFORE UPDATE OF capture_id ON jobs "
            "WHEN NEW.capture_id IS NOT NULL BEGIN SELECT RAISE(ABORT, 'test rollback'); END"
        )
        outcome = run_capture(result, runner=fake_runner())

        assert outcome.state is JobState.RETRYABLE_FAILURE
        assert outcome.error_category == "internal_error"
        assert outcome.capture_dir.is_dir()
        assert queue.get(result.job_id).capture_id is None
        for table in ("captures", "documents", "artifacts"):
            assert _count(conn, table) == 0
        assert tuple(conn.execute(
            "SELECT title, author, content_type FROM resources WHERE resource_id=?",
            (result.resource_id,),
        ).fetchone()) == original_resource

    def test_failed_refetch_restores_previous_manifest(
        self, db, tmp_path, run_capture, submit_yt, fake_runner
    ):
        """CDX-BUG-04: failed DB registration on refetch restores prior manifest.json."""
        from types import SimpleNamespace

        result = submit_yt()
        conn, queue = db
        first = run_capture(result, runner=fake_runner())
        assert first.state is JobState.COMPLETED
        manifest_path = tmp_path / "objects" / result.resource_id / "manifest.json"
        old_bytes = manifest_path.read_bytes()

        conn.execute(
            "CREATE TEMP TRIGGER reject_refetch_link BEFORE UPDATE OF capture_id ON jobs "
            "WHEN NEW.capture_id IS NOT NULL BEGIN SELECT RAISE(ABORT, 'test rollback'); END"
        )
        j2 = queue.new_job(result.resource_id)
        outcome = run_capture(
            SimpleNamespace(job_id=j2, resource_id=result.resource_id), runner=fake_runner()
        )
        assert outcome.state is JobState.RETRYABLE_FAILURE
        assert manifest_path.read_bytes() == old_bytes

    def test_failed_rollback_preserves_pending_journal(
        self, db, tmp_path, run_capture, submit_yt, fake_runner, monkeypatch
    ):
        """B4: failed YouTube manifest rollback leaves pending_file on disk for recovery."""
        from types import SimpleNamespace

        from siftark.objects import writer as writer_mod
        from siftark.service import capture_journal as cj_mod

        result = submit_yt()
        conn, queue = db
        first = run_capture(result, runner=fake_runner())
        assert first.state is JobState.COMPLETED
        pending_dir = tmp_path / cj_mod.ARTICLE_PUBLISH_PENDING_DIR
        before = set(pending_dir.iterdir()) if pending_dir.exists() else set()

        orig_atomic = writer_mod.atomic_write_bytes
        manifest_writes = [0]

        def failing_atomic(path, data):
            if path.name == "manifest.json":
                manifest_writes[0] += 1
                if manifest_writes[0] >= 2:
                    raise OSError("disk full during yt rollback")
            return orig_atomic(path, data)

        conn.execute(
            "CREATE TEMP TRIGGER reject_yt_rollback_link BEFORE UPDATE OF capture_id ON jobs "
            "WHEN NEW.capture_id IS NOT NULL BEGIN SELECT RAISE(ABORT, 'test rollback'); END"
        )
        monkeypatch.setattr(writer_mod, "atomic_write_bytes", failing_atomic)
        j2 = queue.new_job(result.resource_id)
        outcome = run_capture(
            SimpleNamespace(job_id=j2, resource_id=result.resource_id), runner=fake_runner()
        )
        assert outcome.state is JobState.RETRYABLE_FAILURE
        assert manifest_writes[0] == 2
        after = set(pending_dir.iterdir()) if pending_dir.exists() else set()
        assert len(after - before) == 1, "pending journal must remain on disk after rollback error"

    def test_post_commit_journal_unlink_oserror_keeps_completed(
        self, db, tmp_path, run_capture, submit_yt, fake_runner, monkeypatch
    ):
        """Post-commit YouTube journal unlink OSError must not misreport a committed capture."""
        from siftark.service import capture_journal as cj_mod

        orig_unlink = Path.unlink
        pending_dir = (tmp_path / cj_mod.ARTICLE_PUBLISH_PENDING_DIR).resolve()
        blocked = [0]

        def failing_unlink(self, missing_ok=False):
            if self.parent.resolve() == pending_dir and self.suffix == ".json":
                blocked[0] += 1
                raise OSError("EPERM removing journal")
            return orig_unlink(self, missing_ok=missing_ok)

        monkeypatch.setattr(Path, "unlink", failing_unlink)
        result = submit_yt()
        outcome = run_capture(result, runner=fake_runner())
        assert blocked[0] == 1
        assert outcome.state is JobState.COMPLETED
        assert _count(db[0], "captures") == 1

    def test_half_written_dir_kept_but_not_registered(
        self, db, run_capture, submit_yt, fake_runner, monkeypatch
    ):
        """下载成功后写可读版时中断：半成品目录保留，不登记 captures 行。"""
        from siftark.adapters.youtube import pipeline as yt_pipeline

        def exploding_markdown(*args, **kwargs):
            raise RuntimeError("disk exploded mid-capture")

        monkeypatch.setattr(yt_pipeline, "to_readable_markdown", exploding_markdown)
        result = submit_yt()
        outcome = run_capture(result, runner=fake_runner())
        assert outcome.state is JobState.RETRYABLE_FAILURE
        assert outcome.error_category == "internal_error"
        conn, _ = db
        assert _count(conn, "captures") == 0
        assert outcome.capture_dir is not None
        assert (outcome.capture_dir / "subtitle.raw.vtt").exists()  # 半成品保留

    def test_submitted_url_archived_verbatim(self, db, run_capture, submit_yt, fake_runner):
        """youtu.be 短串 + t 参数原样存档；探测 URL 按视频号重建 watch 页。"""
        result = submit_yt(YT_SUBMITTED_URL)
        runner = fake_runner()
        outcome = run_capture(result, runner=runner, submitted_url=YT_SUBMITTED_URL)
        assert outcome.state is JobState.COMPLETED
        assert runner.dump_calls[0]["url"] == WATCH_URL
        conn, _ = db
        cap = _capture(conn, outcome.capture_id)
        assert cap["submitted_url"] == YT_SUBMITTED_URL
        assert cap["resolved_page_url"] == WATCH_URL
        assert "t=" not in cap["resolved_page_url"]  # 播放参数不进 canonical URL


# ---------------------------------------------------------------------------
# 文案契约：播放列表提示（供 orchestrator 接线）
# ---------------------------------------------------------------------------


def test_playlist_action_text_is_actionable_and_credential_free():
    assert "watch?v=" in PLAYLIST_NEEDS_VIDEO_ACTION
    lowered = PLAYLIST_NEEDS_VIDEO_ACTION.casefold()
    assert "cookie" not in lowered and "secrets" not in lowered and "sessdata" not in lowered


def test_subtitle_url_reused_directly_and_falls_back_on_error(
    db, run_capture, submit_yt, fake_runner, load_fixture_text
):
    import httpx

    from siftark.policy import NetworkGuard, Policy
    from siftark.policy.default import DEFAULT_POLICY_DICT

    policy = Policy.from_dict(DEFAULT_POLICY_DICT)
    guard = NetworkGuard(policy, resolver=lambda _host: ["93.184.216.34"])
    vtt_text = load_fixture_text("subtitle_sample.vtt")
    seen_urls: list[str] = []

    def ok_handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        assert request.headers.get("accept-encoding") == "identity"
        return httpx.Response(200, content=vtt_text.encode("utf-8"))

    r1 = submit_yt()
    runner1 = fake_runner()
    o1 = run_capture(
        r1,
        runner=runner1,
        policy=policy,
        cover_guard=guard,
        cover_transport=httpx.MockTransport(lambda _r: httpx.Response(404)),
        subtitle_transport=httpx.MockTransport(ok_handler),
    )
    assert o1.state is JobState.COMPLETED
    assert runner1.download_calls == []
    assert seen_urls == ["https://www.youtube.com/api/timedtext?v=dQw4w9WgXcQ&lang=zh-Hans"]

    # On HTTP 503, falls back cleanly to runner.download_subtitle.
    r2 = submit_yt("https://www.youtube.com/watch?v=aBcDeFgHiJk")
    runner2 = fake_runner()
    o2 = run_capture(
        r2,
        runner=runner2,
        policy=policy,
        cover_guard=guard,
        cover_transport=httpx.MockTransport(lambda _r: httpx.Response(404)),
        subtitle_transport=httpx.MockTransport(lambda _r: httpx.Response(503)),
    )
    assert o2.state is JobState.COMPLETED
    assert len(runner2.download_calls) == 1

    # Redirect to internal IP is rejected by NetworkGuard (policy_refused).
    r3 = submit_yt("https://www.youtube.com/watch?v=xYz12345678")
    runner3 = fake_runner()
    o3 = run_capture(
        r3,
        runner=runner3,
        policy=policy,
        cover_guard=guard,
        cover_transport=httpx.MockTransport(lambda _r: httpx.Response(404)),
        subtitle_transport=httpx.MockTransport(
            lambda _r: httpx.Response(302, headers={"Location": "http://127.0.0.1/secret.vtt"})
        ),
    )
    assert (o3.state, o3.error_category) == (JobState.UNAVAILABLE, "policy_refused")
    assert runner3.download_calls == []
