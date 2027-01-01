"""授权视觉抽帧入库（R02-S02）端到端：假 provider + mock ffmpeg + tmp 库根。

全离线：零网络（云端闸门测试用 MockTransport + 假 DNS）、零真实 ffmpeg
（真实 ffmpeg 仅 testsrc 冒烟一条，本机无 ffmpeg 时跳过）、零真实库根。

覆盖任务卡验收：
- 抽帧：fake ffmpeg runner → FrameSample 时间/字节/sha 正确；argv 白名单
  字面（无 -exec/协议注入面）；帧数上限保护；
- OCR+入库：documents 落库带帧时间码、artifact sha256 与盘上帧一致
  （**图像—时间—证据关联**）；OCR 文本 FTS 可检索；
- **未授权调用 0**：vision 未授权 / 云 provider cloud_processing 未授权
  → PermissionDenied + provider 零调用 + job 停留 queued（waiting_auth）；
- 闸门拒绝如实停（非失败伪装）；全部 OCR 失败 vision_failed；部分失败
  completed+missing；幂等二跑；媒体缺失 needs_file；抽帧失败 internal_error；
- 真实小视频（ffmpeg testsrc 3 秒）抽 3 帧全链。
"""

from __future__ import annotations

import copy
import hashlib
import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from siftark.catalog import init_db
from siftark.contracts import ContentBlock
from siftark.jobs import JobState
from siftark.jobs.queue import JobQueue
from siftark.objects.writer import CaptureWriter
from siftark.policy import PermissionDenied, PolicyEngine
from siftark.policy.default import DEFAULT_POLICY_DICT
from siftark.policy.engine import Policy
from siftark.service.derivations import current_doc_ids, list_derivations, resolve_doc
from siftark.service.indexing import write_blocks
from siftark.vision.provider import DeepSeekVisionProvider, VisionError
from siftark.vision.sample import (
    HARD_MAX_FRAMES,
    OCR_PROMPT,
    OCR_PROMPT_VERSION,
    VISION_ORD_BASE,
    FrameSample,
    FrameSampleError,
    UniformStrategy,
    ensure_vision_job,
    plan_frame_times_ms,
    run_vision_sampling,
    sample_frames,
)

#: 假视频时长（秒）；默认策略 n=6 → 帧时刻 [0, 5, 10, 15, 20, 25]s
MEDIA_DURATION_S = 30.0
EXPECTED_TIMES_MS = (0, 5_000, 10_000, 15_000, 20_000, 25_000)
PUBLIC_DNS = lambda host: ["93.184.216.34"]  # noqa: E731


# ------------------------------------------------------------------ 测试替身


class FakeVisionProvider:
    """离线假视觉 provider：脚本化 OCR 文本 / 指定帧号抛 VisionError。"""

    provider_name = "fake-vision"

    def __init__(
        self,
        texts: list[str] | None = None,
        *,
        fail_indexes: frozenset[int] = frozenset(),
        fail_all: bool = False,
    ) -> None:
        self.texts = texts
        self.fail_indexes = fail_indexes
        self.fail_all = fail_all
        self.calls: list[bytes] = []

    def describe(self, prompt: str, image_jpeg: bytes, *, timeout_s: float = 120) -> str:
        assert prompt == OCR_PROMPT  # 提示词是固定字面（版本随 prompt_version 落 artifacts）
        index = len(self.calls)
        self.calls.append(image_jpeg)
        if self.fail_all or index in self.fail_indexes:
            raise VisionError("upstream_error")
        if self.texts is not None:
            return self.texts[index] if index < len(self.texts) else ""
        return f"第{index}帧画面文字导航栏"

    def caps(self) -> dict[str, str]:
        return {"provider": self.provider_name, "model": "fake-vision-1"}


class CountingTransport(httpx.BaseTransport):
    """计数 MockTransport：sent 留档（零调用断言用）。"""

    def __init__(self, handler) -> None:
        self._handler = handler
        self.sent: list[httpx.Request] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.sent.append(request)
        return self._handler(request)


def install_vision_ffmpeg_fakes(monkeypatch, *, duration_s: float = MEDIA_DURATION_S) -> None:
    """mock subprocess.run：ffprobe=时长；-frames:v=定点抽帧（按 -ss 写假 JPEG）。"""

    def fake_run(argv, **kwargs):
        if argv[0] == "ffprobe":
            return subprocess.CompletedProcess(argv, 0, stdout=f"{duration_s}\n", stderr="")
        if "-frames:v" in argv:
            t_s = float(argv[argv.index("-ss") + 1])
            Path(argv[-1]).write_bytes(f"\xff\xd8fake-jpeg-t{t_s:.3f}".encode())
            return subprocess.CompletedProcess(argv, 0, stdout=b"", stderr=b"")
        raise AssertionError(f"unexpected argv: {argv}")

    monkeypatch.setattr(subprocess, "run", fake_run)


def _policy_doc(*, vision: bool, cloud: bool, llm: bool) -> dict:
    doc = copy.deepcopy(DEFAULT_POLICY_DICT)
    doc["permissions_default"] = {
        "asr": False,
        "vision": vision,
        "cloud_processing": cloud,
    }
    return doc


def guard_test_secret_write(dest: Path, tmp_root: Path) -> Path:
    """T00 安全回归：测试凭证写入目的地必须解析进临时根。

    在任何写入之前校验（AssertionError 立即中断播种），拒绝三类逃逸：
    真实 ``~/.secrets``（``~`` 展开且调用方未隔离 HOME）、符号链接逃逸
    （根内路径 resolve 后指向根外）、路径穿越（``..`` 展开到根外）。
    返回解析后的绝对路径（供调用方回写 key_ref，读取端 HOME 无关）。
    """
    resolved = dest.expanduser().resolve()
    if not resolved.is_relative_to(tmp_root.resolve()):
        raise AssertionError(
            f"test secret write escapes tmp root: {dest} -> {resolved}"
        )
    return resolved


def seed_vision_library(
    tmp_path: Path,
    *,
    vision: bool = True,
    cloud: bool = True,
    with_media: bool = True,
    policy_doc: dict | None = None,
    media_src: Path | None = None,
) -> SimpleNamespace:
    """播种视频资源：capture + manifest + video_cache 媒体 + 完成态采集 job。

    形态对齐 WX-3（deeplib 同款）：cache 媒体只登记 catalog 不进 manifest；
    采集 job 走完状态机到 completed，快照按 vision/cloud 参数授权——视觉
    job 由 ensure_vision_job 按需创建/复用并继承该快照。

    ``policy_doc``：完整 policy dict（含可选 llm 块，落盘到 policy.json 供
    ClipService/provider 加载）；给了 llm 块时 key 文件落显式临时根，
    ``key_ref`` 一律改写为解析后的绝对路径（provider 构造/取 key 全走
    tmp，HOME 无关——T00：显式 ``~/.secrets`` 引用在写入前被守卫拒绝）。
    """
    root = tmp_path / "lib"
    root.mkdir(parents=True, exist_ok=True)
    doc = (
        policy_doc
        if policy_doc is not None
        else _policy_doc(vision=vision, cloud=cloud, llm=False)
    )
    if "llm" in doc:
        key_ref = doc["llm"]["key_ref"]
        if key_ref.startswith("<"):
            # 占位符：改写为 tmp 下的绝对路径（provider secrets_dir 校验需要根内绝对路径）
            key_file = tmp_path / "secrets" / "deepseek_api_key"
        else:
            key_file = Path(key_ref)
        # 写入前守卫：拒绝真实 ~/.secrets / 符号链接逃逸 / 路径穿越（T00）
        key_file = guard_test_secret_write(key_file, tmp_path)
        key_file.parent.mkdir(parents=True, exist_ok=True)
        key_file.write_text("test-vision-key")
        if str(key_file) != key_ref:
            doc = copy.deepcopy(doc)
            doc["llm"]["key_ref"] = str(key_file)
    (root / "policy").mkdir(parents=True, exist_ok=True)
    (root / "policy" / "policy.json").write_text(json.dumps(doc, ensure_ascii=False))

    policy = Policy.from_dict(doc)
    conn = init_db(root / "catalog.sqlite")
    queue = JobQueue(conn, PolicyEngine(policy))

    from siftark.jobs.ulid import new_ulid

    resource_id = new_ulid()
    capture_id = new_ulid()
    conn.execute(
        "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type) "
        "VALUES (?, ?, ?, NULL, 'video')",
        (resource_id, "weixin_channels", "finder-share-vision"),
    )
    writer = CaptureWriter(root, resource_id, capture_id)
    writer.write_manifest(
        {
            "schema_version": 1,
            "resource_id": resource_id,
            "capture_id": capture_id,
            "submitted_url": "https://channels.weixin.qq.com/share/finder-share-vision",
            "resolved_page_url": None,
            "canonical_identity": {
                "platform": "weixin_channels",
                "native_id": "finder-share-vision",
                "part_id": None,
            },
            "content_type": "video",
            "access_state": "client_required",
            "captured_at": "2026-10-06T00:00:00Z",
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

    media_rel = f"cache/media/{resource_id}/source-video.mp4"
    media_path = root / media_rel
    if with_media:
        media_path.parent.mkdir(parents=True, exist_ok=True)
        if media_src is not None:
            shutil.copyfile(media_src, media_path)
        else:
            media_path.write_bytes(b"FAKE-MEDIA-BYTES-FOR-VISION")

    conn.execute(
        "INSERT INTO captures (capture_id, resource_id, submitted_url, resolved_page_url, "
        "captured_at, access_state, adapter, adapter_revision, coverage_mode, "
        "coverage_complete, missing, published_at, dir) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            capture_id,
            resource_id,
            "https://channels.weixin.qq.com/share/finder-share-vision",
            None,
            "2026-10-06T00:00:00Z",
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
    if with_media:
        conn.execute(
            "INSERT INTO artifacts (artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?,?,?,?,?,?,?)",
            (new_ulid(), capture_id, "video_cache", media_rel, "video/mp4",
             media_path.stat().st_size, "0" * 64),
        )
    conn.commit()

    job_id = queue.new_job(resource_id)
    queue.transition(job_id, JobState.PROBING)
    queue.transition(job_id, JobState.METADATA_SAVED)
    queue.transition(job_id, JobState.CONTENT_SAVED)
    queue.transition(job_id, JobState.COMPLETED)
    queue.set_permissions(job_id, {"vision": vision, "cloud_processing": cloud})

    return SimpleNamespace(
        conn=conn,
        queue=queue,
        library_root=root,
        resource_id=resource_id,
        capture_id=capture_id,
        job_id=job_id,
        media_path=media_path,
    )


def _run(seed, provider, *, strategy=None, job_id=None, media_fetcher=None):
    if job_id is None:
        job_id = ensure_vision_job(
            seed.conn,
            seed.queue,
            seed.resource_id,
            default_permissions=json.dumps(
                PolicyEngine(Policy.from_dict(DEFAULT_POLICY_DICT))
                .effective_permissions(None)
                .to_json()
            ),
        )
    return run_vision_sampling(
        seed.conn,
        seed.queue,
        job_id,
        library_root=seed.library_root,
        policy=Policy.from_dict(DEFAULT_POLICY_DICT),
        provider=provider,
        resource_id=seed.resource_id,
        strategy=strategy,
        media_fetcher=media_fetcher,
    )


def _capture_dir(seed) -> Path:
    return seed.library_root / "objects" / seed.resource_id / "captures" / seed.capture_id


def _frame_rows(seed):
    return seed.conn.execute(
        "SELECT kind, path, sha256, model_revision, prompt_version FROM artifacts "
        "WHERE capture_id=? AND kind='frame' ORDER BY path",
        (seed.capture_id,),
    ).fetchall()


def _vision_documents(seed):
    return seed.conn.execute(
        "SELECT ord, start_ms, end_ms, text, origin, meta FROM documents "
        "WHERE capture_id=? AND ord >= ? ORDER BY ord",
        (seed.capture_id, VISION_ORD_BASE),
    ).fetchall()


def _manifest(seed) -> dict:
    path = seed.library_root / "objects" / seed.resource_id / "manifest.json"
    return json.loads(path.read_text(encoding="utf-8"))


# ------------------------------------------------------------------ T00 安全回归：seed 写入守卫


def _llm_policy_doc(key_ref: str) -> dict:
    doc = copy.deepcopy(DEFAULT_POLICY_DICT)
    doc["llm"] = {
        "provider": "deepseek",
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-flash",
        "key_ref": key_ref,
    }
    return doc


def test_seed_rejects_tilde_secrets_key_ref_before_any_write(tmp_path: Path) -> None:
    """T00 原缺陷回归：显式 ``~/.secrets/...`` key_ref（调用方未隔离 HOME）
    会把 test key 写进真实凭证目录；修复后必须在任何写入前被拒绝。"""
    with pytest.raises(AssertionError, match="escapes tmp root"):
        seed_vision_library(tmp_path, policy_doc=_llm_policy_doc(
            "~/.secrets/deepseek_api_key"))

    # 守卫先于一切写入：库根、policy、manifest、key 全未落盘
    assert not (tmp_path / "lib" / "policy" / "policy.json").exists()
    assert not (tmp_path / "lib" / "catalog.sqlite").exists()


def test_seed_rejects_absolute_path_outside_tmp_root(tmp_path: Path) -> None:
    """绝对路径指向临时根外（含真实 home 下的 secrets）同样拒绝。"""
    outside = tmp_path.parent / "elsewhere-key"
    with pytest.raises(AssertionError, match="escapes tmp root"):
        seed_vision_library(tmp_path, policy_doc=_llm_policy_doc(str(outside)))
    assert not outside.exists()  # 拒绝先于写入


def test_seed_rejects_symlink_escape(tmp_path: Path, tmp_path_factory) -> None:
    """临时根内的路径经符号链接指向根外（resolve 后逃逸）必须拒绝。"""
    outside_root = tmp_path_factory.mktemp("outside-root")  # 不在本用例 tmp_path 内
    link = tmp_path / "secrets-link"
    link.symlink_to(outside_root)
    with pytest.raises(AssertionError, match="escapes tmp root"):
        seed_vision_library(tmp_path, policy_doc=_llm_policy_doc(
            str(link / "deepseek_api_key")))
    assert list(outside_root.iterdir()) == []  # 逃逸目标零写入


def test_seed_rejects_path_traversal(tmp_path: Path) -> None:
    """``..`` 穿越到临时根外的 key_ref 拒绝（resolve 消解后越界）。"""
    traversal = tmp_path / "secrets" / ".." / ".." / "escaped-key"
    with pytest.raises(AssertionError, match="escapes tmp root"):
        seed_vision_library(tmp_path, policy_doc=_llm_policy_doc(str(traversal)))
    assert not (tmp_path.parent / "escaped-key").exists()


def test_seed_accepts_explicit_tmp_key_ref_and_rewrites_absolute(tmp_path: Path) -> None:
    """合法路径：显式临时根内 key_ref 放行，key 落盘且 policy 回写绝对路径
    （HOME 无关——读取端 secrets_dir 注入同一临时根即可）。"""
    key_ref = tmp_path / "secrets" / "deepseek_api_key"
    seed = seed_vision_library(tmp_path, policy_doc=_llm_policy_doc(str(key_ref)))

    assert key_ref.read_text(encoding="utf-8") == "test-vision-key"
    on_disk = json.loads(
        (seed.library_root / "policy" / "policy.json").read_text(encoding="utf-8")
    )
    assert on_disk["llm"]["key_ref"] == str(key_ref.resolve())


# ------------------------------------------------------------------ 抽样计划


def test_plan_uniform_and_interval_and_cap() -> None:
    assert plan_frame_times_ms(30_000, UniformStrategy(n_frames=6)) == EXPECTED_TIMES_MS
    assert plan_frame_times_ms(25_000, UniformStrategy(max_interval_s=10.0)) == (0, 10_000, 20_000)
    # 上限保护：每 1s 一帧 × 100s → 截断到 60（从头截断，尾部不冒充覆盖）
    capped = plan_frame_times_ms(100_000, UniformStrategy(max_interval_s=1.0))
    assert len(capped) == HARD_MAX_FRAMES == 60
    assert capped[0] == 0 and capped[-1] == 59_000
    # n_frames 超上限同样收敛
    assert len(plan_frame_times_ms(600_000, UniformStrategy(n_frames=99))) == 60
    # 策略校验：恰给其一 / 值域
    with pytest.raises(ValueError):
        UniformStrategy()
    with pytest.raises(ValueError):
        UniformStrategy(n_frames=3, max_interval_s=5.0)
    with pytest.raises(ValueError):
        UniformStrategy(n_frames=0)
    with pytest.raises(ValueError):
        UniformStrategy(max_interval_s=0.0)
    with pytest.raises(ValueError):
        UniformStrategy(n_frames=5, max_frames=HARD_MAX_FRAMES + 1)
    assert plan_frame_times_ms(0, UniformStrategy(n_frames=3)) == ()


# ------------------------------------------------------------------ 抽帧（fake runner）


def test_sample_frames_shape_and_argv_whitelist(tmp_path: Path) -> None:
    import threading

    media = tmp_path / "m.mp4"
    media.write_bytes(b"fake-media")
    seen: list[list[str]] = []
    lock = threading.Lock()

    def runner(argv: list[str]) -> None:
        with lock:
            seen.append(argv)
        Path(argv[-1]).write_bytes(b"\xff\xd8jpg-bytes")

    frames = sample_frames(
        media, duration_ms=10_000, strategy=UniformStrategy(n_frames=2),
        tmp_dir=tmp_path, runner=runner,
    )
    by_out = {argv[-1]: argv for argv in seen}
    # argv 是固定形状字面白名单（无 -exec/协议/管道注入面；路径为唯一变量位）
    allowed_opts = {"-hide_banner", "-loglevel", "-y", "-ss", "-i", "-frames:v", "-q:v"}
    assert by_out[str(tmp_path / "frame-0000.jpg")] == [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-ss", "0.000", "-i", str(media),
        "-frames:v", "1", "-q:v", "2", str(tmp_path / "frame-0000.jpg"),
    ]
    for argv in seen:
        assert argv[0] == "ffmpeg"
        assert {tok for tok in argv if tok.startswith("-")} <= allowed_opts
        assert argv[-1].endswith(".jpg") and not argv[-1].startswith("-")
    assert [f.t_ms for f in frames] == [0, 5_000]
    assert frames[0].jpeg == b"\xff\xd8jpg-bytes"
    assert frames[0].sha256 == hashlib.sha256(b"\xff\xd8jpg-bytes").hexdigest()


def test_sample_frames_parallel_preserves_timestamp_order(tmp_path: Path) -> None:
    import threading

    media = tmp_path / "m.mp4"
    media.write_bytes(b"fake-media")
    barrier = threading.Barrier(4, timeout=3.0)

    def runner(argv: list[str]) -> None:
        barrier.wait()  # proves frames are extracted concurrently
        ss = argv[argv.index("-ss") + 1]
        Path(argv[-1]).write_bytes(f"frame-{ss}".encode())

    frames = sample_frames(
        media,
        duration_ms=8_000,
        strategy=UniformStrategy(n_frames=4),
        tmp_dir=tmp_path,
        runner=runner,
    )
    assert [f.t_ms for f in frames] == [0, 2_000, 4_000, 6_000]
    assert [f.jpeg for f in frames] == [
        b"frame-0.000",
        b"frame-2.000",
        b"frame-4.000",
        b"frame-6.000",
    ]


def test_sample_frames_runner_failure_and_empty(tmp_path: Path) -> None:
    media = tmp_path / "m.mp4"
    media.write_bytes(b"x")

    def failing(argv: list[str]) -> None:
        raise FrameSampleError("ffmpeg_failed")

    with pytest.raises(FrameSampleError) as exc:
        sample_frames(media, duration_ms=4_000, strategy=UniformStrategy(n_frames=1),
                      tmp_dir=tmp_path, runner=failing)
    assert exc.value.category == "ffmpeg_failed"

    def empty(argv: list[str]) -> None:
        Path(argv[-1]).write_bytes(b"")

    with pytest.raises(FrameSampleError) as exc:
        sample_frames(media, duration_ms=4_000, strategy=UniformStrategy(n_frames=1),
                      tmp_dir=tmp_path, runner=empty)
    assert exc.value.category == "empty_frame"


# ------------------------------------------------------------------ 全链（mock ffmpeg）


def test_full_chain_frames_ocr_documents_association(monkeypatch, tmp_path) -> None:
    install_vision_ffmpeg_fakes(monkeypatch)
    seed = seed_vision_library(tmp_path)
    provider = FakeVisionProvider()

    result = _run(seed, provider)

    assert result.state == "completed"
    assert result.error_category is None
    assert result.frames_n == 6
    assert result.ocr_documents_n == 6
    assert result.frame_times_ms == EXPECTED_TIMES_MS
    assert "抽样" in result.strategy_desc and "非逐帧" in result.strategy_desc
    assert len(provider.calls) == 6  # 每帧恰好一次 OCR

    # 图像—时间—证据关联：artifact 路径带时刻 / sha=盘上字节 / documents 带同刻时间码
    rows = _frame_rows(seed)
    assert len(rows) == 6
    docs = _vision_documents(seed)
    assert len(docs) == 6
    assert all(d["origin"] == "ocr" for d in docs)  # R03-T16：OCR 行 origin
    meta_prec = {json.loads(d["meta"])["timecode_precision"] for d in docs}
    assert meta_prec == {"exact"}  # R03-T22：帧时间戳=exact
    for i, (t_ms, row) in enumerate(zip(EXPECTED_TIMES_MS, rows, strict=True)):
        path = row["path"]
        assert path == f"captures/{seed.capture_id}/screenshots/frame-{t_ms:012d}.jpg"
        disk = seed.library_root / "objects" / seed.resource_id / path
        payload = disk.read_bytes()
        assert hashlib.sha256(payload).hexdigest() == row["sha256"]
        assert provider.calls[i] == payload  # provider 收到的就是盘上这帧
        assert row["prompt_version"] == OCR_PROMPT_VERSION
        assert row["model_revision"] == "fake-vision-1"
        assert docs[i]["start_ms"] == t_ms and docs[i]["end_ms"] == t_ms
        assert docs[i]["ord"] == VISION_ORD_BASE + i
        assert f"第{i}帧" in docs[i]["text"]

    # manifest 声明帧资产且 sha 与盘上一致
    manifest = _manifest(seed)
    manifest_paths = {item["path"]: item["sha256"] for item in manifest["artifacts"]}
    for row in rows:
        assert manifest_paths[row["path"]] == row["sha256"]

    # OCR 文本可检索（FTS 触发器同步，trigram 命中「导航栏」）
    hits = seed.conn.execute(
        "SELECT COUNT(*) FROM documents WHERE capture_id=? AND rowid IN "
        "(SELECT rowid FROM docs_fts WHERE docs_fts MATCH '导航栏')",
        (seed.capture_id,),
    ).fetchone()[0]
    assert hits == 6


def test_idempotent_rerun_no_duplicates(monkeypatch, tmp_path) -> None:
    install_vision_ffmpeg_fakes(monkeypatch)
    seed = seed_vision_library(tmp_path)
    provider = FakeVisionProvider()

    first = _run(seed, provider)
    assert first.state == "completed"
    provider_second = FakeVisionProvider()
    # 二跑：ensure_vision_job 复用完成后不复活的旧 job（新 job），
    # 同策略同帧时刻 → 同名 artifact 幂等复用，documents 不叠加
    second = _run(seed, provider_second)
    assert second.state == "completed"
    assert len(_frame_rows(seed)) == 6  # 不翻倍
    assert len(_vision_documents(seed)) == 6
    assert len(provider_second.calls) == 6  # OCR 重新调用（帧字节幂等复用）


@pytest.mark.parametrize("derived", [False, True], ids=["legacy", "derived"])
def test_vision_rerun_preserves_asr_source_and_historical_ocr(monkeypatch, tmp_path, derived):
    """真实视觉入口只替换 OCR，ord 较高的来源块也不能被误删。"""
    install_vision_ffmpeg_fakes(monkeypatch)
    seed = seed_vision_library(tmp_path)
    originals = [
        ("asr-doc", 0, "原转写内容。", "asr"),
        ("source-doc", VISION_ORD_BASE + 100, "原网页内容。", None),
        ("old-ocr-doc", VISION_ORD_BASE, "第0帧画面文字导航栏", "ocr"),
    ]
    for doc_id, order, text, origin in originals:
        seed.conn.execute(
            "INSERT INTO documents (doc_id, capture_id, ord, text, origin) VALUES (?,?,?,?,?)",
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

    first = _run(seed, FakeVisionProvider())
    assert first.state == "completed"
    prior = resolve_doc(seed.conn, "old-ocr-doc")
    # 旧无图像绑定，即使文字相同也须留历史，不能猜为本轮输入帧。
    assert prior is not None and not prior.current and prior.text == "第0帧画面文字导航栏"
    first_ids = set(current_doc_ids(seed.conn, seed.capture_id))
    first_ocr = seed.conn.execute(
        "SELECT doc_id, ord, text FROM documents WHERE capture_id=? AND origin='ocr' "
        "ORDER BY ord",
        (seed.capture_id,),
    ).fetchall()
    first_ocr = [row for row in first_ocr if row["doc_id"] in first_ids]
    frame_bytes = {
        path: (seed.library_root / "objects" / seed.resource_id / path).read_bytes()
        for path in first.frame_artifacts
    }
    artifact_rows = [dict(row) for row in _frame_rows(seed)]

    revised = [f"第{index}帧画面文字导航栏" for index in range(6)]
    revised[1] = "修订后的第二帧文字。"
    second = _run(seed, FakeVisionProvider(texts=revised))
    assert second.state == "completed"
    second_ids = set(current_doc_ids(seed.conn, seed.capture_id))
    second_ocr = seed.conn.execute(
        "SELECT doc_id, ord, text FROM documents WHERE capture_id=? AND origin='ocr' "
        "ORDER BY ord",
        (seed.capture_id,),
    ).fetchall()
    second_ocr = [row for row in second_ocr if row["doc_id"] in second_ids]
    assert [row["text"] for row in second_ocr] == revised
    for index in (0, 2, 3, 4, 5):
        assert second_ocr[index]["doc_id"] == first_ocr[index]["doc_id"]
    assert second_ocr[1]["doc_id"] != first_ocr[1]["doc_id"]
    prior = resolve_doc(seed.conn, first_ocr[1]["doc_id"])
    assert prior is not None and not prior.current and prior.text == first_ocr[1]["text"]
    for doc_id, _, text, _ in originals[:-1]:
        resolved = resolve_doc(seed.conn, doc_id)
        assert resolved is not None and resolved.current and resolved.text == text
    assert [dict(row) for row in _frame_rows(seed)] == artifact_rows
    for path, payload in frame_bytes.items():
        assert (seed.library_root / "objects" / seed.resource_id / path).read_bytes() == payload
    assert seed.media_path.read_bytes() == b"FAKE-MEDIA-BYTES-FOR-VISION"

    # 同 OCR 内容重跑：仍允许实际入口重采样，但文档集合幂等。
    versions_before = len(list_derivations(seed.conn, seed.capture_id, "extraction"))
    documents_before = [tuple(row) for row in seed.conn.execute(
        "SELECT * FROM documents WHERE capture_id=? ORDER BY doc_id", (seed.capture_id,)
    )]
    third = _run(seed, FakeVisionProvider(texts=revised))
    assert third.state == "completed"
    assert [tuple(row) for row in seed.conn.execute(
        "SELECT * FROM documents WHERE capture_id=? ORDER BY doc_id", (seed.capture_id,)
    )] == documents_before
    assert set(current_doc_ids(seed.conn, seed.capture_id)) == second_ids
    assert len(list_derivations(seed.conn, seed.capture_id, "extraction")) == versions_before


def test_vision_blank_ocr_keeps_old_reference_without_current_text(monkeypatch, tmp_path):
    install_vision_ffmpeg_fakes(monkeypatch)
    seed = seed_vision_library(tmp_path)
    assert _run(seed, FakeVisionProvider()).state == "completed"
    old_ids = current_doc_ids(seed.conn, seed.capture_id)
    blank = _run(seed, FakeVisionProvider(texts=[""] * 6))
    assert blank.state == "completed" and blank.ocr_documents_n == 0
    assert current_doc_ids(seed.conn, seed.capture_id) == []
    for doc_id in old_ids:
        old = resolve_doc(seed.conn, doc_id)
        assert old is not None and not old.current
    assert len(_frame_rows(seed)) == 6


@pytest.mark.parametrize("same_text", [False, True], ids=["changed-text", "same-text"])
def test_same_time_changed_frame_binds_ocr_to_new_image_and_retains_old(
    monkeypatch, tmp_path, same_text
):
    """同时间帧字节变动须另存，新 OCR 引用不能错绑到旧截图。"""
    install_vision_ffmpeg_fakes(monkeypatch)
    seed = seed_vision_library(tmp_path)
    old_jpeg = b"\xff\xd8original-frame"
    new_jpeg = b"\xff\xd8revised-frame"

    def frames_for(payload):
        return [FrameSample(t_ms=0, jpeg=payload, sha256=hashlib.sha256(payload).hexdigest())]

    monkeypatch.setattr("siftark.vision.sample.sample_frames",
                        lambda *args, **kwargs: frames_for(old_jpeg))
    first_provider = FakeVisionProvider(texts=["旧图文字。"])
    first = _run(seed, first_provider, strategy=UniformStrategy(n_frames=1))
    assert first.state == "completed" and first_provider.calls == [old_jpeg]
    old_id = current_doc_ids(seed.conn, seed.capture_id)[0]
    old_path = first.frame_artifacts[0]
    old_before = resolve_doc(seed.conn, old_id)
    old_meta = old_before.meta

    monkeypatch.setattr("siftark.vision.sample.sample_frames",
                        lambda *args, **kwargs: frames_for(new_jpeg))
    new_text = "旧图文字。" if same_text else "新图文字。"
    second_provider = FakeVisionProvider(texts=[new_text])
    second = _run(seed, second_provider, strategy=UniformStrategy(n_frames=1))
    assert second.state == "completed" and second_provider.calls == [new_jpeg]
    new_path = second.frame_artifacts[0]
    new_sha = hashlib.sha256(new_jpeg).hexdigest()
    assert new_path == f"captures/{seed.capture_id}/screenshots/frame-{0:012d}-{new_sha}.jpg"
    assert old_path != new_path
    resource_dir = seed.library_root / "objects" / seed.resource_id
    assert (resource_dir / old_path).read_bytes() == old_jpeg
    assert (resource_dir / new_path).read_bytes() == new_jpeg
    artifact = seed.conn.execute(
        "SELECT sha256, bytes FROM artifacts WHERE capture_id=? AND path=?",
        (seed.capture_id, new_path),
    ).fetchone()
    assert artifact["sha256"] == new_sha and artifact["bytes"] == len(new_jpeg)
    current_id = current_doc_ids(seed.conn, seed.capture_id)[0]
    assert current_id != old_id
    current = resolve_doc(seed.conn, current_id)
    assert current is not None and current.current and current.text == new_text
    assert current.start_ms == current.end_ms == 0
    assert json.loads(current.meta)["frame_path"] == new_path
    assert json.loads(current.meta)["frame_sha256"] == new_sha
    old = resolve_doc(seed.conn, old_id)
    assert old is not None and not old.current and old.text == "旧图文字。"
    assert old.meta == old_meta and old.start_ms == old_before.start_ms
    assert old.end_ms == old_before.end_ms
    assert json.loads(old.meta)["frame_path"] == old_path
    assert json.loads(old.meta)["frame_sha256"] == hashlib.sha256(old_jpeg).hexdigest()
    manifest_paths = {item["path"] for item in _manifest(seed)["artifacts"]}
    assert manifest_paths == {old_path, new_path}

    versions_before = len(list_derivations(seed.conn, seed.capture_id, "extraction"))
    third = _run(seed, FakeVisionProvider(texts=[new_text]),
                 strategy=UniformStrategy(n_frames=1))
    assert third.state == "completed" and third.frame_artifacts == (new_path,)
    assert current_doc_ids(seed.conn, seed.capture_id) == [current_id]
    assert len(_frame_rows(seed)) == 2
    assert len(list_derivations(seed.conn, seed.capture_id, "extraction")) == versions_before


def test_same_image_and_text_at_new_time_preserves_old_ocr_location(monkeypatch, tmp_path):
    """静态幻灯片出现在新采样时刻，旧 OCR 引用不能跳到新位置。"""
    install_vision_ffmpeg_fakes(monkeypatch)
    seed = seed_vision_library(tmp_path)
    jpeg = b"\xff\xd8unchanged-slide"
    sha = hashlib.sha256(jpeg).hexdigest()
    sample_time = 0

    def sample_slide(*args, **kwargs):
        return [FrameSample(t_ms=sample_time, jpeg=jpeg, sha256=sha)]

    monkeypatch.setattr("siftark.vision.sample.sample_frames", sample_slide)
    first = _run(seed, FakeVisionProvider(texts=["静态幻灯片文字。"]),
                 strategy=UniformStrategy(n_frames=1))
    assert first.state == "completed"
    old_id = current_doc_ids(seed.conn, seed.capture_id)[0]
    old_before = resolve_doc(seed.conn, old_id)

    sample_time = 1_000
    provider = FakeVisionProvider(texts=["静态幻灯片文字。"])
    second = _run(seed, provider, strategy=UniformStrategy(n_frames=1))
    assert second.state == "completed" and provider.calls == [jpeg]
    assert second.frame_times_ms == (1_000,)
    new_id = current_doc_ids(seed.conn, seed.capture_id)[0]
    assert new_id != old_id
    new = resolve_doc(seed.conn, new_id)
    assert new is not None and new.current and new.text == old_before.text
    assert new.start_ms == new.end_ms == 1_000
    old = resolve_doc(seed.conn, old_id)
    assert old is not None and not old.current and old.text == old_before.text
    assert old.meta == old_before.meta and old.start_ms == old.end_ms == 0
    assert json.loads(old.meta)["frame_sha256"] == json.loads(new.meta)["frame_sha256"] == sha
    assert json.loads(old.meta)["frame_path"] == first.frame_artifacts[0]
    assert json.loads(new.meta)["frame_path"] == second.frame_artifacts[0]
    assert first.frame_artifacts[0] != second.frame_artifacts[0]
    resource_dir = seed.library_root / "objects" / seed.resource_id
    assert (resource_dir / first.frame_artifacts[0]).read_bytes() == jpeg
    assert (resource_dir / second.frame_artifacts[0]).read_bytes() == jpeg
    assert len(_frame_rows(seed)) == 2


def test_partial_ocr_failure_completed_with_missing(monkeypatch, tmp_path) -> None:
    install_vision_ffmpeg_fakes(monkeypatch)
    seed = seed_vision_library(tmp_path)
    provider = FakeVisionProvider(fail_indexes={1, 4})

    result = _run(seed, provider)

    assert result.state == "completed"
    assert len(provider.calls) == 6
    assert result.missing == (
        f"vision_ocr_failed:{EXPECTED_TIMES_MS[1]}ms",
        f"vision_ocr_failed:{EXPECTED_TIMES_MS[4]}ms",
    )
    # 帧资产全保留（图像证据）；documents 只写 OCR 成功的 4 帧
    assert len(_frame_rows(seed)) == 6
    docs = _vision_documents(seed)
    assert len(docs) == 4
    assert {row["start_ms"] for row in docs} == set(EXPECTED_TIMES_MS) - {
        EXPECTED_TIMES_MS[1], EXPECTED_TIMES_MS[4],
    }


def test_all_ocr_failed_lands_vision_failed(monkeypatch, tmp_path) -> None:
    install_vision_ffmpeg_fakes(monkeypatch)
    seed = seed_vision_library(tmp_path)
    provider = FakeVisionProvider(fail_all=True)

    result = _run(seed, provider)

    assert result.state == "retryable_failure"
    assert result.error_category == "vision_failed"
    assert len(provider.calls) == 6  # 调过、全失败——如实失败不伪装
    job = seed.queue.get(result.job_id)
    assert job is not None and job.last_error == "vision_failed"
    assert _frame_rows(seed) == []  # 失败不留半成品登记
    assert _vision_documents(seed) == []


def test_ffmpeg_failure_lands_internal_error(monkeypatch, tmp_path) -> None:
    def failing_run(argv, **kwargs):
        if argv[0] == "ffprobe":
            return subprocess.CompletedProcess(argv, 0, stdout=f"{MEDIA_DURATION_S}\n", stderr="")
        return subprocess.CompletedProcess(argv, 1, stdout=b"", stderr=b"boom")

    monkeypatch.setattr(subprocess, "run", failing_run)
    seed = seed_vision_library(tmp_path)
    provider = FakeVisionProvider()

    result = _run(seed, provider)

    assert result.state == "retryable_failure"
    assert result.error_category == "internal_error"
    assert provider.calls == []  # 抽帧失败在 OCR 之前：零 provider 调用


def test_no_video_media_lands_needs_file(monkeypatch, tmp_path) -> None:
    install_vision_ffmpeg_fakes(monkeypatch)
    seed = seed_vision_library(tmp_path, with_media=False)
    provider = FakeVisionProvider()

    result = _run(seed, provider)

    assert result.state == "needs_file"
    assert result.error_category == "needs_file"
    assert provider.calls == []


def test_media_fetcher_supplies_video(monkeypatch, tmp_path) -> None:
    """授权执行期媒体补取钩子（真实样本路线）：无登记媒体时调 fetcher，
    产出的视频照常抽帧入库；fetcher 抛异常如实旁路 needs_file。"""
    install_vision_ffmpeg_fakes(monkeypatch)
    seed = seed_vision_library(tmp_path, with_media=False)
    provider = FakeVisionProvider()
    fetched = seed.library_root / "cache" / "media" / seed.resource_id / "video-x.mp4"
    fetched.parent.mkdir(parents=True, exist_ok=True)
    fetched.write_bytes(b"FAKE-FETCHED-VIDEO")
    calls: list[str] = []

    def fetcher(conn, rid: str):
        calls.append(rid)
        return fetched

    result = _run(seed, provider, media_fetcher=fetcher)

    assert calls == [seed.resource_id]
    assert result.state == "completed"
    assert provider.calls, "补取的媒体应进入抽帧→OCR 链"


def test_media_fetcher_failure_lands_needs_file(monkeypatch, tmp_path) -> None:
    install_vision_ffmpeg_fakes(monkeypatch)
    seed = seed_vision_library(tmp_path, with_media=False)
    provider = FakeVisionProvider()

    def bad_fetcher(conn, rid: str):
        raise RuntimeError("media_not_found")

    result = _run(seed, provider, media_fetcher=bad_fetcher)

    assert result.state == "needs_file"
    assert provider.calls == []  # 补取失败不触发 OCR


# ------------------------------------------------------------------ 授权闸门（铁律 1）


def test_vision_scope_denied_zero_calls_and_stays_queued(monkeypatch, tmp_path) -> None:
    install_vision_ffmpeg_fakes(monkeypatch)
    seed = seed_vision_library(tmp_path, vision=False)
    provider = FakeVisionProvider()
    default_permissions = json.dumps(
        PolicyEngine(Policy.from_dict(DEFAULT_POLICY_DICT))
        .effective_permissions(None)
        .to_json()
    )
    job_id = ensure_vision_job(seed.conn, seed.queue, seed.resource_id,
                               default_permissions=default_permissions)

    with pytest.raises(PermissionDenied) as exc:
        run_vision_sampling(
            seed.conn, seed.queue, job_id,
            library_root=seed.library_root,
            policy=Policy.from_dict(DEFAULT_POLICY_DICT),
            provider=provider, resource_id=seed.resource_id,
        )
    assert exc.value.scope == "vision"
    # 未授权 = 一次 provider 调用都不发；job 停留 queued（waiting_auth，非失败伪装）
    assert provider.calls == []
    job = seed.queue.get(job_id)
    assert job is not None and job.state is JobState.QUEUED and job.last_error is None

    # 授权后同一 job 重入成功（waiting_auth 停留位可恢复）
    seed.queue.set_permissions(job_id, {"vision": True})
    reused = ensure_vision_job(seed.conn, seed.queue, seed.resource_id,
                               default_permissions=default_permissions)
    assert reused == job_id
    result = run_vision_sampling(
        seed.conn, seed.queue, job_id,
        library_root=seed.library_root,
        policy=Policy.from_dict(DEFAULT_POLICY_DICT),
        provider=provider, resource_id=seed.resource_id,
    )
    assert result.state == "completed" and len(provider.calls) == 6


def test_cloud_gate_denied_zero_http_calls(monkeypatch, tmp_path) -> None:
    """云端 provider（真 DeepSeekVisionProvider + MockTransport）+ 快照未批
    cloud_processing → PermissionDenied，**一次 HTTP 都不发**。"""
    monkeypatch.setattr(
        "siftark.policy.network._default_resolver", lambda host: ["93.184.216.34"]
    )
    install_vision_ffmpeg_fakes(monkeypatch)
    key_file = tmp_path / "secrets" / "deepseek_api_key"
    key_file.parent.mkdir(parents=True, exist_ok=True)
    key_file.write_text("test-vision-key")
    doc = copy.deepcopy(DEFAULT_POLICY_DICT)
    doc["permissions_default"] = {"asr": False, "vision": False, "cloud_processing": False}
    doc["llm"] = {
        "provider": "deepseek",
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-flash",
        "key_ref": str(key_file),
    }
    seed = seed_vision_library(tmp_path, policy_doc=doc, cloud=False)  # vision=True, cloud 未批
    transport = CountingTransport(
        lambda request: httpx.Response(200, json={"choices": [{"message": {"content": "x"}}]})
    )
    provider = DeepSeekVisionProvider(
        Policy.from_dict(doc), transport=transport, resolver=PUBLIC_DNS,
        secrets_dir=str(key_file.parent),
    )

    with pytest.raises(PermissionDenied) as exc:
        _run(seed, provider)
    assert exc.value.scope == "cloud_processing"
    assert transport.sent == []  # 零 HTTP（双闸的第二道）


# ------------------------------------------------------------------ job 登记


def test_ensure_vision_job_inherits_and_reuses(tmp_path) -> None:
    seed = seed_vision_library(tmp_path, vision=True)
    default_permissions = json.dumps(
        PolicyEngine(Policy.from_dict(DEFAULT_POLICY_DICT))
        .effective_permissions(None)
        .to_json()
    )
    first = ensure_vision_job(seed.conn, seed.queue, seed.resource_id,
                              default_permissions=default_permissions)
    job = seed.queue.get(first)
    assert job is not None and job.kind == "vision" and job.state is JobState.QUEUED
    # 继承采集 job 的授权快照（vision=True 随继承进入视觉 job）
    assert json.loads(job.permissions)["vision"] is True
    # 活跃复用：再 ensure 不新建
    assert ensure_vision_job(seed.conn, seed.queue, seed.resource_id,
                             default_permissions=default_permissions) == first
    # 资源不存在 → JobNotFound
    with pytest.raises(LookupError):
        ensure_vision_job(seed.conn, seed.queue, "0" * 26,
                          default_permissions=default_permissions)


# ------------------------------------------------------------------ 真实 ffmpeg 冒烟


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="本机 PATH 无 ffmpeg/ffprobe（testsrc 冒烟需要）",
)
def test_full_chain_with_real_ffmpeg_testsrc(tmp_path) -> None:
    """真实 3 秒 testsrc 小视频（离线 lavfi 生成，确定性强）抽 3 帧全链。"""
    media = tmp_path / "testsrc.mp4"
    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "testsrc=duration=3:size=160x120:rate=10",
            "-pix_fmt", "yuv420p", str(media),
        ],
        check=True, capture_output=True,
    )
    assert media.is_file() and media.stat().st_size > 0

    seed = seed_vision_library(tmp_path, media_src=media)
    provider = FakeVisionProvider()

    result = _run(seed, provider, strategy=UniformStrategy(n_frames=3))

    assert result.state == "completed"
    assert result.frame_times_ms == (0, 1_000, 2_000)
    assert result.ocr_documents_n == 3
    rows = _frame_rows(seed)
    assert len(rows) == 3
    for row in rows:
        disk = seed.library_root / "objects" / seed.resource_id / row["path"]
        payload = disk.read_bytes()
        assert payload[:2] == b"\xff\xd8"  # 真 JPEG（SOI）
        assert hashlib.sha256(payload).hexdigest() == row["sha256"]
    assert len(_vision_documents(seed)) == 3
