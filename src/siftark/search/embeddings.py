"""向量 Provider 抽象（任务卡 P3-3）：协议 + FastembedProvider + FakeEmbeddingProvider。

沿 ASR/LLM Provider 抽象模式（asr.provider / summarize.llm）：索引与检索
代码只依赖 :class:`EmbeddingProvider` Protocol，换模型/provider 不改
vecindex 与（P3-4）混合排序代码。

模型选型决策（探测实测，证据见任务报告 task-P3-3-report.md）：

- oMLX ``/v1/embeddings``：端点存在但无 embedding 模型（主控 2026-10-05
  探测）→ 按任务卡预定分支走 fastembed 本地路线；
- **任务卡原文写 bge-m3，但已装 fastembed 0.8.1 的支持清单实测不含
  ``BAAI/bge-m3``**（``TextEmbedding(model_name='BAAI/bge-m3')`` 与
  ``get_embedding_size`` 都直接 ValueError，可复现）→ 默认模型取已装
  版本支持、中文能力过硬、**同为 1024 维**的 ``Qwen/Qwen3-Embedding-0.6B``
  （fastembed 元数据注明 query 前缀可选、document 无前缀——适合本协议
  的对称 embed_texts；e5 系前缀必填，不适合）。bge-m3 回归需升级
  fastembed；换模型 = 索引重建（Q11 语义，索引是可重建派生物），本模块
  与 vecindex 代码零改动——1024 维不变；
- 模型文件缓存走 fastembed 默认 ``~/.cache/fastembed``，不占 oMLX 绑定
  的 ``~/models`` 领地（用户目录治理规矩）。

真实运行边界（铁律「测试结论必须有证据」）：

- 默认 :meth:`FastembedProvider.embed_texts` 在独立本地进程按需加载
  已缓存权重，子进程强制离线；空闲 900 秒回收，主进程不导入 ONNX。
  仅显式 ``isolated=False`` 的内部原生模式保留 fastembed 的缓存获取行为；
- 离线测试 / CI 一律注入 :class:`FakeEmbeddingProvider`，绝不触发真实
  模型加载（本模块离线测试只覆盖清洗逻辑与 caps 的纯元数据查询）。
"""

from __future__ import annotations

import contextlib
import hashlib
import inspect
import json
import logging
import os
import shutil
import stat
import sys
import tempfile
import threading
import uuid
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import urlsplit

from siftark.file_hash import sha256_file

__all__ = [
    "DEFAULT_EMBEDDING_MODEL",
    "EMBEDDING_DIM",
    "EMBEDDING_HF_REPO",
    "EMBEDDING_HF_REVISION",
    "EMBEDDING_PINNED_FILES",
    "MAX_TEXT_CHARS",
    "USER_EMBEDDING_CACHE_DIR",
    "EmbeddingCaps",
    "EmbeddingProvider",
    "FakeEmbeddingProvider",
    "FastembedProvider",
    "clean_text",
    "download_embeddings",
    "embedding_cache_status",
    "resolve_embedding_cache_dir",
]

if TYPE_CHECKING:
    from fastembed import TextEmbedding

logger = logging.getLogger(__name__)

DEFAULT_EMBEDDING_MODEL = "Qwen/Qwen3-Embedding-0.6B"
EMBEDDING_HF_REPO = "Qdrant/Qwen3-Embedding-0.6B-onnx"
EMBEDDING_HF_REVISION = "af95f2c416ffe9379369ad64f9113e865db6112c"
#: Canonical SHA-256 table matching packaging/macos/offline_model.py (zero boundary coupling).
EMBEDDING_PINNED_FILES: dict[str, str] = {
    "config.json": "da2b52e46d1469b9f6ff3a45e2bec36b2bb667de5ea9dd5a076e8bfe3b30cc05",
    "onnx/model.onnx": "754d6ba1c7a323d7b3af0d85b8268f8b716b0cd362ce73295e0f71d3dd831639",
    "onnx/model.onnx_data": "15d02a315e3b95296700c73d72a436e79facf4e17d919345bed730e98433bcb4",
    "special_tokens_map.json": "76862e765266b85aa9459767e33cbaf13970f327a0e88d1c65846c2ddd3a1ecd",
    "tokenizer.json": "def76fb086971c7867b829c23a26261e38d9d74e02139253b38aeb9df8b4b50a",
    "tokenizer_config.json": "1c45aaa97b2bec1d2e1ab0df53e1b2ed2f9568b871b25ca56095c0b83a5d4e93",
}
def _default_user_embedding_cache_dir() -> Path:
    if sys.platform == "darwin":
        return Path("~/Library/Application Support/Siftark/models/qwen3-embedding-0.6b")
    xdg = os.environ.get("XDG_CACHE_HOME", "").strip()
    base = Path(xdg) if xdg else Path("~/.cache")
    return base / "siftark" / "models" / "qwen3-embedding-0.6b"


USER_EMBEDDING_CACHE_DIR = _default_user_embedding_cache_dir()
LEGACY_EMBEDDING_CACHE_DIR = Path("~/.cache/fastembed")

EMBEDDING_DIM = 1024
MAX_TEXT_CHARS = 8000
_MIN_ONNX_BYTES = 16
REVISION_CACHE_FILENAME = ".siftark_revision_cache.json"
_REVISION_CACHE_VERSION = 1
_MAX_REVISION_CACHE_BYTES = 1024 * 1024


def _valid_file_stamp(value: object) -> bool:
    return isinstance(value, list) and len(value) == 5 and all(type(x) is int for x in value)


def _valid_sha256_hex(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(c in "0123456789abcdef" for c in value)
    )


def _has_symlink(root: Path, paths: Sequence[Path]) -> bool:
    try:
        if stat.S_ISLNK(os.lstat(root).st_mode):
            return True
    except OSError:
        return True
    checked_dirs: set[Path] = {root}
    for path in paths:
        try:
            if stat.S_ISLNK(os.lstat(path).st_mode):
                return True
            parent = path.parent
            while parent != root and parent not in checked_dirs:
                if stat.S_ISLNK(os.lstat(parent).st_mode):
                    return True
                checked_dirs.add(parent)
                if parent == parent.parent:
                    break
                parent = parent.parent
        except OSError:
            return True
    return False


def _read_revision_cache(
    cache_root: Path,
    model_name: str,
    model_dir_key: str,
    *,
    filename: str = REVISION_CACHE_FILENAME,
) -> dict[str, tuple[list[int], str]] | None:
    sidecar = cache_root / filename
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(sidecar, flags)
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as fh:
            st = os.fstat(fh.fileno())
            if not stat.S_ISREG(st.st_mode) or not 0 < st.st_size <= _MAX_REVISION_CACHE_BYTES:
                return None
            data = json.loads(fh.read())
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    if (
        not isinstance(data, dict)
        or data.get("version") != _REVISION_CACHE_VERSION
        or data.get("model") != model_name
        or data.get("model_dir") != model_dir_key
        or not isinstance(data.get("files"), dict)
    ):
        return None
    parsed: dict[str, tuple[list[int], str]] = {}
    for rel_path, entry in data["files"].items():
        if (
            not isinstance(rel_path, str)
            or not isinstance(entry, list)
            or len(entry) != 2
            or not _valid_file_stamp(entry[0])
            or not _valid_sha256_hex(entry[1])
        ):
            return None
        parsed[rel_path] = (entry[0], entry[1])
    return parsed


def _is_inside_app_bundle(path: Path) -> bool:
    return any(part.lower().endswith(".app") for part in path.parts)


def _user_revision_cache_dir() -> Path:
    """Writable user cache dir for revision sidecars (e.g. bundled .app models)."""
    explicit = os.environ.get("SIFTARK_REVISION_CACHE_DIR", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    cfg_path = os.environ.get("SIFTARK_CONFIG_PATH", "").strip()
    if cfg_path:
        return Path(cfg_path).expanduser().parent / "embedding_revision_cache"
    return (
        USER_EMBEDDING_CACHE_DIR.expanduser()
        if sys.platform == "darwin"
        else _default_user_embedding_cache_dir().expanduser()
    )


def _write_revision_cache(
    cache_root: Path,
    model_name: str,
    model_dir_key: str,
    entries: dict[str, tuple[list[int], str]],
    *,
    filename: str = REVISION_CACHE_FILENAME,
    create_dir: bool = False,
) -> None:
    if _is_inside_app_bundle(cache_root):
        return
    if create_dir:
        try:
            cache_root.mkdir(parents=True, exist_ok=True)
        except OSError:
            return
    payload = {
        "version": _REVISION_CACHE_VERSION,
        "model": model_name,
        "model_dir": model_dir_key,
        "files": {rel: [stamp, digest] for rel, (stamp, digest) in sorted(entries.items())},
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    sidecar = cache_root / filename
    tmp_path: Path | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(
            prefix=f"{filename}.",
            suffix=".tmp",
            dir=str(cache_root),
        )
        tmp_path = Path(tmp_name)
        with contextlib.suppress(OSError):
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, sidecar)
        tmp_path = None
    except OSError as exc:
        logger.debug("跳过写入 embedding 指纹缓存（%s）", type(exc).__name__)
    finally:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)


def _iter_embed_batches(
    texts: Sequence[str], *, max_batch_size: int, max_pad_budget: int
) -> list[list[str]]:
    """Split texts into batches bounded by both item count and padded length product."""
    batches: list[list[str]] = []
    batch: list[str] = []
    longest = 0
    for text in texts:
        next_longest = max(longest, len(text))
        # Bound padding as well as count. Long texts remain intact and
        # are embedded alone, rather than discarding source content.
        if batch and (
            len(batch) >= max_batch_size
            or (len(batch) + 1) * next_longest > max_pad_budget
        ):
            batches.append(batch)
            batch, longest = [], 0
        batch.append(text)
        longest = max(longest, len(text))
    if batch:
        batches.append(batch)
    return batches


def _valid_onnx_file(path: Path) -> bool:
    try:
        st = path.stat()
        if st.st_size < _MIN_ONNX_BYTES:
            return False
        with path.open("rb") as fh:
            head = fh.read(16)
    except OSError:
        return False
    if not head or head[0] == 0:
        return False
    # Protobuf field tag wire type must be 0, 1, 2, or 5 (never 3/4/6/7).
    return (head[0] & 0x07) in (0, 1, 2, 5)


def _valid_tokenizer_file(path: Path) -> bool:
    """Fast O(1) stat + head/tail JSON-object check (avoids parsing 11MB tokenizer.json on init)."""
    try:
        st = path.stat()
        if not stat.S_ISREG(st.st_mode) or st.st_size <= 2:
            return False
        with path.open("rb") as fh:
            head = fh.read(64)
            if st.st_size > 64:
                fh.seek(st.st_size - 64)
                tail = fh.read(64)
            else:
                tail = head
    except OSError:
        return False
    head_stripped = head.lstrip()
    tail_stripped = tail.rstrip()
    if not head_stripped.startswith(b"{") or not tail_stripped.endswith(b"}"):
        return False
    after_brace = head_stripped[1:].lstrip()
    return after_brace.startswith(b'"')


def _cache_has_weights(directory: Path) -> tuple[bool, int]:
    """Inspect a cache directory for valid Qwen3 ONNX model weights + tokenizer (zero network)."""
    if not directory.is_dir():
        return False, 0
    onnx_files: list[Path] = []
    tokenizers: list[Path] = []
    for pattern in ("onnx/model.onnx", "model.onnx", "models--*/snapshots/*/onnx/model.onnx"):
        onnx_files.extend(p for p in directory.glob(pattern) if p.is_file() and _valid_onnx_file(p))
    for pattern in ("tokenizer.json", "models--*/snapshots/*/tokenizer.json"):
        tokenizers.extend(
            p for p in directory.glob(pattern) if p.is_file() and _valid_tokenizer_file(p)
        )
    if not onnx_files or not tokenizers:
        return False, 0
    for onnx_path in onnx_files:
        data_file = onnx_path.with_name(onnx_path.name + "_data")
        if data_file.exists() or data_file.is_symlink():
            try:
                if data_file.stat().st_size <= 0:
                    return False, 0
            except OSError:
                return False, 0
    total = 0
    for root_dir, _dirs, files in os.walk(directory):
        for name in files:
            try:
                st = (Path(root_dir) / name).stat(follow_symlinks=False)
                total += st.st_size
            except OSError:
                continue
    return True, total


def _bundled_embedding_cache_dir() -> Path | None:
    """Locate optional bundled model directory inside a packaged macOS .app."""
    try:
        exe = Path(sys.executable).resolve()
        if exe.parent.parent.name == "runtime":
            resources_dir = exe.parents[2]
            for rel in (
                Path("embeddings"),
                Path("models") / "qwen3-embedding-0.6b",
            ):
                candidate = resources_dir / rel
                if candidate.is_dir() and _cache_has_weights(candidate)[0]:
                    return candidate
    except (OSError, IndexError):
        pass
    return None


def resolve_embedding_cache_dir(cache_dir: str | Path | None = None) -> Path:
    """Resolve embedding model cache path: explicit > env > bundled > user dir > legacy cache."""
    if cache_dir is not None:
        return Path(cache_dir).expanduser()
    env_path = os.environ.get("FASTEMBED_CACHE_PATH", "").strip()
    if env_path:
        return Path(env_path).expanduser()
    bundled = _bundled_embedding_cache_dir()
    if bundled is not None:
        return bundled
    user_dir = (
        USER_EMBEDDING_CACHE_DIR.expanduser()
        if sys.platform == "darwin"
        else _default_user_embedding_cache_dir().expanduser()
    )
    if _cache_has_weights(user_dir)[0]:
        return user_dir
    legacy_dir = LEGACY_EMBEDDING_CACHE_DIR.expanduser()
    if _cache_has_weights(legacy_dir)[0]:
        return legacy_dir
    return user_dir


def embedding_cache_status(cache_dir: str | Path | None = None) -> dict[str, Any]:
    """Offline status snapshot for local semantic embedding weights."""
    target = resolve_embedding_cache_dir(cache_dir)
    installed, total_bytes = _cache_has_weights(target)
    size_mb = round(total_bytes / (1024 * 1024), 1) if installed else 0.0
    return {
        "installed": installed,
        "model": DEFAULT_EMBEDDING_MODEL,
        "repo": EMBEDDING_HF_REPO,
        "revision": EMBEDDING_HF_REVISION,
        "path": str(target),
        "size_mb": size_mb,
        "mode": "hybrid" if installed else "fts_only",
        "message": (
            f"本地语义检索模型已就绪（{size_mb:.1f} MB，混合检索模式）。"
            if installed
            else (
                "语义检索模型尚未下载，当前使用 FTS5 关键词检索"
                "（运行 siftark embeddings download 启用语义检索）。"
            )
        ),
    }


def _validate_hf_endpoint(
    hf_endpoint: str,
    *,
    resolver: Callable[[str], Sequence[str]] | None = None,
) -> str:
    """Validate an explicit custom Hugging Face endpoint against SSRF/private networks."""
    from siftark.policy.default import DEFAULT_POLICY_DICT
    from siftark.policy.engine import Policy
    from siftark.policy.network import FETCH_EXTERNAL, NetworkForbidden, NetworkGuard

    cleaned = hf_endpoint.strip()
    guard = NetworkGuard(Policy.from_dict(DEFAULT_POLICY_DICT), resolver=resolver)
    guard.check_url(cleaned, FETCH_EXTERNAL)
    parts = urlsplit(cleaned)
    if parts.scheme.lower() != "https":
        raise NetworkForbidden("insecure_scheme", cleaned)
    return cleaned


def _verify_pinned_snapshot(
    snapshot_dir: Path,
    expected_files: Mapping[str, str] | None = None,
) -> None:
    """Verify all pinned embedding snapshot files exist and match canonical SHA-256 digests."""
    pinned = EMBEDDING_PINNED_FILES if expected_files is None else expected_files
    for rel_path, expected_sha in pinned.items():
        file_path = snapshot_dir / rel_path
        if not file_path.is_file():
            raise ValueError(f"离线检索模型校验失败：缺少文件 {rel_path}")
        actual_sha = sha256_file(file_path)
        if actual_sha != expected_sha:
            raise ValueError(f"离线检索模型校验失败：文件 {rel_path} SHA-256 不匹配")


def _reset_embedder_if_loaded() -> None:
    """Reset the lazy embedder singleton/cooldown without creating a static import cycle."""
    factory_mod = sys.modules.get("siftark.search.embedder_factory")
    if factory_mod is not None:
        reset_fn = getattr(factory_mod, "reset_embedder", None)
        if callable(reset_fn):
            reset_fn(close_previous=False)


def _call_custom_downloader(
    downloader: Callable[..., str],
    *,
    cache_dir: str,
    endpoint: str | None,
) -> str:
    kwargs: dict[str, Any] = {
        "repo_id": EMBEDDING_HF_REPO,
        "revision": EMBEDDING_HF_REVISION,
        "cache_dir": cache_dir,
    }
    optional: dict[str, Any] = {
        "token": False,
        "allow_patterns": list(EMBEDDING_PINNED_FILES),
    }
    if endpoint is not None:
        optional["endpoint"] = endpoint
    try:
        sig = inspect.signature(downloader)
        accepts_varkw = any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
        for key, value in optional.items():
            if accepts_varkw or key in sig.parameters:
                kwargs[key] = value
    except (TypeError, ValueError):
        pass
    return str(downloader(**kwargs))


def download_embeddings(
    cache_dir: str | Path | None = None,
    *,
    hf_endpoint: str | None = None,
    downloader: Callable[..., str] | None = None,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
    cancel_event: threading.Event | None = None,
    verify_hashes: bool | None = None,
    resolver: Callable[[str], Sequence[str]] | None = None,
) -> dict[str, Any]:
    """Explicitly download the pinned Qwen3-Embedding-0.6B ONNX snapshot into user cache."""

    def _emit(stage: str, message: str) -> None:
        if progress_callback is not None:
            progress_callback({"stage": stage, "message": message})

    def _check_cancel() -> None:
        if cancel_event is not None and cancel_event.is_set():
            _emit("cancelled", "下载已取消。")
            raise RuntimeError("download_cancelled")

    validated_endpoint: str | None = None
    if hf_endpoint is not None and hf_endpoint.strip():
        validated_endpoint = _validate_hf_endpoint(hf_endpoint, resolver=resolver)

    default_target = (
        USER_EMBEDDING_CACHE_DIR
        if sys.platform == "darwin"
        else _default_user_embedding_cache_dir()
    )
    target = (
        Path(cache_dir).expanduser()
        if cache_dir is not None
        else Path(
            os.environ.get("FASTEMBED_CACHE_PATH", "").strip() or str(default_target)
        ).expanduser()
    )
    _check_cancel()
    target.mkdir(parents=True, exist_ok=True)
    _emit("starting", "正在准备下载本地语义检索模型…")

    # Temporarily clear offline guards set by lazy_embedder() so explicit in-process
    # downloads can reach Hugging Face without poisoning subsequent queries.
    # Never mutate global HF_ENDPOINT: pass endpoint explicitly to snapshot_download.
    saved_env = {
        key: os.environ.pop(key, None)
        for key in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE")
    }
    hf_constants = sys.modules.get("huggingface_hub.constants")
    saved_hf_offline = (
        getattr(hf_constants, "HF_HUB_OFFLINE", None) if hf_constants is not None else None
    )
    if hf_constants is not None and hasattr(hf_constants, "HF_HUB_OFFLINE"):
        hf_constants.HF_HUB_OFFLINE = False
    try:
        _check_cancel()
        _emit("downloading", "正在下载模型权重…")
        if downloader is not None:
            snapshot_str = _call_custom_downloader(
                downloader,
                cache_dir=str(target),
                endpoint=validated_endpoint,
            )
        else:
            from huggingface_hub import snapshot_download

            dl_kwargs: dict[str, Any] = {
                "repo_id": EMBEDDING_HF_REPO,
                "revision": EMBEDDING_HF_REVISION,
                "cache_dir": str(target),
                "allow_patterns": list(EMBEDDING_PINNED_FILES),
                "token": False,
            }
            if validated_endpoint is not None:
                dl_kwargs["endpoint"] = validated_endpoint
            snapshot_str = str(snapshot_download(**dl_kwargs))
    finally:
        for key, prev in saved_env.items():
            if prev is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = prev
        if hf_constants is not None and saved_hf_offline is not None:
            hf_constants.HF_HUB_OFFLINE = saved_hf_offline

    _check_cancel()
    _emit("finalizing", "正在校验并整理模型文件…")
    should_verify = (downloader is None) if verify_hashes is None else bool(verify_hashes)
    if should_verify:
        snap_path = (
            Path(snapshot_str)
            if snapshot_str
            else (
                target
                / ("models--" + EMBEDDING_HF_REPO.replace("/", "--"))
                / "snapshots"
                / EMBEDDING_HF_REVISION
            )
        )
        _verify_pinned_snapshot(snap_path)
    provider = FastembedProvider(cache_dir=str(target))
    provider._materialize_onnx_links(
        [
            {
                "model": DEFAULT_EMBEDDING_MODEL,
                "sources": {"hf": EMBEDDING_HF_REPO},
                "model_file": "onnx/model.onnx",
            }
        ]
    )
    status = embedding_cache_status(target)
    if status.get("installed"):
        _reset_embedder_if_loaded()
    _emit("done", status["message"])
    return status


@dataclass(frozen=True)
class EmbeddingCaps:
    """Embedding 提供方能力声明（provider / 模型名 / 维度）。"""

    provider_name: str
    model_name: str
    dim: int


class EmbeddingProvider(Protocol):
    """向量提供方接口（索引构建与查询的唯一依赖；换 provider 不改调用方）。"""

    def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        """文本批量向量化（与入参等长、顺序一致；空文本 → 全零向量）。"""
        ...

    def caps(self) -> EmbeddingCaps:
        """能力声明（必须可离线返回，不触发模型加载）。"""
        ...

    def weights_digest(self) -> dict[str, str] | None:
        """模型权重指纹（关键文件 → sha256），用于索引 marker 钉定权重。

        未加载模型（构造后未 embed）或权重文件不可解析 → None（调用方
        记 ``"unpinned"``）；已加载 → ``{相对路径: sha256hex}``。必须可
        离线返回（只读本地文件，不触网）。
        """
        ...


def clean_text(text: str) -> str:
    """入模前清洗：strip + 超长截断（8192 token 上限按字符保守 8000）。

    两个 Provider 共用同一清洗口径，保证 Fake 测试与真模型行为一致
    （空串判定、截断长度）。
    """
    stripped = (text or "").strip()
    if len(stripped) > MAX_TEXT_CHARS:
        return stripped[:MAX_TEXT_CHARS]
    return stripped


class FastembedProvider:
    """fastembed 本地 embedding（重对象：构造轻，首次 embed 才加载模型）。

    - 构造轻；默认通过可回收的离线子进程运行，同一时刻一个推理，默认线程
      按 Apple Silicon P 核上限取 ``min(6, P 核)``。批次限制数量与填充长度，
      批内按长度排序减少 padding，单条文本的清洗口径不变；
    - 默认 :meth:`caps` 返回固定模型元信息，不导入重依赖；自定义模型
      查已安装 fastembed 的元数据，未知模型如实失败；
    - 空文本（strip 后为空）→ 全零向量 + warning，不 raise（索引侧对
      空文档另行跳过，这里只兜 provider 协议口径）。
    """

    def __init__(
        self, *, model: str = DEFAULT_EMBEDDING_MODEL, cache_dir: str | None = None,
        isolated: bool = True, threads: int | None = None,
    ) -> None:
        from siftark.search.embedding_process import default_embedding_threads

        self._model_name = model
        self._cache_dir = str(resolve_embedding_cache_dir(cache_dir))
        self._embedding: TextEmbedding | None = None
        self._load_lock = threading.Lock()
        self._weights_digest: dict[str, str] | None = None
        self._isolated = isolated
        self._threads = default_embedding_threads() if threads is None else max(1, int(threads))
        self._worker = None
        self._call_lock = threading.RLock()
        self._state_lock = threading.RLock()
        self._closed = False
        self._native_load_stamps: dict[str, list[int]] = {}
        # Query vectors only, keyed by digest; no source text or search results.
        self._query_cache: OrderedDict[bytes, tuple[float, ...]] = OrderedDict()

    @property
    def model_loaded(self) -> bool:
        return self._embedding is not None or bool(self._worker and self._worker.loaded)

    def close(self) -> None:
        """Release the local worker at application shutdown/reset."""
        with self._state_lock:
            self._closed = True
            worker, self._worker = self._worker, None
            self._query_cache.clear()
        if worker:
            worker.close()

    def _process(self):
        with self._state_lock:
            if self._closed:
                raise RuntimeError("embedding_closed")
            if self._worker is None:
                from siftark.search.embedding_process import EmbeddingProcess

                self._worker = EmbeddingProcess(
                    self._model_name, self._cache_dir, self.caps().dim, threads=self._threads,
                )
            return self._worker

    def caps(self) -> EmbeddingCaps:
        """离线能力声明（读 fastembed 模型描述表，不触网不加载权重）。"""
        # Default model and index dimensions are fixed. No ONNX/numpy imports
        # are needed just to validate metadata on every query.
        if self._model_name == DEFAULT_EMBEDDING_MODEL:
            return EmbeddingCaps("fastembed", self._model_name, EMBEDDING_DIM)
        from fastembed import TextEmbedding  # custom models: installed metadata

        dim = int(TextEmbedding.get_embedding_size(self._model_name))
        return EmbeddingCaps(provider_name="fastembed", model_name=self._model_name, dim=dim)

    def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        """批量向量化（非空文本合并成一批喂给模型，空文本按位补零向量）。

        默认在离线子进程首次加载已缓存模型，缺件如实失败；重复单查询
        使用最多 128 条指纹键向量缓存，原文与数据库检索结果不缓存。
        onnxruntime 的 CPU 内存 arena 跨批只增不减（P01 复验 live 实测：
        分批索引 ~180 段时峰值累积，系统以压缩内存+swap 兜底，进程被
        SIGKILL）——固定 ``enable_cpu_mem_arena=False`` 换平坦峰值
        （实测 embed 正常、维度一致）。
        """
        if self._closed:
            raise RuntimeError("embedding_closed")
        cleaned = [clean_text(t) for t in texts]
        empty_positions = [i for i, text in enumerate(cleaned) if not text]
        if empty_positions:
            logger.warning(
                "embedding 收到 %d 条空文本（strip 后为空）→ 该位返回全零向量",
                len(empty_positions),
            )
        targets = [i for i, text in enumerate(cleaned) if text]
        results: list[list[float] | None] = [None] * len(texts)
        if targets:
            ordered_targets = sorted(targets, key=lambda i: len(cleaned[i]))
            nonempty = [cleaned[i] for i in ordered_targets]
            if self._isolated:
                vectors = self._embed_isolated(nonempty)
            else:
                from siftark.search.embedding_process import (
                    MAX_EMBED_BATCH_SIZE,
                    MAX_EMBED_PAD_BUDGET,
                )

                if self._embedding is None:
                    with self._load_lock:
                        if self._embedding is None:
                            self._load_model()
                vectors = []
                for batch in _iter_embed_batches(
                    nonempty,
                    max_batch_size=MAX_EMBED_BATCH_SIZE,
                    max_pad_budget=MAX_EMBED_PAD_BUDGET,
                ):
                    vectors.extend(self._embedding.embed(batch, batch_size=MAX_EMBED_BATCH_SIZE))
            for i, vector in zip(ordered_targets, vectors, strict=True):
                results[i] = [float(x) for x in vector]
        zero_dim = self.caps().dim  # caps 离线元数据查询，不加载模型
        return [r if r is not None else [0.0] * zero_dim for r in results]

    def _embed_isolated(self, texts: list[str]) -> list[list[float]]:
        from siftark.search.embedding_process import (
            MAX_EMBED_BATCH_SIZE,
            MAX_EMBED_PAD_BUDGET,
        )

        with self._call_lock:
            process = self._process()
            pinned = process.ensure_revision()
            key = hashlib.sha256(texts[0].encode()).digest() if len(texts) == 1 else None
            with self._state_lock:
                if self._closed:
                    raise RuntimeError("embedding_closed")
                if pinned and key is not None and key in self._query_cache:
                    self._query_cache.move_to_end(key)
                    return [list(self._query_cache[key])]
            out: list[list[float]] = []
            for batch in _iter_embed_batches(
                texts,
                max_batch_size=MAX_EMBED_BATCH_SIZE,
                max_pad_budget=MAX_EMBED_PAD_BUDGET,
            ):
                out.extend(process.embed(batch))
            with self._state_lock:
                if self._closed:
                    raise RuntimeError("embedding_closed")
                if key is not None and process.ensure_revision():
                    self._query_cache[key] = tuple(out[0])
                    while len(self._query_cache) > 128:
                        self._query_cache.popitem(last=False)
            return out

    def _load_model(self) -> None:
        from fastembed import TextEmbedding

        models = (
            TextEmbedding.list_supported_models()
            if hasattr(TextEmbedding, "list_supported_models")
            else []
        )
        self._materialize_onnx_links(models)
        kwargs = {
            "model_name": self._model_name,
            "cache_dir": self._cache_dir,
            "extra_session_options": {"enable_cpu_mem_arena": False},
            "threads": self._threads,
        }
        def construct():
            before = self._cached_weight_stamps(models)
            embedding = TextEmbedding(**kwargs)
            after = self._cached_weight_stamps(models)
            if before != after:
                raise RuntimeError("weights_changed")
            self._native_load_stamps = before
            return embedding

        try:
            self._embedding = construct()
        except Exception:
            # A cold HF download creates symlinks. Recent ONNX Runtime rejects
            # external data resolving outside model.onnx's directory. Replace
            # only these cached links with identical local files, retaining the
            # validator and all weight bytes. Never relax ONNX's path checks.
            if not self._materialize_onnx_links(models):
                raise
            self._embedding = construct()

    def _cached_weight_stamps(self, models: Sequence[dict]) -> dict[str, list[int]]:
        """Cover the actual native constructor, before its model directory is known."""
        from siftark.search.embedding_process import file_stamp

        model = next((m for m in models if m.get("model") == self._model_name), {})
        repo = model.get("sources", {}).get("hf")
        model_file = model.get("model_file")
        if not repo or not model_file:
            return {}
        base = Path(self._cache_dir).resolve() / (
            "models--" + repo.replace("/", "--")
        ) / "snapshots"
        paths = []
        for onnx in base.glob("*/" + model_file):
            snapshot = onnx.parents[len(Path(model_file).parts) - 1]
            paths.extend(onnx.parent.glob(onnx.name + "*"))
            paths.append(snapshot / "tokenizer.json")
        return {str(p.absolute()): file_stamp(str(p)) for p in paths if p.is_file()}

    def _materialize_onnx_links(self, models: Sequence[dict]) -> int:
        model = next((m for m in models if m.get("model") == self._model_name), {})
        repo = model.get("sources", {}).get("hf")
        model_file = model.get("model_file")
        if not repo or not model_file:
            return 0
        root = Path(self._cache_dir).resolve()
        base = root / ("models--" + repo.replace("/", "--")) / "snapshots"
        changed = 0
        for onnx in base.glob("*/" + model_file):
            for path in onnx.parent.iterdir():
                if not path.is_symlink() or not (
                    path.name.endswith(".onnx") or path.name.endswith(".onnx_data")
                ):
                    continue
                source = path.resolve(strict=True)
                if root not in source.parents:
                    raise ValueError("ONNX cache link escapes cache root")
                temp = path.with_name("." + path.name + "." + uuid.uuid4().hex)
                try:
                    try:
                        os.link(source, temp)
                    except OSError:
                        shutil.copyfile(source, temp)
                    os.replace(temp, path)
                    changed += 1
                finally:
                    temp.unlink(missing_ok=True)
        return changed

    def weights_digest(self) -> dict[str, str] | None:
        """权重钉定指纹：模型缓存目录关键文件的 sha256（首次 embed 后可用）。

        - 构造后未 embed（模型未加载）→ None；调用方据此记 ``"unpinned"``；
        - 模型已加载时对缓存目录（fastembed hub 布局的 snapshot 目录，经
          TextEmbedding 内部 ``_model_dir`` 解析，0.1.9 实测存在）里
          **存在**的关键文件计算 sha256：``onnx/model.onnx*``（glob 覆盖
          model.onnx / model.onnx_data 等外部权重变体）+ ``tokenizer.json``
          ——存在才算，缺的文件不进指纹；目录/属性不可解析 → None（如
          实 unpinned，不虚构）；fastembed 未来版本挪走 ``_model_dir``
          同样降级为 None，不炸 reindex；
        - 纯本地文件读取（离线）；GB 级权重哈希耗时秒级，成功结果单实例
          缓存（None 不缓存——未 embed 时先问过、之后再 embed 的实例
          仍能给出指纹）。
        """
        if self._isolated and self._embedding is None:
            return self._worker.weights_digest() if self._worker else None
        if self._weights_digest is None and self._embedding is not None:
            self._weights_digest = self._hash_model_dir()
        return self._weights_digest

    def _model_dir_paths(self) -> tuple[Path, list[Path]] | None:
        # getattr 链防御：fastembed 内部属性（snapshot 目录，实测
        # TextEmbedding(...).model._model_dir，见模块 docstring 的实装纪律）
        model = getattr(self._embedding, "model", None)
        model_dir = getattr(model, "_model_dir", None)
        if model_dir is None:
            return None
        root = Path(model_dir)
        if not root.is_dir():
            return None
        candidates = sorted(root.glob("onnx/model.onnx*")) + [root / "tokenizer.json"]
        paths = [path for path in candidates if path.is_file()]
        return (root, paths) if paths else None

    def _revision_cache_target(self, root: Path) -> tuple[Path, str, str, bool] | None:
        """Return ``(sidecar_dir, model_dir_key, filename, create_dir)`` for revision caching.

        For read-only / bundled ``.app`` models, store the sidecar inside the writable
        user cache dir keyed by the resolved model path so ``.app`` bundles are never
        mutated AND never re-hash 1.2GB ONNX weights on every restart.
        """
        try:
            cache_root = Path(self._cache_dir).resolve()
            root_resolved = root.resolve()
            bundled = _bundled_embedding_cache_dir()
            in_bundle = (
                _is_inside_app_bundle(cache_root)
                or _is_inside_app_bundle(root_resolved)
                or (bundled is not None and cache_root == bundled.resolve())
            )
            if in_bundle:
                user_dir = _user_revision_cache_dir()
                if _is_inside_app_bundle(user_dir):
                    return None
                path_hash = hashlib.sha256(str(root_resolved).encode("utf-8")).hexdigest()[:16]
                filename = f".siftark_revision_cache.{path_hash}.json"
                return user_dir, str(root_resolved), filename, True
            if not cache_root.is_dir():
                return None
            if root_resolved == cache_root:
                return cache_root, ".", REVISION_CACHE_FILENAME, False
            if cache_root in root_resolved.parents:
                return (
                    cache_root,
                    root_resolved.relative_to(cache_root).as_posix(),
                    REVISION_CACHE_FILENAME,
                    False,
                )
        except OSError:
            return None
        return None

    def local_revision(self) -> dict:
        """Worker-only fingerprint and file stamps, without exposing file paths in logs."""
        from siftark.search.embedding_process import file_stamp

        if self._isolated:
            raise RuntimeError("worker_only")
        if self._embedding is None:
            self._load_model()
        model_paths = self._model_dir_paths()
        paths = model_paths[1] if model_paths is not None else []
        before = {str(p.absolute()): file_stamp(str(p)) for p in paths}
        if self._native_load_stamps and any(
            self._native_load_stamps.get(path) != stamp for path, stamp in before.items()
        ):
            raise RuntimeError("weights_changed")
        if self._weights_digest is None and model_paths is not None:
            self._weights_digest = self._hash_model_dir(
                model_paths=model_paths, before_stamps=before
            )
        weights = self._weights_digest or {}
        after = {str(p.absolute()): file_stamp(str(p)) for p in paths}
        if before != after:
            raise RuntimeError("weights_changed")
        return {"weights": weights, "files": after}

    def _hash_model_dir(
        self,
        *,
        model_paths: tuple[Path, list[Path]] | None = None,
        before_stamps: dict[str, list[int]] | None = None,
    ) -> dict[str, str] | None:
        """解析模型目录并对关键文件求 sha256（命中 sidecar 5 元组缓存则跳过哈希）。"""
        from siftark.search.embedding_process import file_stamp

        resolved = model_paths if model_paths is not None else self._model_dir_paths()
        if resolved is None:
            return None
        root, paths = resolved
        try:
            stamps = (
                before_stamps
                if before_stamps is not None
                else {str(p.absolute()): file_stamp(str(p)) for p in paths}
            )
        except OSError:
            return None
        rel_stamps = {p.relative_to(root).as_posix(): stamps[str(p.absolute())] for p in paths}
        target = self._revision_cache_target(root)
        if target is not None:
            sidecar_dir, model_dir_key, sidecar_name, _create_dir = target
            if not _has_symlink(root, paths):
                cached = _read_revision_cache(
                    sidecar_dir, self._model_name, model_dir_key, filename=sidecar_name
                )
                if (
                    cached is not None
                    and set(cached.keys()) == set(rel_stamps.keys())
                    and all(cached[rel][0] == stamp for rel, stamp in rel_stamps.items())
                ):
                    return {rel: cached[rel][1] for rel in rel_stamps}
        digests = {
            path.relative_to(root).as_posix(): sha256_file(path)
            for path in paths
            if path.is_file()
        }
        if not digests:
            return None
        if target is not None and set(digests.keys()) == set(rel_stamps.keys()):
            try:
                after_stamps = {str(p.absolute()): file_stamp(str(p)) for p in paths}
            except OSError:
                after_stamps = None
            if after_stamps == stamps:
                sidecar_dir, model_dir_key, sidecar_name, create_dir = target
                _write_revision_cache(
                    sidecar_dir,
                    self._model_name,
                    model_dir_key,
                    {rel: (rel_stamps[rel], digests[rel]) for rel in digests},
                    filename=sidecar_name,
                    create_dir=create_dir,
                )
        return digests


class FakeEmbeddingProvider:
    """确定性测试向量（sha256(text) 播种伪随机）：同文本同向量，跨进程稳定。

    放生产包（无第三方依赖）：drill / 冒烟可复用——对真 vec_docs 表使用
    时需 ``dim=1024``（默认 8 只用于纯内存断言；维度不匹配会被
    vecindex 在入口处以 ValueError 拒绝）。

    **不具语义**：相近文本不产生相近向量。语义排序行为请用手工构造的
    向量表 provider 测试（见 tests/search/test_vecindex.py）。
    """

    def __init__(self, dim: int = 8) -> None:
        self._dim = dim
        self._embedded = False

    def caps(self) -> EmbeddingCaps:
        return EmbeddingCaps(provider_name="fake", model_name="fake-sha256-v1", dim=self._dim)

    def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        self._embedded = True
        dim = self._dim
        out: list[list[float]] = []
        for raw in texts:
            text = clean_text(raw)
            if not text:
                out.append([0.0] * dim)
                continue
            digest = hashlib.sha256(text.encode("utf-8")).digest()
            # 确定性伪向量：sha256 计数器模式展开（同文本同向量——替身契约）。
            # 曾用 random.Random(sha256 种子)，Mimosa 低危「不安全随机」四次
            # 提示；此处本就非安全场景，改纯哈希构造语义不变、无 RNG。
            out.append(
                [
                    (
                        int.from_bytes(
                            hashlib.sha256(digest + i.to_bytes(4, "big")).digest()[:8], "big"
                        )
                        / 2**64
                    )
                    * 2.0
                    - 1.0
                    for i in range(dim)
                ]
            )
        return out

    def weights_digest(self) -> dict[str, str] | None:
        """契约替身（钉定两态）：未 embed → None；embed 过 → 确定性伪指纹。

        与 FastembedProvider 保持同一契约形态（None/字典两态、离线、
        幂等），供 reindex marker 与测试断言；伪指纹对模型名取 sha256，
        无真实文件可哈希。
        """
        if not self._embedded:
            return None
        return {"fake-sha256-v1": hashlib.sha256(b"fake-sha256-v1").hexdigest()}
