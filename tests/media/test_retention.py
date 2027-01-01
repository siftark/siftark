"""media/retention（R02-T11）：选择持久化 + 保留资产化 + 旧 cache dry-run。

全离线：tmp 库根、假媒体字节文件、零网络。验收口径（任务卡 T11 +
r01-acceptance-map R01-12）：

- persist_media_choice 读-改-写增键 keep_media（不经 dataclass 往返，
  既有未知键不丢）；
- 选择保留的已取得媒体原子迁入 ``objects/<rid>/captures/<cid>/``（非
  cache），登记 artifacts(kind=audio|video, mime/bytes/sha256)，manifest
  同步声明；cache 源文件与旧 artifacts 行随之消解；
- 用户导入源文件（库外原件）绝不动；
- 未选保留 = 无迁入、无删除（本次临时 WAV 清理属 deep_read 执行期）；
- 磁盘不足/复制失败 → MediaRetentionError(internal_error)（封闭集）；
- 旧 cache 疑似长期媒体 dry-run 只列不动；
- 保留资产进备份（objects/ 在备份内、cache/ 排除）且哈希一致。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from medialib import artifact_rows, seed_media_library, sha256_bytes

from siftark.drill.backup import backup_library
from siftark.jobs import JobNotFound
from siftark.media.retention import (
    KIND_AUDIO,
    KIND_VIDEO,
    MediaChoice,
    MediaRetentionError,
    dry_run_long_lived_cache_media,
    persist_media_choice,
    read_media_choice,
    settle_media_retention,
    strip_keep_media,
)

VIDEO = "video"
AUDIO = "audio"


def _capture_dir(seed) -> Path:
    return seed.library_root / "objects" / seed.resource_id / "captures" / seed.capture_id


def _manifest(seed) -> dict:
    path = seed.library_root / "objects" / seed.resource_id / "manifest.json"
    return json.loads(path.read_text(encoding="utf-8"))


# ------------------------------------------------------------------ 选择持久化


def test_persist_media_choice_writes_keep_media_and_keeps_scopes(tmp_path) -> None:
    seed = seed_media_library(tmp_path)
    seed.queue.set_permissions(seed.job_id, {"asr": True})

    doc = persist_media_choice(seed.conn, seed.job_id, True, False)

    assert doc["keep_media"] == {"keep_audio": True, "keep_video": False}
    assert doc["asr"] is True and doc["vision"] is False and doc["cloud_processing"] is False
    stored = json.loads(seed.queue.get(seed.job_id).permissions)
    assert stored["keep_media"] == {"keep_audio": True, "keep_video": False}
    # 再写一次覆盖为新选择（任务快照与显示一致）
    persist_media_choice(seed.conn, seed.job_id, False, True)
    stored = json.loads(seed.queue.get(seed.job_id).permissions)
    assert stored["keep_media"] == {"keep_audio": False, "keep_video": True}


def test_persist_media_choice_rmw_preserves_unknown_keys(tmp_path) -> None:
    """读-改-写不经 dataclass 往返：快照里未来的新键不丢（契约 §1.1）。"""
    seed = seed_media_library(tmp_path)
    future = {"asr": False, "vision": False, "cloud_processing": False, "future_scope": True}
    seed.conn.execute(
        "UPDATE jobs SET permissions=? WHERE job_id=?",
        (json.dumps(future), seed.job_id),
    )
    seed.conn.commit()

    persist_media_choice(seed.conn, seed.job_id, True, True)

    stored = json.loads(seed.queue.get(seed.job_id).permissions)
    assert stored["future_scope"] is True  # 未知键原样保留
    assert stored["keep_media"] == {"keep_audio": True, "keep_video": True}


def test_persist_media_choice_unknown_job_raises(tmp_path) -> None:
    seed = seed_media_library(tmp_path)
    with pytest.raises(JobNotFound):
        persist_media_choice(seed.conn, "01JZZZZZZZZZZZZZZZZZZZZZZZZ", True, True)


def test_persist_media_choice_corrupt_json_raises(tmp_path) -> None:
    seed = seed_media_library(tmp_path)
    seed.conn.execute(
        "UPDATE jobs SET permissions='{not json' WHERE job_id=?", (seed.job_id,)
    )
    seed.conn.commit()
    with pytest.raises(ValueError):
        persist_media_choice(seed.conn, seed.job_id, True, True)


def test_persist_media_choice_rejects_non_bool(tmp_path) -> None:
    seed = seed_media_library(tmp_path)
    with pytest.raises(TypeError):
        persist_media_choice(seed.conn, seed.job_id, "yes", False)  # type: ignore[arg-type]


# ------------------------------------------------------------ 快照读取与拆分


def test_read_media_choice_none_when_absent(tmp_path) -> None:
    seed = seed_media_library(tmp_path)
    assert read_media_choice(seed.queue.get(seed.job_id).permissions) is None


def test_read_media_choice_roundtrip(tmp_path) -> None:
    seed = seed_media_library(tmp_path)
    persist_media_choice(seed.conn, seed.job_id, True, False)
    choice = read_media_choice(seed.queue.get(seed.job_id).permissions)
    assert choice == MediaChoice(keep_audio=True, keep_video=False)


@pytest.mark.parametrize(
    "bad",
    [
        '{"keep_media": null}',
        '{"keep_media": true}',
        '{"keep_media": {"keep_audio": true}}',
        '{"keep_media": {"keep_audio": true, "keep_video": "no", "extra": 1}}',
        '{"keep_media": {"keep_audio": 1, "keep_video": false}}',
        '{"keep_media": {"keep_audio": true, "keep_video": false, "extra": true}}',
        "[]",
    ],
)
def test_read_media_choice_invalid_shapes_raise(bad: str) -> None:
    with pytest.raises(ValueError):
        read_media_choice(bad)


def test_strip_keep_media_removes_only_that_key() -> None:
    doc = {"asr": True, "vision": False, "cloud_processing": False, "keep_media": {"x": 1}}
    scopes = strip_keep_media(doc)
    assert scopes == {"asr": True, "vision": False, "cloud_processing": False}
    assert "keep_media" in doc  # 原 dict 不被篡改


# ------------------------------------------------------------------ 保留资产化


def test_settle_video_keep_both_migrates_video_and_wav(tmp_path) -> None:
    seed = seed_media_library(tmp_path)
    wav = seed.library_root / "cache" / "media" / seed.resource_id / f"audio-{seed.capture_id}.wav"
    wav.parent.mkdir(parents=True, exist_ok=True)
    wav.write_bytes(b"RIFF-extracted-wav")

    records = settle_media_retention(
        seed.conn,
        library_root=seed.library_root,
        resource_id=seed.resource_id,
        capture_id=seed.capture_id,
        media_path=seed.media_path,
        media_kind=VIDEO,
        extracted_wav=wav,
        choice=MediaChoice(keep_audio=True, keep_video=True),
    )

    cap = _capture_dir(seed)
    assert len(records) == 2
    by_kind = {r.kind: r for r in records}
    # 视频资产：objects 内、非 cache、登记完整（MIME/bytes/SHA256）
    video_rec = by_kind[KIND_VIDEO]
    assert video_rec.path == f"captures/{seed.capture_id}/source-video.mp4"
    assert (cap / "source-video.mp4").read_bytes() == b"FAKE-MEDIA-BYTES-FOR-RETENTION"
    assert video_rec.mime == "video/mp4"
    assert video_rec.bytes == len(b"FAKE-MEDIA-BYTES-FOR-RETENTION")
    assert video_rec.sha256 == sha256_bytes(b"FAKE-MEDIA-BYTES-FOR-RETENTION")
    # 提取 wav 独立资产化（原媒体与 ASR 临时 WAV 分开处理）
    audio_rec = by_kind[KIND_AUDIO]
    assert audio_rec.path == f"captures/{seed.capture_id}/audio-{seed.capture_id}.wav"
    assert (cap / f"audio-{seed.capture_id}.wav").read_bytes() == b"RIFF-extracted-wav"

    # cache 源文件已消解（迁入=移动）；旧 artifacts 行（指向 cache 路径）删除
    assert not seed.media_path.exists()
    assert not wav.exists()
    rows = artifact_rows(seed.conn, seed.capture_id)
    assert {(r["kind"], r["path"].split("/")[-1]) for r in rows} == {
        (KIND_VIDEO, "source-video.mp4"),
        (KIND_AUDIO, f"audio-{seed.capture_id}.wav"),
    }
    for r in rows:
        assert not r["path"].startswith("cache/")
        assert r["bytes"] > 0 and len(r["sha256"]) == 64

    # manifest 声明两条媒体 artifacts（资料包一致性）
    manifest = _manifest(seed)
    assert {a["kind"] for a in manifest["artifacts"]} == {KIND_VIDEO, KIND_AUDIO}
    for a in manifest["artifacts"]:
        assert a["path"].startswith(f"captures/{seed.capture_id}/")
        assert a["bytes"] > 0


def test_settle_video_keep_audio_only_migrates_wav_not_video(tmp_path) -> None:
    seed = seed_media_library(tmp_path)
    wav = seed.library_root / "cache" / "media" / seed.resource_id / f"audio-{seed.capture_id}.wav"
    wav.write_bytes(b"RIFF-extracted-wav")

    records = settle_media_retention(
        seed.conn,
        library_root=seed.library_root,
        resource_id=seed.resource_id,
        capture_id=seed.capture_id,
        media_path=seed.media_path,
        media_kind=VIDEO,
        extracted_wav=wav,
        choice=MediaChoice(keep_audio=True, keep_video=False),
    )

    assert [r.kind for r in records] == [KIND_AUDIO]
    cap = _capture_dir(seed)
    assert (cap / f"audio-{seed.capture_id}.wav").is_file()
    assert seed.media_path.is_file()  # 视频未选保留：cache 原样（不删不动）
    rows = artifact_rows(seed.conn, seed.capture_id)
    kinds = {r["kind"] for r in rows}
    assert KIND_VIDEO not in kinds
    assert "video_cache" in kinds  # 旧 cache 行不误删


def test_settle_audio_media_keep_audio_migrates_file(tmp_path) -> None:
    seed = seed_media_library(
        tmp_path, media_name="audio-track.m4a", media_kind="audio",
        media_bytes=b"FAKE-M4A-AUDIO",
    )

    records = settle_media_retention(
        seed.conn,
        library_root=seed.library_root,
        resource_id=seed.resource_id,
        capture_id=seed.capture_id,
        media_path=seed.media_path,
        media_kind=AUDIO,
        extracted_wav=None,
        choice=MediaChoice(keep_audio=True, keep_video=True),
    )

    # keep_video=True 但只取得了音频：不猜用户意图、不触发新下载
    assert [r.kind for r in records] == [KIND_AUDIO]
    cap = _capture_dir(seed)
    kept = cap / "audio-track.m4a"
    assert kept.read_bytes() == b"FAKE-M4A-AUDIO"
    rec = records[0]
    assert rec.mime == "audio/mp4"
    assert rec.sha256 == sha256_bytes(b"FAKE-M4A-AUDIO")
    assert not seed.media_path.exists()
    assert artifact_rows(seed.conn, seed.capture_id)[0]["kind"] == KIND_AUDIO


def test_settle_no_choice_of_keeps_is_noop(tmp_path) -> None:
    """未选保留：无迁入、无删除（本次临时文件清理属 deep_read 执行期）。"""
    seed = seed_media_library(tmp_path)
    before = artifact_rows(seed.conn)

    records = settle_media_retention(
        seed.conn,
        library_root=seed.library_root,
        resource_id=seed.resource_id,
        capture_id=seed.capture_id,
        media_path=seed.media_path,
        media_kind=VIDEO,
        extracted_wav=None,
        choice=MediaChoice(keep_audio=False, keep_video=False),
    )

    assert records == ()
    assert seed.media_path.is_file()
    assert artifact_rows(seed.conn) == before
    assert not _capture_dir(seed).exists()


def test_settle_user_source_file_outside_library_untouched(tmp_path) -> None:
    """用户导入源文件（库外原件）绝不动：只迁入库内 cache 副本。"""
    user_file = tmp_path / "user-home" / "我的原视频.mp4"
    user_file.parent.mkdir(parents=True)
    user_file.write_bytes(b"USER-ORIGINAL-BYTES")
    seed = seed_media_library(tmp_path, media_bytes=b"USER-ORIGINAL-BYTES")
    assert seed.media_path.read_bytes() == b"USER-ORIGINAL-BYTES"

    settle_media_retention(
        seed.conn,
        library_root=seed.library_root,
        resource_id=seed.resource_id,
        capture_id=seed.capture_id,
        media_path=seed.media_path,
        media_kind=VIDEO,
        extracted_wav=None,
        choice=MediaChoice(keep_audio=False, keep_video=True),
    )

    assert user_file.read_bytes() == b"USER-ORIGINAL-BYTES"
    assert user_file.is_file()
    assert not seed.media_path.exists()  # cache 副本已迁入


def test_settle_unsafe_filename_sanitized(tmp_path) -> None:
    """非 ASCII 文件名（layout 安全正则拒绝）→ 生成安全名并保留安全后缀。"""
    seed = seed_media_library(tmp_path, media_name="我的视频.mp4")

    records = settle_media_retention(
        seed.conn,
        library_root=seed.library_root,
        resource_id=seed.resource_id,
        capture_id=seed.capture_id,
        media_path=seed.media_path,
        media_kind=VIDEO,
        extracted_wav=None,
        choice=MediaChoice(keep_audio=False, keep_video=True),
    )

    rec = records[0]
    assert rec.path.startswith(f"captures/{seed.capture_id}/kept-")
    assert rec.path.endswith(".mp4")
    kept = _capture_dir(seed) / Path(rec.path).name
    assert kept.is_file()
    manifest_paths = {a["path"] for a in _manifest(seed)["artifacts"]}
    assert rec.path in manifest_paths  # manifest 安全校验通过（安全段名）


def test_settle_idempotent_second_run_no_duplicates(tmp_path) -> None:
    seed = seed_media_library(tmp_path)

    settle_media_retention(
        seed.conn,
        library_root=seed.library_root,
        resource_id=seed.resource_id,
        capture_id=seed.capture_id,
        media_path=seed.media_path,
        media_kind=VIDEO,
        extracted_wav=None,
        choice=MediaChoice(keep_audio=False, keep_video=True),
    )
    cap = _capture_dir(seed)
    kept_file = cap / "source-video.mp4"
    sha_before = sha256_bytes(kept_file.read_bytes())

    # 二跑：media 已是本 capture 资料包内资产（幂等跳过，不再迁入）
    migrated = cap / "source-video.mp4"
    second = settle_media_retention(
        seed.conn,
        library_root=seed.library_root,
        resource_id=seed.resource_id,
        capture_id=seed.capture_id,
        media_path=migrated,
        media_kind=VIDEO,
        extracted_wav=None,
        choice=MediaChoice(keep_audio=False, keep_video=True),
    )

    assert second == ()
    assert sha256_bytes(kept_file.read_bytes()) == sha_before
    assert kept_file.read_bytes() == b"FAKE-MEDIA-BYTES-FOR-RETENTION"
    rows = artifact_rows(seed.conn, seed.capture_id)
    assert len(rows) == 1
    assert len(_manifest(seed)["artifacts"]) == 1


def test_settle_does_not_duplicate_asset_across_captures(tmp_path) -> None:
    """媒体已是旧 capture 的保留资产、新 capture 再结算 → 不跨 capture
    复制重复资产（迁入只在 cache→objects 方向发生）。"""
    from siftark.jobs.ulid import new_ulid

    seed = seed_media_library(tmp_path)
    first = settle_media_retention(
        seed.conn,
        library_root=seed.library_root,
        resource_id=seed.resource_id,
        capture_id=seed.capture_id,
        media_path=seed.media_path,
        media_kind=VIDEO,
        extracted_wav=None,
        choice=MediaChoice(keep_audio=False, keep_video=True),
    )
    old_asset = seed.library_root / "objects" / seed.resource_id / first[0].path

    # 新 capture（refetch 形态）：同一资源、无自有媒体
    new_cid = new_ulid()
    seed.conn.execute(
        "INSERT INTO captures (capture_id, resource_id, submitted_url, resolved_page_url, "
        "captured_at, access_state, adapter, adapter_revision, coverage_mode, "
        "coverage_complete, missing, published_at, dir) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            new_cid, seed.resource_id, "https://example.com/refetch", None,
            "2026-10-07T00:00:00Z", "public", "web", "r",
            "metadata_only", 0, "[]", None,
            f"objects/{seed.resource_id}/captures/{new_cid}",
        ),
    )
    seed.conn.commit()

    second = settle_media_retention(
        seed.conn,
        library_root=seed.library_root,
        resource_id=seed.resource_id,
        capture_id=new_cid,
        media_path=old_asset,
        media_kind=VIDEO,
        extracted_wav=None,
        choice=MediaChoice(keep_audio=False, keep_video=True),
    )

    assert second == ()
    new_cap = seed.library_root / "objects" / seed.resource_id / "captures" / new_cid
    assert not new_cap.exists() or not any(new_cap.iterdir())  # 无重复副本
    assert old_asset.is_file()  # 旧资产原位
    rows = seed.conn.execute(
        "SELECT path FROM artifacts WHERE kind='video'"
    ).fetchall()
    assert len(rows) == 1  # 只有一条资产行（旧 capture 的）


def test_settle_missing_source_skips(tmp_path) -> None:
    """源文件不在盘上（如实跳过，不编造资产）；既有行不动。"""
    seed = seed_media_library(tmp_path, with_media=False)
    before = artifact_rows(seed.conn, seed.capture_id)

    records = settle_media_retention(
        seed.conn,
        library_root=seed.library_root,
        resource_id=seed.resource_id,
        capture_id=seed.capture_id,
        media_path=seed.media_path,
        media_kind=VIDEO,
        extracted_wav=None,
        choice=MediaChoice(keep_audio=False, keep_video=True),
    )

    assert records == ()
    assert artifact_rows(seed.conn, seed.capture_id) == before


# ------------------------------------------------------ 失败如实（封闭集类别）


def test_settle_copy_failure_raises_internal_error(tmp_path, monkeypatch) -> None:
    seed = seed_media_library(tmp_path)
    before_rows = artifact_rows(seed.conn, seed.capture_id)
    monkeypatch.setattr(
        "siftark.media.retention.os.replace",
        lambda *a, **k: (_ for _ in ()).throw(OSError("mocked replace failure")),
    )

    with pytest.raises(MediaRetentionError) as excinfo:
        settle_media_retention(
            seed.conn,
            library_root=seed.library_root,
            resource_id=seed.resource_id,
            capture_id=seed.capture_id,
            media_path=seed.media_path,
            media_kind=VIDEO,
            extracted_wav=None,
            choice=MediaChoice(keep_audio=False, keep_video=True),
        )

    assert excinfo.value.category == "internal_error"  # ERROR_CATEGORIES 封闭集
    # 失败不留半成品登记（无新行、无 .tmp 残留）；既有行不动
    assert artifact_rows(seed.conn, seed.capture_id) == before_rows
    cap = _capture_dir(seed)
    assert not cap.exists() or not any(cap.glob(".tmp-*"))
    assert seed.media_path.is_file()  # 源文件不受复制失败影响


def test_settle_disk_full_maps_to_internal_error(tmp_path, monkeypatch) -> None:
    import errno

    seed = seed_media_library(tmp_path)

    def no_space(self, mode="r", *args, **kwargs):
        raise OSError(errno.ENOSPC, "mocked no space left on device")

    monkeypatch.setattr(Path, "open", no_space)

    with pytest.raises(MediaRetentionError) as excinfo:
        settle_media_retention(
            seed.conn,
            library_root=seed.library_root,
            resource_id=seed.resource_id,
            capture_id=seed.capture_id,
            media_path=seed.media_path,
            media_kind=VIDEO,
            extracted_wav=None,
            choice=MediaChoice(keep_audio=False, keep_video=True),
        )

    assert excinfo.value.category == "internal_error"


def test_media_retention_error_rejects_unknown_category() -> None:
    with pytest.raises(ValueError):
        MediaRetentionError("disk_full_not_in_closed_set")


# ------------------------------------------------- 旧 cache 疑似长期媒体 dry-run


def test_dry_run_lists_existing_cache_media_only_readonly(tmp_path) -> None:
    from siftark.jobs.ulid import new_ulid

    seed = seed_media_library(tmp_path)
    # 同库再播一个文件已缺失的 cache 行（清单只列盘上存在的）
    gone_rel = f"cache/media/{seed.resource_id}/gone.mp4"
    seed.conn.execute(
        "INSERT INTO artifacts (artifact_id, capture_id, kind, path, mime, bytes, sha256) "
        "VALUES (?,?,?,?,?,?,?)",
        (
            new_ulid(),
            seed.capture_id,
            "video_cache",
            gone_rel,
            "video/mp4",
            10,
            sha256_bytes(b"0123456789"),
        ),
    )
    seed.conn.commit()
    media_stat_before = seed.media_path.stat()

    items = dry_run_long_lived_cache_media(seed.conn, seed.library_root)

    paths = {i.path for i in items}
    assert seed.media_rel in paths
    assert gone_rel not in paths  # 盘上不存在 → 不列
    item = next(i for i in items if i.path == seed.media_rel)
    assert item.resource_id == seed.resource_id
    assert item.capture_id == seed.capture_id
    assert item.kind == "video_cache"
    assert item.bytes == seed.media_path.stat().st_size

    # dry-run 只列不动：库与文件原样
    assert len(artifact_rows(seed.conn)) == 2
    assert seed.media_path.stat().st_mtime == media_stat_before.st_mtime
    assert seed.media_path.is_file()


def test_dry_run_excludes_assets_in_objects(tmp_path) -> None:
    """已迁入 objects 的保留资产不是 cache 疑似长期媒体。"""
    seed = seed_media_library(tmp_path)
    settle_media_retention(
        seed.conn,
        library_root=seed.library_root,
        resource_id=seed.resource_id,
        capture_id=seed.capture_id,
        media_path=seed.media_path,
        media_kind=VIDEO,
        extracted_wav=None,
        choice=MediaChoice(keep_audio=False, keep_video=True),
    )

    items = dry_run_long_lived_cache_media(seed.conn, seed.library_root)

    assert items == []


# ------------------------------------------------------------ 备份资产边界


def test_kept_media_survives_backup_with_identical_hash(tmp_path) -> None:
    """保留资产在 objects/ 内 → 自动进备份（cache/ 排除）且哈希一致。"""
    seed = seed_media_library(tmp_path)
    records = settle_media_retention(
        seed.conn,
        library_root=seed.library_root,
        resource_id=seed.resource_id,
        capture_id=seed.capture_id,
        media_path=seed.media_path,
        media_kind=VIDEO,
        extracted_wav=None,
        choice=MediaChoice(keep_audio=False, keep_video=True),
    )
    seed.conn.close()

    dest = tmp_path / "backup"
    backup_library(seed.library_root, dest)

    rec = records[0]
    backup_file = dest / "objects" / seed.resource_id / rec.path
    assert backup_file.is_file()
    assert sha256_bytes(backup_file.read_bytes()) == rec.sha256
    assert not (dest / "cache").exists()


# ------------------------------------------------- 幂等场景：同 capture 重跑


def test_settle_same_content_renamed_target_on_name_collision(tmp_path) -> None:
    """同名不同内容（同 capture 重新取得新码流）→ 新安全名，不覆盖旧资产。"""
    from siftark.jobs.ulid import new_ulid

    seed = seed_media_library(tmp_path, media_bytes=b"OLD-BITSTREAM")
    first = settle_media_retention(
        seed.conn,
        library_root=seed.library_root,
        resource_id=seed.resource_id,
        capture_id=seed.capture_id,
        media_path=seed.media_path,
        media_kind=VIDEO,
        extracted_wav=None,
        choice=MediaChoice(keep_audio=False, keep_video=True),
    )
    cap = _capture_dir(seed)
    old_file = cap / "source-video.mp4"
    assert old_file.read_bytes() == b"OLD-BITSTREAM"

    # 模拟同 capture 重新取得媒体：cache 出现同名新码流 + 新登记行
    seed.media_path.write_bytes(b"NEW-BITSTREAM")
    seed.conn.execute(
        "INSERT INTO artifacts (artifact_id, capture_id, kind, path, mime, bytes, sha256) "
        "VALUES (?,?,?,?,?,?,?)",
        (
            new_ulid(),
            seed.capture_id,
            "video_cache",
            seed.media_rel,
            "video/mp4",
            len(b"NEW-BITSTREAM"),
            sha256_bytes(b"NEW-BITSTREAM"),
        ),
    )
    seed.conn.commit()

    second = settle_media_retention(
        seed.conn,
        library_root=seed.library_root,
        resource_id=seed.resource_id,
        capture_id=seed.capture_id,
        media_path=seed.media_path,
        media_kind=VIDEO,
        extracted_wav=None,
        choice=MediaChoice(keep_audio=False, keep_video=True),
    )

    assert old_file.read_bytes() == b"OLD-BITSTREAM"  # 旧资产字节不动（铁律 4）
    assert first[0].path == f"captures/{seed.capture_id}/source-video.mp4"
    rec = second[0]
    assert rec.path != first[0].path
    assert "source-video-" in rec.path and rec.path.endswith(".mp4")
    new_file = seed.library_root / "objects" / seed.resource_id / rec.path
    assert new_file.read_bytes() == b"NEW-BITSTREAM"
    # 新旧两个资产行并存，指向 cache 的行全部消解
    rows = artifact_rows(seed.conn, seed.capture_id)
    assert not any(r["path"].startswith("cache/") for r in rows)
    assert len(rows) == 2
    manifest_paths = {a["path"] for a in _manifest(seed)["artifacts"]}
    assert {first[0].path, rec.path} <= manifest_paths


def test_settle_transaction_rolls_back_registration_on_failure(tmp_path, monkeypatch) -> None:
    """catalog 登记失败 → 事务回滚，不留半行（文件可能已迁入，重跑幂等收敛）。"""

    seed = seed_media_library(tmp_path)
    # 预置一行占用 artifact_id，让迁入 INSERT 撞主键（sqlite 原生失败路径）
    seed.conn.execute(
        "INSERT INTO artifacts (artifact_id, capture_id, kind, path, mime, bytes, sha256) "
        "VALUES ('COLLIDE', ?, 'video_cache', 'cache/media/x/dummy', 'video/mp4', 1, '0')",
        (seed.capture_id,),
    )
    seed.conn.commit()
    monkeypatch.setattr("siftark.media.retention.new_ulid", lambda: "COLLIDE")

    with pytest.raises(sqlite3.DatabaseError):
        settle_media_retention(
            seed.conn,
            library_root=seed.library_root,
            resource_id=seed.resource_id,
            capture_id=seed.capture_id,
            media_path=seed.media_path,
            media_kind=VIDEO,
            extracted_wav=None,
            choice=MediaChoice(keep_audio=False, keep_video=True),
        )

    monkeypatch.undo()
    rows = artifact_rows(seed.conn, seed.capture_id)
    kept = [r for r in rows if not r["path"].startswith("cache/")]
    assert kept == []  # 无半登记行
    # 旧 cache 行仍在（删除与插入同一事务，一起回滚）
    assert any(r["path"] == seed.media_rel for r in rows)
    # 重跑（主键不再撞）幂等收敛：登记补上、cache 行消解
    records = settle_media_retention(
        seed.conn,
        library_root=seed.library_root,
        resource_id=seed.resource_id,
        capture_id=seed.capture_id,
        media_path=seed.media_path,
        media_kind=VIDEO,
        extracted_wav=None,
        choice=MediaChoice(keep_audio=False, keep_video=True),
    )
    assert len(records) == 1
    rows = artifact_rows(seed.conn, seed.capture_id)
    assert not any(r["path"] == seed.media_rel for r in rows)
    assert len([r for r in rows if r["kind"] == "video"]) == 1
