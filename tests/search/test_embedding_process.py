"""Bounded local worker lifecycle, without weights/network/real library data."""

from __future__ import annotations

import concurrent.futures
import hashlib
import sys
import time

import pytest

from siftark.search.embedding_process import EmbeddingProcess, EmbeddingWorkerError
from siftark.search.embeddings import EMBEDDING_DIM, FastembedProvider

FAKE_WORKER = """
import json, sys
for line in sys.stdin:
    request = json.loads(line)
    vectors = [[float(len(t)), 1.0] for t in request.get('texts', [])]
    print(json.dumps({'id': request['id'], 'ok': True, 'loaded': True,
                      'vectors': vectors, 'weights': {'model.onnx': 'a'*64},
                      'revision': {'weights': {'model.onnx': 'a'*64}, 'files': {}}}), flush=True)
"""


def worker(*, script=FAKE_WORKER, idle_seconds=10, timeout=3):
    return EmbeddingProcess(
        "local-test", "/not-a-model-cache", 2, idle_seconds=idle_seconds, timeout=timeout,
        command=[sys.executable, "-u", "-c", script],
    )


def wait_until(predicate):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("condition did not become true")


def test_idle_reclaims_process_then_next_request_restarts():
    process = worker(idle_seconds=0.05)
    try:
        assert process.pid is None and not process.loaded
        assert process.embed(["first"]) == [[5.0, 1.0]]
        old = process._process
        old_pid = process.pid
        wait_until(lambda: process.pid is None)
        wait_until(lambda: old.poll() is not None)
        assert old.poll() is not None and not process.loaded
        assert process.embed(["new"]) == [[3.0, 1.0]]
        assert process.pid != old_pid
    finally:
        process.close()


def test_close_reaps_process_and_closes_both_pipes():
    process = worker()
    process.embed(["a"])
    child = process._process
    process.close()
    assert child.poll() is not None
    assert child.stdin.closed and child.stdout.closed
    assert process.pid is None
    process.close()
    with pytest.raises(EmbeddingWorkerError):
        process.embed(["b"])


def test_one_worker_for_concurrent_requests_and_stale_timer_safe():
    process = worker()
    try:
        process.embed(["init"])
        first_pid, generation = process.pid, process._generation
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda i: process.embed(["x" * i]), range(1, 13)))
        assert results == [[[float(i), 1.0]] for i in range(1, 13)]
        process._expire(generation)
        assert process.pid == first_pid
    finally:
        process.close()


@pytest.mark.parametrize("script", [
    "import time; time.sleep(20)",
    "import sys,time; sys.stdin.readline(); time.sleep(20)",
])
def test_timeout_covers_blocked_write_and_read_and_reaps(script):
    process = worker(script=script, timeout=0.1)
    started = time.monotonic()
    try:
        with pytest.raises(TimeoutError):
            process.request("embed", texts=["中" * 8000] * 8)
        assert time.monotonic() - started < 3
        assert process.pid is None
        # No automatic replay after a partial send or timeout.
        with pytest.raises(EmbeddingWorkerError):
            process.embed(["again"])
        assert process.pid is None
    finally:
        process.close()


@pytest.mark.parametrize("reply", [
    "[]", "{'id': 0, 'ok': True}", "{'id': r['id'], 'ok': False, 'error':'PRIVATE'}",
    "{'id':r['id'],'ok':True,'vectors':[]}",
    "{'id':r['id'],'ok':True,'vectors':[[1]]}",
    "{'id':r['id'],'ok':True,'vectors':[[True,1]]}",
    "{'id':r['id'],'ok':True,'vectors':[[float('nan'),1]]}",
])
def test_protocol_or_vector_failure_is_sanitized_and_reclaims(reply):
    script = (
        "import sys,json\nr=json.loads(sys.stdin.readline())\n"
        f"print(json.dumps({reply}),flush=True)\n"
    )
    process = worker(script=script)
    try:
        with pytest.raises(EmbeddingWorkerError) as error:
            process.embed(["PRIVATE source"])
        assert "PRIVATE" not in str(error.value)
        assert process.pid is None
    finally:
        process.close()


def test_worker_does_not_inherit_keys_proxies_or_tracing(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "PRIVATE key")
    monkeypatch.setenv("HTTPS_PROXY", "http://private-proxy")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "https://private-trace")
    script = """
import json, os, sys
r=json.loads(sys.stdin.readline())
keys = ('DEEPSEEK_API_KEY','HTTPS_PROXY','OTEL_EXPORTER_OTLP_ENDPOINT')
safe = not any(k in os.environ for k in keys)
safe = safe and os.environ['HF_HUB_OFFLINE']=='1' and os.environ['TOKENIZERS_PARALLELISM']=='false'
print(json.dumps({'id':r['id'],'ok':safe,'vectors':[[1,2]],'loaded':True,
                  'revision':{'weights': {'model.onnx':'a'*64},'files':{}}}),flush=True)
"""
    process = worker(script=script)
    try:
        assert process.embed(["local"]) == [[1, 2]]
    finally:
        process.close()


def test_status_read_does_not_block_on_running_inference():
    script = FAKE_WORKER.replace("import json, sys", "import json, sys, time").replace(
        "vectors =", "time.sleep(0.3)\n    vectors ="
    )
    process = worker(script=script)
    try:
        with concurrent.futures.ThreadPoolExecutor() as pool:
            future = pool.submit(process.embed, ["work"])
            wait_until(lambda: process.pid is not None)
            start = time.monotonic()
            assert process.loaded is False
            assert time.monotonic() - start < 0.1
            assert future.result() == [[4.0, 1.0]]
    finally:
        process.close()


class SpyProcess:
    def __init__(self):
        self.batches = []
        self.loaded = True

    def embed(self, texts):
        self.batches.append(texts[:])
        return [[float(len(t))] * EMBEDDING_DIM for t in texts]

    def ensure_revision(self):
        return True

    def close(self):
        self.loaded = False


def test_empty_inputs_and_default_caps_do_not_load_heavy_modules():
    before = set(sys.modules)
    provider = FastembedProvider()
    assert provider.caps().dim == 1024
    assert provider.embed_texts([]) == []
    assert provider.embed_texts([" ", "\n"]) == [[0.0] * 1024] * 2
    assert provider._worker is None
    assert not {m for m in set(sys.modules) - before if m.startswith(("fastembed", "onnxruntime"))}


def test_query_cache_is_bounded_digest_only_and_returns_copies():
    provider = FastembedProvider()
    spy = SpyProcess()
    provider._worker = spy
    first = provider.embed_texts(["  private query  "])
    first[0][0] = -100
    assert provider.embed_texts(["private query"])[0][0] == len("private query")
    assert len(spy.batches) == 1
    # Cached vectors remain available after idle model release.
    spy.loaded = False
    assert provider.embed_texts(["private query"])[0][0] == len("private query")
    assert not provider.model_loaded
    for i in range(140):
        provider.embed_texts([f"bounded {i}"])
    assert len(provider._query_cache) == 128
    assert all(isinstance(k, bytes) and len(k) == 32 for k in provider._query_cache)
    assert hashlib.sha256(b"private query").digest() not in provider._query_cache
    provider.close()
    assert not provider._query_cache and provider._worker is None


def test_batch_padding_bound_preserves_long_text_order_and_empty_positions():
    provider = FastembedProvider()
    spy = SpyProcess()
    provider._worker = spy
    texts = ["a"] * 15 + [" ", "中" * 8000, "b" * 5000, "c" * 3000, "tail"]
    vectors = provider.embed_texts(texts)
    assert [v[0] for v in vectors] == [float(len(t.strip())) for t in texts]
    assert [t for batch in spy.batches for t in batch] == [t for t in texts if t.strip()]
    assert all(len(batch) <= 8 and len(batch) * max(map(len, batch)) <= 8192
               for batch in spy.batches)


def test_native_provider_limits_threads_without_changing_model_or_cleaning(monkeypatch):
    seen = {}

    class Model:
        def __init__(self, **kwargs):
            seen.update(kwargs)

        def embed(self, texts, *, batch_size):
            seen["batch_size"] = batch_size
            return [[1.0] * 1024 for _ in texts]

    module = type(sys)("fastembed")
    module.TextEmbedding = Model
    monkeypatch.setitem(sys.modules, "fastembed", module)
    provider = FastembedProvider(isolated=False)
    assert provider.embed_texts(["local"])[0] == [1.0] * 1024
    assert seen["threads"] == 2
    assert seen["model_name"] == "Qwen/Qwen3-Embedding-0.6B"
    assert seen["extra_session_options"] == {"enable_cpu_mem_arena": False}
    assert seen["batch_size"] == 8


def test_shutdown_cancels_active_and_queued_requests_without_timeout_wait():
    process = worker(script="import sys,time; sys.stdin.readline(); time.sleep(30)", timeout=20)
    provider = FastembedProvider()
    provider._worker = process
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        active = pool.submit(provider.embed_texts, ["active"])
        wait_until(lambda: process.pid is not None)
        child = process._process
        queued = pool.submit(provider.embed_texts, ["queued"])
        started = time.monotonic()
        provider.close()
        assert time.monotonic() - started < 3
        for future in (active, queued):
            with pytest.raises(RuntimeError):
                future.result(timeout=3)
        assert child.poll() is not None
        assert provider._worker is None and not provider._query_cache
        with pytest.raises(RuntimeError, match="closed"):
            provider.embed_texts(["again"])


def test_reload_rejects_different_weights_and_retains_original_fingerprint():
    process = worker(idle_seconds=0.03)
    try:
        assert process.embed(["old"])[0][0] == 3
        old_revision = process.weights_digest()
        wait_until(lambda: process.pid is None)
        process._command = [sys.executable, "-u", "-c", FAKE_WORKER.replace("'a'*64", "'b'*64")]
        with pytest.raises(EmbeddingWorkerError):
            process.embed(["new"])
        assert process.pid is None
        assert process.weights_digest() == old_revision
    finally:
        process.close()


def test_cached_query_rejects_changed_model_file_without_loading_again(tmp_path):
    from siftark.search.embedding_process import file_stamp

    weights = tmp_path / "model.onnx"
    weights.write_bytes(b"original")
    process = worker()
    process.cache_dir = str(tmp_path)
    process._revision = {"weights": {"model.onnx": "a" * 64},
                         "files": {str(weights): file_stamp(str(weights))}}
    provider = FastembedProvider()
    provider._worker = process
    provider._query_cache[hashlib.sha256(b"query").digest()] = (1.0,) * EMBEDDING_DIM
    assert provider.embed_texts(["query"])[0][0] == 1.0
    weights.write_bytes(b"different")
    try:
        with pytest.raises(EmbeddingWorkerError, match="weights_changed"):
            provider.embed_texts(["query"])
        assert process.pid is None
        with pytest.raises(EmbeddingWorkerError, match="weights_changed"):
            provider.weights_digest()
    finally:
        provider.close()


def test_worker_eof_exits_instead_of_leaving_an_orphan():
    process = worker()
    process.embed(["a"])
    child = process._process
    child.stdin.close()
    wait_until(lambda: child.poll() is not None)
    process.close()


def test_weight_revision_covers_native_constructor_and_hash_window(tmp_path, monkeypatch):
    from types import SimpleNamespace

    model_dir = tmp_path / "models--local--test" / "snapshots" / "revision"
    (model_dir / "onnx").mkdir(parents=True)
    weights = model_dir / "onnx" / "model.onnx"
    weights.write_bytes(b"AAAA")

    class Model:
        @staticmethod
        def list_supported_models():
            return [{"model": "Qwen/Qwen3-Embedding-0.6B", "sources": {"hf": "local/test"},
                     "model_file": "onnx/model.onnx"}]

        def __init__(self, **kwargs):
            self.loaded = weights.read_bytes()
            self.model = SimpleNamespace(_model_dir=model_dir)
            weights.write_bytes(b"BBBB")

    module = type(sys)("fastembed")
    module.TextEmbedding = Model
    monkeypatch.setitem(sys.modules, "fastembed", module)
    provider = FastembedProvider(isolated=False, cache_dir=str(tmp_path))
    try:
        with pytest.raises(RuntimeError, match="weights_changed"):
            provider.local_revision()
        assert provider._embedding is None
    finally:
        provider.close()


def test_parent_crash_reaps_worker_while_inference_is_blocked(tmp_path):
    import json
    import os
    import subprocess
    from contextlib import suppress
    from pathlib import Path

    if os.name != "posix":
        pytest.skip("Desktop parent watchdog uses POSIX process reparenting")
    pid_path = tmp_path / "worker.pid"
    child_code = (
        "import os,time\n"
        "from siftark.search.embedding_worker import watch_parent\n"
        "watch_parent(int(__import__('sys').argv[1]))\n"
        f"__import__('pathlib').Path({str(pid_path)!r}).write_text(str(os.getpid()))\n"
        "time.sleep(30)\n"
    )
    launcher = (
        "import os,subprocess,sys,time\n"
        f"subprocess.Popen([sys.executable,'-c',{json.dumps(child_code)},str(os.getpid())])\n"
        "time.sleep(30)\n"
    )
    parent = subprocess.Popen([sys.executable, "-c", launcher])
    child_pid = None
    try:
        wait_until(pid_path.exists)
        child_pid = int(pid_path.read_text())
        parent.kill()
        parent.wait(timeout=3)

        def gone():
            try:
                os.kill(child_pid, 0)
                return False
            except ProcessLookupError:
                return True

        wait_until(gone)
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait(timeout=3)
        if child_pid is not None:
            with suppress(ProcessLookupError):
                os.kill(child_pid, 9)
        assert Path(pid_path).is_file()
