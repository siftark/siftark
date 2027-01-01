"""深读编排端到端（P2-A3）：假 provider + mock ffmpeg + tmp 库根，全离线。

覆盖任务卡测试要求：全链落库（transcript.raw.json/readable.md + artifacts
两行 + documents 逐段 + manifest coverage + wav 即删 + 视频本体不动）；
无权限 PermissionDenied（转写 0 次）；媒体缺失 needs_file；全失败
retryable_failure(asr_failed)；部分失败 completed + missing 区间；幂等
二跑（provider 0 次 + 文件名相同不炸）；音频文件直接用；非法状态
IllegalTransition。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from deeplib import (
    SEG_STARTS_MS,
    TEXTS,
    DeepFakeProvider,
    install_deep_ffmpeg_fakes,
    seed_awaiting_job,
    seed_imported_video,
)

from siftark.asr.deep_read import run_deep_read
from siftark.asr.transcript_format import validate_transcript_raw
from siftark.contracts import ContentBlock
from siftark.jobs import JobState
from siftark.policy import PermissionDenied
from siftark.policy.default import DEFAULT_POLICY_DICT
from siftark.policy.engine import Policy
from siftark.service.derivations import current_doc_ids, list_derivations, resolve_doc
from siftark.service.indexing import write_blocks
from siftark.vision.sample import FrameSample, persist_frames


def _run(seed, provider):
    return run_deep_read(
        seed.conn,
        seed.queue,
        seed.job_id,
        library_root=seed.library_root,
        policy=seed.policy,
        provider=provider,
        resource_id=seed.resource_id,
    )


def _capture_dir(seed) -> Path:
    return seed.library_root / "objects" / seed.resource_id / "captures" / seed.capture_id


def _manifest(seed) -> dict:
    path = seed.library_root / "objects" / seed.resource_id / "manifest.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _capture_row(seed):
    return seed.conn.execute(
        "SELECT coverage_mode, coverage_complete, missing FROM captures WHERE capture_id=?",
        (seed.capture_id,),
    ).fetchone()


def _documents(seed):
    return seed.conn.execute("SELECT doc_id, ord, start_ms, end_ms, text, origin, meta FROM documents WHERE capture_id=? ORDER BY ord", (seed.capture_id,)).fetchall()  # noqa: E501


def _transcript_artifacts(seed):
    return seed.conn.execute(
        "SELECT kind, path, model_revision FROM artifacts "
        "WHERE capture_id=? AND kind IN ('transcript_raw','transcript_readable') ORDER BY kind",
        (seed.capture_id,),
    ).fetchall()


# ------------------------------------------------------------------ 全链成功


def test_full_chain_transcript_lands_and_documents_searchable(monkeypatch, tmp_path) -> None:
    install_deep_ffmpeg_fakes(monkeypatch)
    seed = seed_imported_video(tmp_path)
    provider = DeepFakeProvider()

    outcome = _run(seed, provider)

    assert outcome.state == "completed"
    assert outcome.error_category is None
    assert outcome.coverage_mode == "local_transcript"
    assert outcome.missing == ()
    assert outcome.documents_n == 3
    assert len(outcome.transcript_artifacts) == 2
    # provider 每段调用一次（3 段），拿到的是提取出的段文件
    assert len(provider.calls) == 3

    # 落盘：transcript-<key8>.raw.json / .readable.md 在 capture 目录
    cap = _capture_dir(seed)
    raw_files = sorted(cap.glob("transcript-*.raw.json"))
    md_files = sorted(cap.glob("transcript-*.readable.md"))
    assert len(raw_files) == 1 and len(md_files) == 1
    raw_key8 = raw_files[0].name[len("transcript-") : -len(".raw.json")]
    assert len(raw_key8) == 8
    assert raw_key8 in md_files[0].name

    transcript = json.loads(raw_files[0].read_text(encoding="utf-8"))
    validate_transcript_raw(transcript)  # 落库对象过 §6.3 schema
    assert transcript["schema_version"] == 1
    assert transcript["engine"] == "fake"  # provider 名透传，不冒充 omlx
    assert transcript["model_revision"] == "fake-asr-1"
    assert transcript["language"] == "zh"
    assert transcript["time_alignment"] == "segment"
    assert transcript["speaker_diarization"] == "unsupported"  # 实测结论恒值
    assert transcript["coverage_status"] == "complete"
    assert [seg["id"] for seg in transcript["segments"]] == ["seg-0001", "seg-0002", "seg-0003"]
    assert [seg["start_ms"] for seg in transcript["segments"]] == SEG_STARTS_MS  # 全局时间轴
    assert [seg["text"] for seg in transcript["segments"]] == list(TEXTS)

    md = md_files[0].read_text(encoding="utf-8")
    assert "[00:00] " + TEXTS[0] in md
    assert "[14:58] " + TEXTS[1] in md  # 898_000 ms → 14:58
    assert "引擎: fake" in md and "覆盖状态: 完整（complete）" in md

    # catalog artifacts 两行登记（带 model_revision）
    rows = _transcript_artifacts(seed)
    assert [r["kind"] for r in rows] == ["transcript_raw", "transcript_readable"]
    assert all(r["model_revision"] == "fake-asr-1" for r in rows)

    # documents 每段一行：ord 递增 + 时间码；R03-T16：origin='asr'
    docs = _documents(seed)
    assert len(docs) == 3
    assert [d["ord"] for d in docs] == [0, 1, 2]
    assert [d["start_ms"] for d in docs] == SEG_STARTS_MS
    assert [d["text"] for d in docs] == list(TEXTS)
    assert all(d["origin"] == "asr" for d in docs)  # T16 P1-1：不再是裸 NULL=source
    meta_prec = {json.loads(d["meta"])["timecode_precision"] for d in docs}
    assert meta_prec == {"approximate"}  # R03-T22：粗粒度对齐必须标近似

    # manifest 增补：coverage local_transcript + 两条 transcript artifacts
    manifest = _manifest(seed)
    assert manifest["coverage"]["mode"] == "local_transcript"
    assert manifest["coverage"]["complete"] is True
    assert manifest["coverage"]["missing"] == []
    assert {a["kind"] for a in manifest["artifacts"]} == {"transcript_raw", "transcript_readable"}

    # captures 覆盖度更新
    row = _capture_row(seed)
    assert row["coverage_mode"] == "local_transcript"
    assert row["coverage_complete"] == 1
    assert json.loads(row["missing"]) == []

    # 媒体保留策略：临时 wav 即删（keep_audio=False 默认）；视频本体不动
    wav = seed.library_root / "cache" / "media" / seed.resource_id / f"audio-{seed.capture_id}.wav"
    assert not wav.exists()
    assert seed.media_path.is_file()
    assert seed.media_path.read_bytes() == b"FAKE-MEDIA-BYTES-FOR-DEEP-READ"


def test_keep_audio_true_retains_extracted_wav(monkeypatch, tmp_path) -> None:
    """全局 keep_audio=True（无快照回退）：提取 wav 资产化进 capture 资料包。

    R02-T11 语义升级：保留音频不再滞留 cache（临时区），而是原子迁入
    ``objects/<rid>/captures/<cid>/`` 并登记 artifacts(kind=audio)。
    """
    import dataclasses

    from siftark.policy.engine import MediaRetention

    install_deep_ffmpeg_fakes(monkeypatch)
    policy = dataclasses.replace(
        Policy.from_dict(DEFAULT_POLICY_DICT),
        media_retention=MediaRetention(keep_audio=True, keep_video=False),
    )
    seed = seed_imported_video(tmp_path, policy=policy)

    outcome = _run(seed, DeepFakeProvider())

    assert outcome.state == "completed"
    assert outcome.kept_media == (f"captures/{seed.capture_id}/audio-{seed.capture_id}.wav",)
    wav = seed.library_root / "cache" / "media" / seed.resource_id / f"audio-{seed.capture_id}.wav"
    assert not wav.exists()  # cache 临时区不再滞留
    kept = _capture_dir(seed) / f"audio-{seed.capture_id}.wav"
    assert kept.is_file()  # 保留资产在 objects（非 cache），备份自动覆盖
    row = seed.conn.execute(
        "SELECT kind, path, mime FROM artifacts WHERE capture_id=? AND kind='audio'",
        (seed.capture_id,),
    ).fetchone()
    assert row is not None
    assert row["path"] == f"captures/{seed.capture_id}/audio-{seed.capture_id}.wav"
    assert row["mime"] == "audio/wav"


def test_audio_artifact_used_directly_without_extraction(monkeypatch, tmp_path) -> None:
    """kind='audio'（m4a）媒体直接送转写：不产 wav、不提取整轨。"""
    install_deep_ffmpeg_fakes(monkeypatch)
    seed = seed_imported_video(tmp_path, media_suffix=".m4a")

    outcome = _run(seed, DeepFakeProvider())

    assert outcome.state == "completed"
    assert outcome.documents_n == 3
    assert seed.media_path.is_file()  # 原音频文件不动
    assert not any(
        (seed.library_root / "cache" / "media" / seed.resource_id).glob("audio-*.wav")
    )


# ------------------------------------------------------------------ 闸门


def test_no_permission_denied_zero_transcribe_calls(monkeypatch, tmp_path) -> None:
    """权限快照未批 asr → PermissionDenied，转写 0 次，job 原地等待（G1-2）。"""
    install_deep_ffmpeg_fakes(monkeypatch)
    seed = seed_imported_video(tmp_path, asr_granted=False)
    provider = DeepFakeProvider()

    with pytest.raises(PermissionDenied):
        _run(seed, provider)

    assert provider.calls == []  # 一次转写调用都没发
    job = seed.queue.get(seed.job_id)
    assert job.state is JobState.AWAITING_DEEP_READ  # 未离开授权门


# ------------------------------------------------------------------ 媒体缺失


def test_media_missing_lands_needs_file(monkeypatch, tmp_path) -> None:
    install_deep_ffmpeg_fakes(monkeypatch)
    seed = seed_imported_video(tmp_path, with_media=False)
    provider = DeepFakeProvider()

    outcome = _run(seed, provider)

    assert outcome.state == "needs_file"
    assert outcome.error_category == "needs_file"
    assert outcome.missing == ("media_file",)
    assert outcome.documents_n == 0
    assert outcome.transcript_artifacts == ()
    assert provider.calls == []
    assert seed.queue.get(seed.job_id).state is JobState.NEEDS_FILE
    assert seed.queue.get(seed.job_id).last_error == "needs_file"


# ------------------------------------------------------------------ 转写失败


def test_all_failed_lands_retryable_asr_failed(monkeypatch, tmp_path) -> None:
    install_deep_ffmpeg_fakes(monkeypatch)
    seed = seed_imported_video(tmp_path)
    provider = DeepFakeProvider(fail_indexes=frozenset({0, 1, 2}))

    outcome = _run(seed, provider)

    assert outcome.state == "retryable_failure"
    assert outcome.error_category == "asr_failed"  # 新错误类别
    assert outcome.missing == ("transcript",)
    assert outcome.documents_n == 0
    job = seed.queue.get(seed.job_id)
    assert job.state is JobState.RETRYABLE_FAILURE
    assert job.last_error == "asr_failed"
    # 不落任何转写产物；capture 覆盖度不动（仍 metadata_only）
    assert _transcript_artifacts(seed) == []
    assert _documents(seed) == []
    assert _capture_row(seed)["coverage_mode"] == "metadata_only"
    # 临时 wav 照删（失败不留残骸）；视频本体不动
    wav = seed.library_root / "cache" / "media" / seed.resource_id / f"audio-{seed.capture_id}.wav"
    assert not wav.exists()
    assert seed.media_path.is_file()


def test_writer_oserror_lands_retryable_internal_error(monkeypatch, tmp_path) -> None:
    """M5：落库段磁盘故障（write_artifact 抛 OSError）→ 如实落
    retryable_failure(internal_error)，绝不裸 traceback。"""
    install_deep_ffmpeg_fakes(monkeypatch)
    seed = seed_imported_video(tmp_path)
    provider = DeepFakeProvider()

    def disk_full(self, *args, **kwargs):
        raise OSError("mocked disk full")

    monkeypatch.setattr(
        "siftark.asr.deep_read.CaptureWriter.write_artifact", disk_full
    )
    outcome = _run(seed, provider)

    assert outcome.state == "retryable_failure"
    assert outcome.error_category == "internal_error"
    assert outcome.missing == ("transcript",)
    assert outcome.transcript_artifacts == ()
    assert outcome.documents_n == 0
    job = seed.queue.get(seed.job_id)
    assert job.state is JobState.RETRYABLE_FAILURE
    assert job.last_error == "internal_error"
    # 未登记任何转写产物与 documents 行；capture 覆盖度不动
    assert _transcript_artifacts(seed) == []
    assert _documents(seed) == []
    assert _capture_row(seed)["coverage_mode"] == "metadata_only"


def test_partial_failure_completed_with_missing_span(monkeypatch, tmp_path) -> None:
    install_deep_ffmpeg_fakes(monkeypatch)
    seed = seed_imported_video(tmp_path)
    provider = DeepFakeProvider(fail_indexes=frozenset({1}))

    outcome = _run(seed, provider)

    assert outcome.state == "completed"  # 部分失败：完成但如实记缺失
    assert outcome.error_category is None
    assert outcome.missing == ("asr_missing_span:898.0-1798.0s",)
    assert outcome.documents_n == 2  # 失败段的文本绝不入库
    docs = _documents(seed)
    assert [d["text"] for d in docs] == [TEXTS[0], TEXTS[2]]  # 不用邻段填补
    row = _capture_row(seed)
    assert row["coverage_mode"] == "local_transcript"
    assert row["coverage_complete"] == 0
    assert json.loads(row["missing"]) == ["asr_missing_span:898.0-1798.0s"]
    manifest = _manifest(seed)
    assert manifest["coverage"]["complete"] is False
    assert manifest["coverage"]["missing"] == ["asr_missing_span:898.0-1798.0s"]
    raw = json.loads(next(_capture_dir(seed).glob("transcript-*.raw.json")).read_text())
    assert raw["coverage_status"] == "partial"


# ------------------------------------------------------------------ 幂等


def test_same_cache_key_second_run_zero_calls_and_same_filenames(monkeypatch, tmp_path) -> None:
    install_deep_ffmpeg_fakes(monkeypatch)
    seed = seed_imported_video(tmp_path)
    first = _run(seed, DeepFakeProvider())
    assert first.state == "completed"
    names_before = sorted(p.name for p in _capture_dir(seed).glob("transcript-*"))

    # 二跑：新 awaiting job + 全新 provider（调用计数从 0 开始）
    seed.job_id = seed_awaiting_job(seed)
    fresh = DeepFakeProvider()
    second = _run(seed, fresh)

    assert second.state == "completed"
    assert fresh.calls == []  # 缓存命中：provider 0 次调用
    names_after = sorted(p.name for p in _capture_dir(seed).glob("transcript-*"))
    assert names_after == names_before  # 同 cache_key → 同名文件，不炸不增
    assert second.transcript_artifacts == first.transcript_artifacts
    # documents / artifacts 不叠加重复
    assert len(_documents(seed)) == 3
    assert len(_transcript_artifacts(seed)) == 2
    assert len(_manifest(seed)["artifacts"]) == 2  # manifest 无重复声明


@pytest.mark.parametrize("derived", [False, True], ids=["legacy", "derived"])
def test_deep_read_preserves_other_origins_and_historical_references(
    monkeypatch, tmp_path, derived
) -> None:
    """真实深读入口重跑：来源/OCR 留在当前，改稿前引用与原件仍可读。"""
    install_deep_ffmpeg_fakes(monkeypatch)
    seed = seed_imported_video(tmp_path)
    originals = [
        ("source-doc", 0, "原网页说明。", None),
        ("ocr-doc", 1_000_000, "原画面文字。", "ocr"),
        ("subtitle-doc", 1_000_100, "原人工字幕。", "manual_subtitle"),
        ("old-asr-doc", 0, "旧转写版本。", "asr"),
    ]
    for doc_id, order, text, origin in originals:
        seed.conn.execute(
            "INSERT INTO documents (doc_id, capture_id, ord, text, origin) "
            "VALUES (?,?,?,?,?)",
            (doc_id, seed.capture_id, order, text, origin),
        )
    if derived:
        write_blocks(
            seed.conn,
            seed.capture_id,
            [
                ContentBlock(text=text, kind="paragraph", origin=origin or "source", ord=order)
                for _, order, text, origin in originals
            ],
            basis="seed",
        )
    seed.conn.commit()

    first = _run(seed, DeepFakeProvider())
    assert first.state == "completed"
    for doc_id, _, text, _ in originals[:-1]:
        resolved = resolve_doc(seed.conn, doc_id)
        assert resolved is not None and resolved.current and resolved.text == text
    old = resolve_doc(seed.conn, "old-asr-doc")
    assert old is not None and not old.current and old.text == "旧转写版本。"
    first_ids = set(current_doc_ids(seed.conn, seed.capture_id))
    first_asr = [row for row in _documents(seed) if row["doc_id"] in first_ids
                 and row["origin"] == "asr"]
    first_artifacts = {
        path: (seed.library_root / "objects" / seed.resource_id / path).read_bytes()
        for path in first.transcript_artifacts
    }

    # 换模型产生新缓存与原件；只有改动段落换 doc_id，旧版本仍可解析。
    seed.job_id = seed_awaiting_job(seed)
    revised_texts = (TEXTS[0], "替换段落说明公共预算。", TEXTS[2])
    second = _run(seed, DeepFakeProvider(texts=revised_texts, model_id="fake-asr-2"))
    assert second.state == "completed"
    second_ids = set(current_doc_ids(seed.conn, seed.capture_id))
    second_asr = [row for row in _documents(seed) if row["doc_id"] in second_ids
                  and row["origin"] == "asr"]
    assert [row["text"] for row in second_asr] == list(revised_texts)
    assert second_asr[0]["doc_id"] == first_asr[0]["doc_id"]
    assert second_asr[2]["doc_id"] == first_asr[2]["doc_id"]
    assert second_asr[1]["doc_id"] != first_asr[1]["doc_id"]
    prior = resolve_doc(seed.conn, first_asr[1]["doc_id"])
    assert prior is not None and not prior.current and prior.text == TEXTS[1]
    for doc_id, _, text, _ in originals[:-1]:
        resolved = resolve_doc(seed.conn, doc_id)
        assert resolved is not None and resolved.current and resolved.text == text
    for path, payload in first_artifacts.items():
        assert (seed.library_root / "objects" / seed.resource_id / path).read_bytes() == payload
    assert seed.media_path.read_bytes() == b"FAKE-MEDIA-BYTES-FOR-DEEP-READ"

    # 同输入第三次运行直接复用缓存与当前集合，不新增行或 revision。
    rows_before = [dict(row) for row in _documents(seed)]
    versions_before = len(list_derivations(seed.conn, seed.capture_id, "extraction"))
    seed.job_id = seed_awaiting_job(seed)
    cached = DeepFakeProvider(texts=revised_texts, model_id="fake-asr-2")
    third = _run(seed, cached)
    assert third.state == "completed" and cached.calls == []
    assert [dict(row) for row in _documents(seed)] == rows_before
    assert set(current_doc_ids(seed.conn, seed.capture_id)) == second_ids
    assert len(list_derivations(seed.conn, seed.capture_id, "extraction")) == versions_before


def test_real_asr_and_ocr_writes_preserve_each_other_in_both_orders(monkeypatch, tmp_path):
    install_deep_ffmpeg_fakes(monkeypatch)
    seed = seed_imported_video(tmp_path)
    frame = FrameSample(t_ms=500, jpeg=b"\xff\xd8fixture-frame", sha256="unused-test-hash")

    def save_ocr(text):
        return persist_frames(
            seed.conn,
            library_root=seed.library_root,
            resource_id=seed.resource_id,
            capture_id=seed.capture_id,
            frames=[frame],
            ocr_texts=[text],
            model_revision="fixture-vision",
        )

    save_ocr("初次画面文字。")
    ocr_id = current_doc_ids(seed.conn, seed.capture_id)[0]
    assert _run(seed, DeepFakeProvider()).state == "completed"
    current_ids = set(current_doc_ids(seed.conn, seed.capture_id))
    asr_ids = {row["doc_id"] for row in _documents(seed)
               if row["doc_id"] in current_ids and row["origin"] == "asr"}
    assert ocr_id in current_ids and len(asr_ids) == 3

    save_ocr("修订画面文字。")
    assert asr_ids <= set(current_doc_ids(seed.conn, seed.capture_id))
    old_ocr = resolve_doc(seed.conn, ocr_id)
    assert old_ocr is not None and not old_ocr.current and old_ocr.text == "初次画面文字。"
    new_ocr_id = (set(current_doc_ids(seed.conn, seed.capture_id)) - asr_ids).pop()

    seed.job_id = seed_awaiting_job(seed)
    assert _run(seed, DeepFakeProvider()).state == "completed"
    assert set(current_doc_ids(seed.conn, seed.capture_id)) == asr_ids | {new_ocr_id}
    assert resolve_doc(seed.conn, new_ocr_id).text == "修订画面文字。"


def test_rerun_on_completed_job_raises_illegal_transition(monkeypatch, tmp_path) -> None:
    from siftark.jobs import IllegalTransition

    install_deep_ffmpeg_fakes(monkeypatch)
    seed = seed_imported_video(tmp_path)
    _run(seed, DeepFakeProvider())

    with pytest.raises(IllegalTransition):  # 状态机说话：completed 不可再深读
        _run(seed, DeepFakeProvider())


# ------------------------------------------------- 媒体缺口补取钩子（2026-10-05）


def _run_with_fetcher(seed, provider, fetcher):
    from siftark.asr.deep_read import run_deep_read

    return run_deep_read(
        seed.conn,
        seed.queue,
        seed.job_id,
        library_root=seed.library_root,
        policy=seed.policy,
        provider=provider,
        resource_id=seed.resource_id,
        media_fetcher=fetcher,
    )


def test_media_fetcher_supplies_audio_directly(monkeypatch, tmp_path) -> None:
    """钩子返回音频文件（m4a 直用，不经 ffmpeg）→ 深读照常全链 completed。"""
    install_deep_ffmpeg_fakes(monkeypatch)
    seed = seed_imported_video(tmp_path, with_media=False)
    provider = DeepFakeProvider()
    audio = seed.library_root / "cache" / "media" / seed.resource_id / "audio-x.m4a"
    audio.parent.mkdir(parents=True, exist_ok=True)
    audio.write_bytes(b"fake-m4a")

    outcome = _run_with_fetcher(seed, provider, lambda conn, rid: audio)

    assert outcome.state == "completed"
    assert outcome.coverage_mode == "local_transcript"
    # m4a 直作转写输入（分段器内部再切 seg-*.wav，provider 收到的是分段）
    assert len(provider.calls) >= 1
    assert audio.is_file()


def test_media_fetcher_error_lands_retryable(monkeypatch, tmp_path) -> None:
    """钩子 MediaFetchError(network_error) → retryable_failure（如实，不装 needs_file）。"""
    from siftark.asr.deep_read import MediaFetchError

    install_deep_ffmpeg_fakes(monkeypatch)
    seed = seed_imported_video(tmp_path, with_media=False)
    provider = DeepFakeProvider()

    def bad_fetcher(conn, rid):
        raise MediaFetchError("network_error")

    outcome = _run_with_fetcher(seed, provider, bad_fetcher)

    assert outcome.state == "retryable_failure"
    assert outcome.error_category == "network_error"
    assert provider.calls == []  # 零转写调用


def test_media_fetcher_need_login_carries_category(monkeypatch, tmp_path) -> None:
    """need_login 不在 processing 合法出口表（状态机冻结）→ 落
    retryable_failure，类别串如实携带 needs_login（文案按类别生成）。"""
    from siftark.asr.deep_read import MediaFetchError

    install_deep_ffmpeg_fakes(monkeypatch)
    seed = seed_imported_video(tmp_path, with_media=False)

    def no_auth_fetcher(conn, rid):
        raise MediaFetchError("need_login")

    outcome = _run_with_fetcher(seed, DeepFakeProvider(), no_auth_fetcher)

    assert outcome.state == "retryable_failure"
    assert outcome.error_category == "needs_login"


def test_media_fetcher_none_still_lands_needs_file(monkeypatch, tmp_path) -> None:
    """钩子返回 None（平台无自动取媒体路线）→ 既有 needs_file 语义不变。"""
    install_deep_ffmpeg_fakes(monkeypatch)
    seed = seed_imported_video(tmp_path, with_media=False)

    outcome = _run_with_fetcher(seed, DeepFakeProvider(), lambda conn, rid: None)

    assert outcome.state == "needs_file"
    assert outcome.error_category == "needs_file"


def test_expand_blob_segments_splits_untimestamped_giant():
    """P11：无时间戳超长段（oMLX 偶发单坨整条音频）按句切分；
    有时间戳或健康长度的段原样；时间戳继承父段（不编造）。"""
    from siftark.asr.deep_read import _BLOB_SPLIT_MAX_CHARS, _expand_blob_segments

    blob_text = "第一句话内容。" * 200  # 远超粒度上限
    segs = [
        {"start_ms": None, "end_ms": None, "text": blob_text},
        {"start_ms": 0, "end_ms": 5000, "text": "健康短段"},
    ]
    out = _expand_blob_segments(segs)
    assert len(out) > 2  # 大坨被切开
    assert all(s["text"] for s in out)
    # 切分段时间戳继承父段（None 保持 None，绝不编造）
    split = [s for s in out if s["text"] != "健康短段"]
    assert all(s["start_ms"] is None and s["end_ms"] is None for s in split)
    # 健康段原样保留
    assert out[-1]["text"] == "健康短段" and out[-1]["start_ms"] == 0
    # 切分粒度受控
    assert all(len(s["text"]) <= _BLOB_SPLIT_MAX_CHARS * 2 for s in split)


def test_expand_blob_segments_healthy_passthrough():
    from siftark.asr.deep_read import _expand_blob_segments

    segs = [
        {"start_ms": 1000, "end_ms": 9000, "text": "有时间戳的段不切，哪怕长。" * 50},
        {"start_ms": None, "end_ms": None, "text": "短的无时间戳段也不切。"},
    ]
    assert _expand_blob_segments(segs) == segs


def test_media_fetcher_not_called_when_media_exists(monkeypatch, tmp_path) -> None:
    """已有登记媒体 → 钩子零调用（授权经济：不为已有媒体多花请求）。"""
    install_deep_ffmpeg_fakes(monkeypatch)
    seed = seed_imported_video(tmp_path)  # with_media=True
    called: list[str] = []

    def spy_fetcher(conn, rid):
        called.append(rid)
        return None

    outcome = _run_with_fetcher(seed, DeepFakeProvider(), spy_fetcher)

    assert outcome.state == "completed"
    assert called == []
