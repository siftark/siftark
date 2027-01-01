"""深读 × 媒体保留快照（R02-T11，R01-12 回归）：全离线集成。

R01-12 旧行为（必须不再出现）：approve keep_media=True 后 jobs.permissions
快照不含该选择，deep_read 仍只读全局 media_retention.keep_audio。

目标行为：persist_media_choice 写入的 keep_media 快照在执行期生效——
保留与不保留两条路径都按选择执行；保留资产位于 objects/（非 cache）且
登记完整（MIME/bytes/SHA256）；原用户文件不动、临时 WAV 按策略独立
清理；结算失败准确上报；重跑幂等且不再触发媒体获取。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from deeplib import (
    DeepFakeProvider,
    install_deep_ffmpeg_fakes,
    seed_awaiting_job,
    seed_imported_video,
)

from siftark.asr.deep_read import run_deep_read
from siftark.jobs import JobState
from siftark.media.retention import (
    KIND_AUDIO,
    KIND_VIDEO,
    MediaChoice,
    persist_media_choice,
    settle_media_retention,
)
from siftark.policy.default import DEFAULT_POLICY_DICT
from siftark.policy.engine import Policy


def _run(seed, provider, **overrides):
    kwargs = dict(
        library_root=seed.library_root,
        policy=seed.policy,
        provider=provider,
        resource_id=seed.resource_id,
    )
    kwargs.update(overrides)
    return run_deep_read(seed.conn, seed.queue, seed.job_id, **kwargs)


def _capture_dir(seed) -> Path:
    return seed.library_root / "objects" / seed.resource_id / "captures" / seed.capture_id


def _manifest(seed) -> dict:
    path = seed.library_root / "objects" / seed.resource_id / "manifest.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _media_rows(seed):
    return seed.conn.execute(
        "SELECT kind, path, mime, bytes, sha256 FROM artifacts "
        "WHERE capture_id=? AND kind IN ('audio','video','video_cache')",
        (seed.capture_id,),
    ).fetchall()


def _grant_and_choose(seed, *, keep_audio: bool, keep_video: bool) -> None:
    """approve 语义的最小等价：批 asr + 持久化媒体选择（接线由主控落）。"""
    seed.queue.set_permissions(seed.job_id, {"asr": True})
    persist_media_choice(seed.conn, seed.job_id, keep_audio, keep_video)


# ------------------------------------------------------------------ 保留路径


def test_snapshot_keep_both_migrates_video_and_wav(monkeypatch, tmp_path) -> None:
    install_deep_ffmpeg_fakes(monkeypatch)
    seed = seed_imported_video(tmp_path)
    _grant_and_choose(seed, keep_audio=True, keep_video=True)

    outcome = _run(seed, DeepFakeProvider())

    assert outcome.state == "completed"
    assert set(outcome.kept_media) == {
        f"captures/{seed.capture_id}/source-video.mp4",
        f"captures/{seed.capture_id}/audio-{seed.capture_id}.wav",
    }
    cap = _capture_dir(seed)
    assert (cap / "source-video.mp4").read_bytes() == b"FAKE-MEDIA-BYTES-FOR-DEEP-READ"
    wav_bytes = (cap / f"audio-{seed.capture_id}.wav").read_bytes()
    assert wav_bytes == b"RIFF-fake-wav-bytes"

    # 保留资产在 objects（非 cache）；cache 源已消解
    assert not seed.media_path.exists()
    wav_cache = (
        seed.library_root / "cache" / "media" / seed.resource_id / f"audio-{seed.capture_id}.wav"
    )
    assert not wav_cache.exists()

    # 登记完整：kind=audio|video、MIME、bytes、SHA256 与盘上一致
    rows = {r["kind"]: r for r in _media_rows(seed)}
    assert set(rows) == {KIND_VIDEO, KIND_AUDIO}
    video_row = rows[KIND_VIDEO]
    assert video_row["path"] == f"captures/{seed.capture_id}/source-video.mp4"
    assert video_row["mime"] == "video/mp4"
    assert video_row["bytes"] == len(b"FAKE-MEDIA-BYTES-FOR-DEEP-READ")
    assert video_row["sha256"] == hashlib.sha256(
        b"FAKE-MEDIA-BYTES-FOR-DEEP-READ"
    ).hexdigest()
    audio_row = rows[KIND_AUDIO]
    assert audio_row["mime"] == "audio/wav"
    assert audio_row["bytes"] == len(b"RIFF-fake-wav-bytes")
    # manifest 声明保留资产（资料包一致性）
    kept_paths = {a["path"] for a in _manifest(seed)["artifacts"]}
    assert set(outcome.kept_media) <= kept_paths
    # 转写成果照常（保留结算不影响正文链路）
    assert outcome.documents_n == 3
    assert outcome.coverage_mode == "local_transcript"


def test_snapshot_keep_audio_only_leaves_video_in_cache(monkeypatch, tmp_path) -> None:
    install_deep_ffmpeg_fakes(monkeypatch)
    seed = seed_imported_video(tmp_path)
    _grant_and_choose(seed, keep_audio=True, keep_video=False)

    outcome = _run(seed, DeepFakeProvider())

    assert outcome.state == "completed"
    assert outcome.kept_media == (f"captures/{seed.capture_id}/audio-{seed.capture_id}.wav",)
    assert seed.media_path.is_file()  # 视频未选保留：cache 原样不动
    assert seed.media_path.read_bytes() == b"FAKE-MEDIA-BYTES-FOR-DEEP-READ"
    kinds = {r["kind"] for r in _media_rows(seed)}
    assert KIND_VIDEO not in kinds and "video_cache" in kinds


def test_snapshot_keep_video_only_cleans_wav_and_migrates_video(monkeypatch, tmp_path) -> None:
    """ASR 临时 WAV 与原媒体分开清理：keep_video 不隐含保留音频。"""
    install_deep_ffmpeg_fakes(monkeypatch)
    seed = seed_imported_video(tmp_path)
    _grant_and_choose(seed, keep_audio=False, keep_video=True)

    outcome = _run(seed, DeepFakeProvider())

    assert outcome.state == "completed"
    assert outcome.kept_media == (f"captures/{seed.capture_id}/source-video.mp4",)
    wav_cache = (
        seed.library_root / "cache" / "media" / seed.resource_id / f"audio-{seed.capture_id}.wav"
    )
    assert not wav_cache.exists()  # 临时 WAV 按策略清理（独立轨道）
    assert (_capture_dir(seed) / "source-video.mp4").is_file()
    assert not seed.media_path.exists()


def test_snapshot_keep_audio_with_audio_media_migrates_m4a(monkeypatch, tmp_path) -> None:
    install_deep_ffmpeg_fakes(monkeypatch)
    seed = seed_imported_video(tmp_path, media_suffix=".m4a")
    _grant_and_choose(seed, keep_audio=True, keep_video=True)

    outcome = _run(seed, DeepFakeProvider())

    assert outcome.state == "completed"
    # 音频媒体 + keep_video：不猜意图不下载视频，只迁已有的音频
    assert outcome.kept_media == (f"captures/{seed.capture_id}/source-video.m4a",)
    row = seed.conn.execute(
        "SELECT mime, bytes FROM artifacts WHERE capture_id=? AND kind='audio'",
        (seed.capture_id,),
    ).fetchone()
    assert row["mime"] == "audio/mp4"
    assert row["bytes"] == len(b"FAKE-MEDIA-BYTES-FOR-DEEP-READ")


# ------------------------------------------------------------------ 不保留路径


def test_snapshot_keep_nothing_follows_choice(monkeypatch, tmp_path) -> None:
    """明确选择全不保留：临时 WAV 清、媒体/历史 cache/登记行全不动。"""
    install_deep_ffmpeg_fakes(monkeypatch)
    seed = seed_imported_video(tmp_path)
    _grant_and_choose(seed, keep_audio=False, keep_video=False)

    outcome = _run(seed, DeepFakeProvider())

    assert outcome.state == "completed"
    assert outcome.kept_media == ()
    wav_cache = (
        seed.library_root / "cache" / "media" / seed.resource_id / f"audio-{seed.capture_id}.wav"
    )
    assert not wav_cache.exists()  # 本次临时文件清理
    assert seed.media_path.is_file()  # cache 媒体不动（不批量删历史 cache）
    rows = _media_rows(seed)
    assert [r["kind"] for r in rows] == ["video_cache"]  # 旧行不误删


def test_no_choice_falls_back_to_global_policy(monkeypatch, tmp_path) -> None:
    """无 keep_media 键（旧任务/未走 approve 选择）→ 全局 media_retention。"""
    install_deep_ffmpeg_fakes(monkeypatch)
    seed = seed_imported_video(tmp_path)  # 默认 policy：keep_audio/keep_video 均 False
    seed.queue.set_permissions(seed.job_id, {"asr": True})

    outcome = _run(seed, DeepFakeProvider())

    assert outcome.state == "completed"
    assert outcome.kept_media == ()
    assert seed.media_path.is_file()


# ------------------------------------------------------------------ 失败如实


def test_retention_settlement_failure_lands_retryable(monkeypatch, tmp_path) -> None:
    """磁盘不足/复制失败 → retryable_failure(internal_error)，转写成果保留。"""
    install_deep_ffmpeg_fakes(monkeypatch)
    seed = seed_imported_video(tmp_path)
    _grant_and_choose(seed, keep_audio=False, keep_video=True)

    def boom(*args, **kwargs):
        raise OSError("mocked disk full during migration")

    monkeypatch.setattr(
        "siftark.media.retention._atomic_stream_copy", boom
    )
    outcome = _run(seed, DeepFakeProvider())

    assert outcome.state == "retryable_failure"
    assert outcome.error_category == "internal_error"  # 封闭集
    assert outcome.documents_n == 3  # 转写成果已安全落库（结算失败不毁正文）
    assert outcome.transcript_artifacts  # 产物在
    assert outcome.kept_media == ()
    job = seed.queue.get(seed.job_id)
    assert job.state is JobState.RETRYABLE_FAILURE
    assert job.last_error == "internal_error"
    assert seed.media_path.is_file()  # 源未动（迁移失败不丢媒体）


# ------------------------------------------------------------------ 幂等重跑


def test_rerun_after_migration_uses_migrated_media_no_refetch(monkeypatch, tmp_path) -> None:
    """迁入后再深读：objects 资产直接可用，媒体钩子零调用，登记不叠加。"""
    install_deep_ffmpeg_fakes(monkeypatch)
    seed = seed_imported_video(tmp_path)
    _grant_and_choose(seed, keep_audio=False, keep_video=True)
    first = _run(seed, DeepFakeProvider())
    assert first.state == "completed"
    rows_after_first = _media_rows(seed)

    seed.job_id = seed_awaiting_job(seed)
    _grant_and_choose(seed, keep_audio=False, keep_video=True)
    called: list[str] = []

    def spy_fetcher(conn, rid):
        called.append(rid)
        return None

    second = _run(seed, DeepFakeProvider(), media_fetcher=spy_fetcher)

    assert second.state == "completed"
    assert called == []  # 已迁入的 kind=video 资产被定位（双语义解析），无需补取
    assert second.kept_media == ()  # 已是本 capture 资产：幂等跳过
    assert _media_rows(seed) == rows_after_first  # 登记不叠加
    manifest_paths = [a["path"] for a in _manifest(seed)["artifacts"]]
    assert len(manifest_paths) == len(set(manifest_paths))  # manifest 无重复声明


def test_choice_overrides_global_policy(monkeypatch, tmp_path) -> None:
    """快照优先于全局：全局 keep_video=True 但快照选不保留 → 不迁入。"""
    import dataclasses

    from siftark.policy.engine import MediaRetention

    install_deep_ffmpeg_fakes(monkeypatch)
    policy = dataclasses.replace(
        Policy.from_dict(DEFAULT_POLICY_DICT),
        media_retention=MediaRetention(keep_audio=False, keep_video=True),
    )
    seed = seed_imported_video(tmp_path, policy=policy)
    _grant_and_choose(seed, keep_audio=False, keep_video=False)

    outcome = _run(seed, DeepFakeProvider())

    assert outcome.state == "completed"
    assert outcome.kept_media == ()
    assert seed.media_path.is_file()


def test_settle_direct_on_seed_library_matches_deep_read_semantics(tmp_path) -> None:
    """settle_media_retention 独立可用（CLI/维护入口形态）：同一套语义。"""
    seed = seed_imported_video(tmp_path)
    wav = (
        seed.library_root
        / "cache"
        / "media"
        / seed.resource_id
        / f"audio-{seed.capture_id}.wav"
    )
    wav.write_bytes(b"RIFF-x")

    records = settle_media_retention(
        seed.conn,
        library_root=seed.library_root,
        resource_id=seed.resource_id,
        capture_id=seed.capture_id,
        media_path=seed.media_path,
        media_kind="video",
        extracted_wav=wav,
        choice=MediaChoice(keep_audio=True, keep_video=True),
    )

    assert {r.kind for r in records} == {KIND_VIDEO, KIND_AUDIO}
    stored = json.loads(seed.queue.get(seed.job_id).permissions)
    assert "keep_media" not in stored  # settle 不改快照（选择持久化是独立动作）
