"""tests/asr 深读测试共用基建：tmp 库根播种 + 假 provider + mock ffmpeg。

全离线：零网络、零真实 ffmpeg/ffprobe、零真实库根（library_root 一律
tmp_path 下）。播种形态对齐 WX-3（register_media_import 的落库形态）：
resources/captures/artifacts 最小行 + video_cache 引用（path 相对库根）+
manifest（artifacts 恒空，cache 不进 manifest）+ 停靠 awaiting_deep_read
的 job。
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

from siftark.asr.provider import AsrError, TranscriptResult, TranscriptSegment
from siftark.catalog import init_db
from siftark.jobs import JobQueue, JobState
from siftark.jobs.ulid import new_ulid
from siftark.objects.writer import CaptureWriter
from siftark.policy.default import DEFAULT_POLICY_DICT
from siftark.policy.engine import Policy, PolicyEngine

#: 假视频时长（秒）：2000s / max_seg 900s / overlap 2s → 三段硬切，与
#: test_longform 的 EXPECTED_SPANS 一致
MEDIA_DURATION_S = 2000.0

TEXTS = (
    "上半场我们讨论了货币政策的三个工具。",
    "下半场的话题转到财政赤字的可持续性。",
    "最后用五分钟总结今天的核心结论。",
)

#: 三段硬切的段起点（毫秒）：0 / 898s / 1796s
SEG_STARTS_MS = [0, 898_000, 1_796_000]


class DeepFakeProvider:
    """离线假 provider：脚本化返回固定段 / 指定段号抛 AsrError / 调用留档。"""

    provider_name = "fake"

    def __init__(
        self,
        texts: tuple[str, ...] = TEXTS,
        *,
        fail_indexes: frozenset[int] = frozenset(),
        model_id: str | None = "fake-asr-1",
    ) -> None:
        self.model_id = model_id
        self.texts = texts
        self.fail_indexes = fail_indexes
        self.calls: list[Path] = []

    def probe(self):  # AsrProvider 协议成员（深读路径不用，占位）
        raise AssertionError("deep_read 不应调用 probe")

    def transcribe(self, audio_path: Path, *, language: str | None = None, timeout_s: float = 600):
        idx = len(self.calls)
        self.calls.append(audio_path)
        if idx in self.fail_indexes:
            raise AsrError("upstream_error")
        text = self.texts[idx] if idx < len(self.texts) else "默认文本。"
        return TranscriptResult(
            segments=(TranscriptSegment(0, 1000, text),),
            raw_text=text,
            time_alignment="segment",
            coverage_status="complete",
            model_revision=self.model_id,
            error_category=None,
        )


def install_deep_ffmpeg_fakes(monkeypatch, *, duration_s: float = MEDIA_DURATION_S) -> None:
    """mock subprocess.run：ffprobe=时长、-af=silencedetect、-ss=段/整轨提取。

    提取命令（含 deep_read 的整轨 wav 提取与 longform 的逐段提取）都把
    假字节写到 argv 最后一个路径参数。
    """
    def fake_run(argv, **kwargs):
        if argv[0] == "ffprobe":
            return subprocess.CompletedProcess(argv, 0, stdout=f"{duration_s}\n", stderr="")
        if "-af" in argv:  # silencedetect（无停顿 → 硬切三段）
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if "-ss" in argv:  # 提取（整轨 wav 或逐段）
            Path(argv[-1]).write_bytes(b"RIFF-fake-wav-bytes")
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        raise AssertionError(f"unexpected argv: {argv}")

    monkeypatch.setattr(subprocess, "run", fake_run)


def seed_imported_video(
    tmp_path: Path,
    *,
    asr_granted: bool = True,
    with_media: bool = True,
    media_suffix: str = ".mp4",
    policy: Policy | None = None,
) -> SimpleNamespace:
    """播种一个 WX-3 式视频资源：capture + video_cache + awaiting_deep_read job。

    返回命名空间：conn / queue / policy / library_root / resource_id /
    capture_id / job_id / media_path（绝对路径）/ media_rel。
    """
    policy = policy or Policy.from_dict(DEFAULT_POLICY_DICT)
    library_root = tmp_path / "lib"
    library_root.mkdir(parents=True, exist_ok=True)
    conn = init_db(library_root / "catalog.sqlite")
    queue = JobQueue(conn, PolicyEngine(policy))

    resource_id = new_ulid()
    capture_id = new_ulid()
    conn.execute(
        "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type) "
        "VALUES (?, ?, ?, NULL, 'video')",
        (resource_id, "weixin_channels", "finder-share-abc"),
    )
    # 资料包（WX-3 形态：manifest artifacts 恒空，媒体只登记 catalog）
    writer = CaptureWriter(library_root, resource_id, capture_id)
    writer.write_manifest(
        {
            "schema_version": 1,
            "resource_id": resource_id,
            "capture_id": capture_id,
            "submitted_url": "https://channels.weixin.qq.com/share/finder-share-abc",
            "resolved_page_url": None,
            "canonical_identity": {
                "platform": "weixin_channels",
                "native_id": "finder-share-abc",
                "part_id": None,
            },
            "content_type": "video",
            "access_state": "client_required",
            "captured_at": "2026-10-04T00:00:00Z",
            "published_at": None,
            "provenance": {
                "adapter": "manual_import",
                "adapter_revision": "manual",
                "method": "file_import",
            },
            "coverage": {"mode": "metadata_only", "complete": False, "missing": ["transcript"]},
            "permissions": {"asr": False, "vision": False, "cloud_processing": False},
            "artifacts": [],
            "relations": [],
        }
    )
    writer.finish()

    media_rel = f"cache/media/{resource_id}/source-video{media_suffix}"
    media_path = library_root / media_rel
    if with_media:
        media_path.parent.mkdir(parents=True, exist_ok=True)
        media_path.write_bytes(b"FAKE-MEDIA-BYTES-FOR-DEEP-READ")

    conn.execute(
        "INSERT INTO captures (capture_id, resource_id, submitted_url, resolved_page_url, "
        "captured_at, access_state, adapter, adapter_revision, coverage_mode, "
        "coverage_complete, missing, published_at, dir) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            capture_id,
            resource_id,
            "https://channels.weixin.qq.com/share/finder-share-abc",
            None,
            "2026-10-04T00:00:00Z",
            "client_required",
            "manual_import",
            "manual",
            "metadata_only",
            0,
            '["transcript"]',
            None,
            f"objects/{resource_id}/captures/{capture_id}",
        ),
    )
    import hashlib

    conn.execute(
        "INSERT INTO artifacts (artifact_id, capture_id, kind, path, mime, bytes, sha256) "
        "VALUES (?,?,?,?,?,?,?)",
        (
            new_ulid(),
            capture_id,
            "video_cache" if media_suffix != ".m4a" else "audio",
            media_rel,
            "audio/mp4" if media_suffix == ".m4a" else "video/mp4",
            media_path.stat().st_size if with_media else 0,
            hashlib.sha256(media_path.read_bytes()).hexdigest() if with_media else "0" * 64,
        ),
    )
    conn.commit()

    # job：queued → probing → metadata_saved → awaiting_deep_read（状态机推进）
    job_id = queue.new_job(resource_id)
    queue.transition(job_id, JobState.PROBING)
    queue.transition(job_id, JobState.METADATA_SAVED)
    queue.transition(job_id, JobState.AWAITING_DEEP_READ)
    if asr_granted:
        queue.set_permissions(job_id, {"asr": True})

    return SimpleNamespace(
        conn=conn,
        queue=queue,
        policy=policy,
        library_root=library_root,
        resource_id=resource_id,
        capture_id=capture_id,
        job_id=job_id,
        media_path=media_path,
        media_rel=media_rel,
    )


def seed_awaiting_job(seed: SimpleNamespace) -> str:
    """为已深读过的资源再建一条 awaiting_deep_read job（幂等二跑用）。"""
    job_id = seed.queue.new_job(seed.resource_id)
    seed.queue.transition(job_id, JobState.PROBING)
    seed.queue.transition(job_id, JobState.METADATA_SAVED)
    seed.queue.transition(job_id, JobState.AWAITING_DEEP_READ)
    seed.queue.set_permissions(job_id, {"asr": True})
    return job_id
