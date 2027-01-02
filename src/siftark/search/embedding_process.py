"""Private local inference: bounded stdio RPC, cancellation and idle reclamation."""

from __future__ import annotations

import atexit
import json
import math
import os
import selectors
import subprocess
import sys
import threading
import time
from functools import lru_cache
from pathlib import Path

MAX_REPLY_BYTES = 2 * 1024 * 1024
MAX_EMBED_BATCH_SIZE = 32
MAX_EMBED_PAD_BUDGET = 8192
IDLE_SECONDS = 900.0
REQUEST_TIMEOUT = 120.0


_SAFE_WORKER_ERRORS: frozenset[str] = frozenset(
    {
        "weights_changed",
        "bad_json",
        "wrong_dim",
        "invalid_revision",
        "missing_revision",
        "invalid_input",
        "invalid_operation",
        "worker_exited",
        "worker_closed",
        "worker_cooldown",
        "reply_too_large",
        "inference_failed",
        "model_not_found",
        "cache_missing",
        "runtime_unavailable",
        "oom",
    }
)

_SAFE_WORKER_ERROR_TYPES: frozenset[str] = frozenset(
    {
        "ValueError",
        "RuntimeError",
        "FileNotFoundError",
        "MemoryError",
        "ModuleNotFoundError",
        "ImportError",
        "OSError",
        "PermissionError",
        "JSONDecodeError",
        "TypeError",
        "KeyError",
    }
)


class EmbeddingWorkerError(RuntimeError):
    """Sanitized local inference/transport failure."""

    def __init__(self, code: str, *, error_type: str | None = None) -> None:
        self.code = code
        self.error_type = error_type
        message = f"{code}:{error_type}" if (error_type and code == "inference_failed") else code
        super().__init__(message)


def file_stamp(path: str) -> list[int]:
    stat = Path(path).stat()
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]


@lru_cache(maxsize=1)
def default_embedding_threads() -> int:
    """Resolve default CPU threads, capped at min(6, P-cores) on Apple Silicon."""
    if sys.platform == "darwin":
        try:
            proc = subprocess.run(
                ["sysctl", "-n", "hw.perflevel0.physicalcpu"],
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
            if proc.returncode == 0:
                perf_cores = int(proc.stdout.strip())
                if perf_cores > 0:
                    return max(1, min(6, perf_cores))
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    return max(1, min(6, os.cpu_count() or 2))


def _resolve_idle_seconds(default: float) -> float:
    raw = os.environ.get("SIFTARK_EMBED_IDLE_SECONDS", "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    if not math.isfinite(value) or value <= 0:
        return default
    return value


class EmbeddingProcess:
    def __init__(
        self, model: str, cache_dir: str, dim: int, *, threads: int | None = None,
        idle_seconds: float | None = None, timeout: float = REQUEST_TIMEOUT,
        command: list[str] | None = None,
    ) -> None:
        self.model, self.cache_dir, self.dim = model, cache_dir, dim
        self.threads = default_embedding_threads() if threads is None else max(1, int(threads))
        self.idle_seconds = (
            _resolve_idle_seconds(IDLE_SECONDS) if idle_seconds is None else idle_seconds
        )
        self.timeout = timeout
        self._command = command
        self._process: subprocess.Popen | None = None
        self._lock = threading.RLock()  # Serializes inference, never shutdown.
        self._state_lock = threading.RLock()  # Short lifecycle operations only.
        self._timer: threading.Timer | None = None
        self._generation = 0
        self._closed = False
        self._loaded = False
        self._retry_after = 0.0
        self._registered = False
        self._revision: dict | None = None

    @property
    def loaded(self) -> bool:
        process = self._process
        return bool(self._loaded and process and process.poll() is None)

    @property
    def pid(self) -> int | None:
        process = self._process
        return process.pid if process and process.poll() is None else None

    def ensure_revision(self) -> bool:
        """Cheap cache check; never load the model or hash GBs on a cache hit."""
        if self._closed:
            raise EmbeddingWorkerError("worker_closed")
        revision = self._revision
        if revision is None:
            return False
        try:
            if any(file_stamp(path) != stamp for path, stamp in revision["files"].items()):
                raise ValueError("changed")
        except (OSError, ValueError):
            self.invalidate()
            raise EmbeddingWorkerError("weights_changed") from None
        return bool(revision["weights"])

    def weights_digest(self) -> dict[str, str] | None:
        self.ensure_revision()
        return dict(self._revision["weights"]) if self._revision else None

    def _start(self) -> subprocess.Popen:
        # Holding the state lock over Popen prevents a close/start race. Loading
        # and pipe IO happen outside it, so close can terminate blocked inference.
        with self._state_lock:
            if self._closed:
                raise EmbeddingWorkerError("worker_closed")
            if time.monotonic() < self._retry_after:
                raise EmbeddingWorkerError("worker_cooldown")
            if self._process and self._process.poll() is None:
                return self._process
            self._stop()
            command = self._command or [
                sys.executable, "-B", "-u", "-m", "siftark.search.embedding_worker",
                "--model", self.model, "--cache-dir", self.cache_dir,
                "--threads", str(self.threads), "--parent-pid", str(os.getpid()),
            ]
            # No API keys, proxy settings, tracing destinations or telemetry.
            env = {
                key: os.environ[key]
                for key in ("HOME", "PATH", "TMPDIR", "SYSTEMROOT", "XDG_CACHE_HOME")
                if key in os.environ
            }
            env.update({
                "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
                "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
                "HF_HUB_DISABLE_TELEMETRY": "1", "TOKENIZERS_PARALLELISM": "false",
                "OMP_NUM_THREADS": str(self.threads), "OPENBLAS_NUM_THREADS": str(self.threads),
                "MKL_NUM_THREADS": str(self.threads), "VECLIB_MAXIMUM_THREADS": str(self.threads),
            })
            process = subprocess.Popen(
                command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, env=env, bufsize=0,
            )
            self._process = process
            os.set_blocking(process.stdin.fileno(), False)
            os.set_blocking(process.stdout.fileno(), False)
            if not self._registered:
                atexit.register(self.close)
                self._registered = True
            return process

    def _exchange(self, process: subprocess.Popen, request: dict) -> dict:
        assert process.stdin and process.stdout
        payload = memoryview((json.dumps(request, ensure_ascii=False) + "\n").encode())
        deadline = time.monotonic() + self.timeout
        output = bytearray()
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdin, selectors.EVENT_WRITE)
            while payload:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    raise TimeoutError("embedding_timeout")
                sent = os.write(process.stdin.fileno(), payload[:65536])
                payload = payload[sent:]
            selector.unregister(process.stdin)
            selector.register(process.stdout, selectors.EVENT_READ)
            while b"\n" not in output:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    raise TimeoutError("embedding_timeout")
                chunk = os.read(process.stdout.fileno(), 65536)
                if not chunk:
                    raise EmbeddingWorkerError("worker_exited")
                output.extend(chunk)
                if len(output) > MAX_REPLY_BYTES:
                    raise EmbeddingWorkerError("reply_too_large")
        reply = json.loads(output)
        if not isinstance(reply, dict) or reply.get("id") != request["id"]:
            raise EmbeddingWorkerError("invalid_reply")
        if reply.get("ok") is not True:
            err_code = reply.get("error")
            raw_type = reply.get("error_type")
            safe_type = (
                raw_type
                if isinstance(raw_type, str) and raw_type in _SAFE_WORKER_ERROR_TYPES
                else None
            )
            if isinstance(err_code, str) and err_code in _SAFE_WORKER_ERRORS:
                raise EmbeddingWorkerError(err_code, error_type=safe_type)
            raise EmbeddingWorkerError("inference_failed", error_type=safe_type)
        return reply

    def _accept_revision(self, revision: dict) -> None:
        if not isinstance(revision, dict):
            raise EmbeddingWorkerError("missing_revision")
        weights, files = revision.get("weights"), revision.get("files")
        if not isinstance(weights, dict) or not isinstance(files, dict) or any(
            not isinstance(k, str) or not isinstance(v, str) or len(v) != 64
            or any(c not in "0123456789abcdef" for c in v) for k, v in weights.items()
        ):
            raise EmbeddingWorkerError("invalid_revision")
        root = Path(self.cache_dir).resolve()
        for path, stamp in files.items():
            if not isinstance(path, str) or not Path(path).is_absolute() or (
                root not in Path(path).resolve().parents
            ) or not isinstance(stamp, list) or len(stamp) != 5 or any(
                type(x) is not int for x in stamp
            ) or file_stamp(path) != stamp:
                raise EmbeddingWorkerError("invalid_revision")
        # Worker reloads must produce precisely the pinned model/tokenizer. The
        # model cannot silently change beneath an existing vector index/cache.
        if self._revision is not None and revision != self._revision:
            raise EmbeddingWorkerError("weights_changed")
        self._revision = revision

    def request(self, op: str, **kwargs) -> dict:
        with self._lock:
            self.ensure_revision()
            with self._state_lock:
                if self._timer:
                    self._timer.cancel()
                    self._timer = None
                self._generation += 1
                generation = self._generation
            try:
                process = self._start()
                reply = self._exchange(process, {
                    "id": generation, "op": op,
                    "revision": self._revision, **kwargs,
                })
                if op == "embed":
                    self._accept_revision(reply.get("revision"))
                with self._state_lock:
                    if self._closed:
                        raise EmbeddingWorkerError("worker_closed")
                    self._loaded = bool(reply.get("loaded"))
                    self._timer = threading.Timer(self.idle_seconds, self._expire, (generation,))
                    self._timer.daemon = True
                    self._timer.start()
                return reply
            except Exception as exc:
                self._stop()
                self._retry_after = time.monotonic() + 30.0
                if isinstance(exc, TimeoutError):
                    raise TimeoutError("embedding_timeout") from None
                if isinstance(exc, EmbeddingWorkerError):
                    raise
                if isinstance(exc, json.JSONDecodeError):
                    raise EmbeddingWorkerError("bad_json") from None
                raise EmbeddingWorkerError("embedding_unavailable") from None

    def embed(self, texts: list[str]) -> list[list[float]]:
        reply = self.request("embed", texts=texts)
        vectors = reply.get("vectors")
        if not isinstance(vectors, list) or len(vectors) != len(texts):
            self.invalidate()
            raise EmbeddingWorkerError("invalid_vectors")
        for vector in vectors:
            if not isinstance(vector, list) or len(vector) != self.dim or any(
                not isinstance(x, (int, float)) or isinstance(x, bool) or not math.isfinite(x)
                for x in vector
            ):
                self.invalidate()
                raise EmbeddingWorkerError("invalid_vectors")
        return vectors

    def invalidate(self) -> None:
        self._stop()
        self._retry_after = time.monotonic() + 30.0

    def _expire(self, generation: int) -> None:
        # Reap before a new request can start another model. Unlike close(),
        # an idle timer may wait for RPC; a newer generation makes it a no-op.
        with self._lock, self._state_lock:
            if generation == self._generation:
                self._stop()

    def _stop(self) -> None:
        with self._state_lock:
            if self._timer:
                self._timer.cancel()
                self._timer = None
            process, self._process = self._process, None
            self._loaded = False
        if process:
            try:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=2)
            finally:
                for pipe in (process.stdin, process.stdout):
                    if pipe:
                        pipe.close()

    def close(self) -> None:
        with self._state_lock:
            self._closed = True
            self._generation += 1
            if self._registered:
                atexit.unregister(self.close)
                self._registered = False
        self._stop()
