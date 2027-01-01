"""EmbeddingProvider 契约测试（任务卡 P3-3）：Fake 确定性 + 清洗口径 + 离线 caps。

全离线：FakeEmbeddingProvider 纯 hashlib/random；FastembedProvider 只测
caps()（fastembed 模型描述表的纯元数据查询，实测不触网不加载权重）与
未知模型名的如实报错。**embed_texts 的真实模型加载/下载属真实运行**
（~GB 级），离线测试绝不触发（出口门禁另做冒烟）——见模块 docstring
的「真实运行边界」。weights_digest（Phase 3 审查 I-2）用注入
``_embedding`` 存根的方式离线覆盖文件哈希逻辑（不构造真模型）。
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from siftark.search.embeddings import (
    DEFAULT_EMBEDDING_MODEL,
    EMBEDDING_DIM,
    MAX_TEXT_CHARS,
    EmbeddingCaps,
    FakeEmbeddingProvider,
    FastembedProvider,
    clean_text,
)


class TestFakeEmbeddingProvider:
    def test_deterministic_same_text_same_vector(self):
        provider = FakeEmbeddingProvider()
        first = provider.embed_texts(["微信视频号归档"])
        second = provider.embed_texts(["微信视频号归档"])
        assert first == second
        assert provider.embed_texts(["微信视频号归档", "微信视频号归档"])[0] == first[0]

    def test_different_texts_yield_different_vectors(self):
        provider = FakeEmbeddingProvider()
        a, b = provider.embed_texts(["量子计算入门", "红烧肉的做法"])
        assert a != b

    def test_dim_matches_parameter(self):
        for dim in (8, 16, 1024):
            provider = FakeEmbeddingProvider(dim=dim)
            assert provider.caps() == EmbeddingCaps(
                provider_name="fake", model_name="fake-sha256-v1", dim=dim
            )
            assert all(len(v) == dim for v in provider.embed_texts(["任意文本"]))

    def test_empty_text_returns_zero_vector(self):
        provider = FakeEmbeddingProvider(dim=8)
        assert provider.embed_texts(["", "   \n\t"]) == [[0.0] * 8, [0.0] * 8]

    def test_truncation_applies_before_embedding(self):
        provider = FakeEmbeddingProvider(dim=8)
        long_text = "字" * (MAX_TEXT_CHARS + 100)
        truncated = clean_text(long_text)
        assert len(truncated) == MAX_TEXT_CHARS
        # 超长文本与截断后的文本得到同一向量（清洗先于向量化）
        assert provider.embed_texts([long_text])[0] == provider.embed_texts([truncated])[0]

    def test_result_length_and_order_match_input(self):
        provider = FakeEmbeddingProvider(dim=4)
        out = provider.embed_texts(["a", "", "b", "  "])
        assert len(out) == 4
        assert out[1] == out[3] == [0.0] * 4
        assert out[0] != out[2]


class TestCleanText:
    def test_strips_and_returns_empty_for_blank(self):
        assert clean_text("  微信  ") == "微信"
        assert clean_text(" \n\t") == ""

    def test_none_safe(self):
        assert clean_text("") == ""


class TestFastembedProviderOffline:
    """caps() 的离线元数据查询（fastembed 支持清单是包内静态表，无网络无权重）。"""

    def test_default_model_caps_is_1024(self):
        caps = FastembedProvider().caps()
        assert caps == EmbeddingCaps(
            provider_name="fastembed",
            model_name=DEFAULT_EMBEDDING_MODEL,
            dim=EMBEDDING_DIM,
        )

    def test_unsupported_model_name_raises_valueerror(self):
        # 实测证据：任务卡原文模型 BAAI/bge-m3 不在已装 fastembed 0.8.1
        # 支持清单里，构造即 ValueError（选型决策见 embeddings 模块 docstring
        # 与任务报告——本断言把这个实装事实钉进测试，防止凭记忆改回）
        with pytest.raises(ValueError, match="bge-m3"):
            FastembedProvider(model="BAAI/bge-m3").caps()

    def test_cache_dir_stored_without_loading(self):
        provider = FastembedProvider(cache_dir="/tmp/fe")
        assert provider._model_name == DEFAULT_EMBEDDING_MODEL
        assert provider._cache_dir == "/tmp/fe"
        assert provider._embedding is None  # 未加载任何模型（构造轻）

    def test_durable_cache_and_explicit_override(self, monkeypatch):
        from siftark.search.embeddings import USER_EMBEDDING_CACHE_DIR

        monkeypatch.delenv("FASTEMBED_CACHE_PATH", raising=False)
        assert FastembedProvider()._cache_dir == str(USER_EMBEDDING_CACHE_DIR.expanduser())
        monkeypatch.setenv("FASTEMBED_CACHE_PATH", "/tmp/clip-cache-environment")
        assert FastembedProvider()._cache_dir == "/tmp/clip-cache-environment"
        assert FastembedProvider(cache_dir="/tmp/clip-cache-explicit")._cache_dir.endswith(
            "explicit"
        )

    def test_external_onnx_data_stays_identical_when_materialized(self, tmp_path):
        root = tmp_path / "cache"
        snapshot = root / "models--test--embedding/snapshots/rev/onnx"
        snapshot.mkdir(parents=True)
        blob = root / "models--test--embedding/blobs/weight"
        blob.parent.mkdir()
        blob.write_bytes(b"unchanged local model weights")
        path = snapshot / "model.onnx_data"
        path.symlink_to(blob)
        models = [
            {
                "model": DEFAULT_EMBEDDING_MODEL,
                "sources": {"hf": "test/embedding"},
                "model_file": "onnx/model.onnx",
            }
        ]
        (snapshot / "model.onnx").write_bytes(b"model graph")
        provider = FastembedProvider(cache_dir=str(root))
        assert provider._materialize_onnx_links(models) == 1
        assert not path.is_symlink() and path.read_bytes() == blob.read_bytes()
        assert provider._materialize_onnx_links(models) == 0

    def test_onnx_link_cannot_escape_cache(self, tmp_path):
        root = tmp_path / "cache"
        snapshot = root / "models--test--embedding/snapshots/rev/onnx"
        snapshot.mkdir(parents=True)
        outside = tmp_path / "private-file"
        outside.write_bytes(b"never touch this")
        (snapshot / "model.onnx").symlink_to(outside)
        provider = FastembedProvider(cache_dir=str(root))
        models = [
            {
                "model": DEFAULT_EMBEDDING_MODEL,
                "sources": {"hf": "test/embedding"},
                "model_file": "onnx/model.onnx",
            }
        ]
        with pytest.raises(ValueError, match="escapes cache root"):
            provider._materialize_onnx_links(models)
        assert (
            snapshot / "model.onnx"
        ).is_symlink() and outside.read_bytes() == b"never touch this"


class _StubTextEmbedding:
    """TextEmbedding 离线存根：只提供 weights_digest 解析所需的 model._model_dir。

    ``model_dir=None`` → model 上没有 _model_dir 属性（模拟 fastembed 未来
    版本挪走该内部属性 → 如实 unpinned，不炸）。
    """

    def __init__(self, model_dir: Path | None) -> None:
        self.model = SimpleNamespace()
        if model_dir is not None:
            self.model._model_dir = model_dir


class TestWeightsDigest:
    """weights_digest 契约（Phase 3 审查 I-2）：None/字典两态，离线，幂等。"""

    def test_fake_none_before_embed_dict_after(self):
        provider = FakeEmbeddingProvider(dim=8)
        assert provider.weights_digest() is None  # 构造后未 embed → None
        provider.embed_texts(["任意文本"])
        digest = provider.weights_digest()
        assert digest == {"fake-sha256-v1": hashlib.sha256(b"fake-sha256-v1").hexdigest()}
        assert provider.weights_digest() == digest  # 幂等（同实例重复调用）

    def test_fake_empty_texts_still_count_as_embedded(self):
        # embed_texts 调用即置位（空文本走零向量路径也算 provider 已工作）
        provider = FakeEmbeddingProvider(dim=8)
        provider.embed_texts(["", "   "])
        assert provider.weights_digest() is not None

    def test_fastembed_none_before_embed(self):
        assert FastembedProvider().weights_digest() is None

    def test_fastembed_early_none_query_does_not_latch(self, tmp_path: Path):
        """先问过 None（未 embed）→ 之后加载模型再问，仍能给出指纹
        （None 不缓存，缓存只在成功计算后生效）。"""
        model_dir = tmp_path / "snap"
        (model_dir / "onnx").mkdir(parents=True)
        (model_dir / "onnx" / "model.onnx").write_bytes(b"late-weights")
        provider = FastembedProvider()
        assert provider.weights_digest() is None  # 未 embed 时先问过
        provider._embedding = _StubTextEmbedding(model_dir)  # 「后来加载」
        assert provider.weights_digest() == {
            "onnx/model.onnx": hashlib.sha256(b"late-weights").hexdigest()
        }

    def test_fastembed_hashes_key_files_in_model_dir(self, tmp_path: Path):
        model_dir = tmp_path / "models--x--y" / "snapshots" / "abc"
        (model_dir / "onnx").mkdir(parents=True)
        (model_dir / "onnx" / "model.onnx").write_bytes(b"onnx-weights")
        (model_dir / "onnx" / "model.onnx_data").write_bytes(b"external-weights")
        (model_dir / "tokenizer.json").write_bytes(b"tokenizer-blob")
        (model_dir / "config.json").write_bytes(b"not-a-key-file")  # 存在也不进指纹

        provider = FastembedProvider()
        provider._embedding = _StubTextEmbedding(model_dir)
        digest = provider.weights_digest()
        assert digest == {
            "onnx/model.onnx": hashlib.sha256(b"onnx-weights").hexdigest(),
            "onnx/model.onnx_data": hashlib.sha256(b"external-weights").hexdigest(),
            "tokenizer.json": hashlib.sha256(b"tokenizer-blob").hexdigest(),
        }
        assert provider.weights_digest() == digest  # 单实例只哈希一次

    def test_fastembed_missing_key_files_excluded(self, tmp_path: Path):
        # 「存在才算」：只有 model.onnx，无 onnx_data/tokenizer.json
        model_dir = tmp_path / "snap"
        (model_dir / "onnx").mkdir(parents=True)
        (model_dir / "onnx" / "model.onnx").write_bytes(b"only-onnx")
        provider = FastembedProvider()
        provider._embedding = _StubTextEmbedding(model_dir)
        assert provider.weights_digest() == {
            "onnx/model.onnx": hashlib.sha256(b"only-onnx").hexdigest()
        }

    def test_fastembed_unresolvable_model_dir_is_none(self):
        provider = FastembedProvider()
        provider._embedding = _StubTextEmbedding(None)  # model 无 _model_dir
        assert provider.weights_digest() is None

    def test_fastembed_no_key_files_at_all_is_none(self, tmp_path: Path):
        # 目录存在但关键文件全缺 → 指纹无从谈起 → None（调用方记 unpinned）
        model_dir = tmp_path / "snap"
        model_dir.mkdir()
        provider = FastembedProvider()
        provider._embedding = _StubTextEmbedding(model_dir)
        assert provider.weights_digest() is None

    def test_revision_cache_reuses_sha256_and_uses_0600_mode(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        import json
        import stat

        from siftark.search import embeddings

        cache_dir = tmp_path / "cache"
        model_dir = cache_dir / "models--x--y" / "snapshots" / "abc"
        (model_dir / "onnx").mkdir(parents=True)
        (model_dir / "onnx" / "model.onnx").write_bytes(b"onnx-weights")
        (model_dir / "onnx" / "model.onnx_data").write_bytes(b"external-weights")
        (model_dir / "tokenizer.json").write_bytes(b'{"tok":1}')

        calls: list[Path] = []
        orig_sha256 = embeddings.sha256_file

        def counting_sha256(path: Path) -> str:
            calls.append(Path(path))
            return orig_sha256(path)

        monkeypatch.setattr(embeddings, "sha256_file", counting_sha256)

        first = FastembedProvider(cache_dir=str(cache_dir), isolated=False)
        first._embedding = _StubTextEmbedding(model_dir)
        rev1 = first.local_revision()
        assert len(calls) == 3

        sidecar = cache_dir / embeddings.REVISION_CACHE_FILENAME
        assert sidecar.is_file()
        assert stat.S_IMODE(sidecar.stat().st_mode) == 0o600
        raw_cache = json.loads(sidecar.read_text(encoding="utf-8"))
        assert set(raw_cache["files"]) == {
            "onnx/model.onnx",
            "onnx/model.onnx_data",
            "tokenizer.json",
        }
        assert all(
            isinstance(v, list) and len(v) == 2 and len(v[0]) == 5 and len(v[1]) == 64
            for v in raw_cache["files"].values()
        )

        # Fresh provider instance reuses cached SHA-256 with zero re-hashing.
        calls.clear()
        second = FastembedProvider(cache_dir=str(cache_dir), isolated=False)
        second._embedding = _StubTextEmbedding(model_dir)
        rev2 = second.local_revision()
        assert rev2 == rev1
        assert calls == []

    def test_revision_cache_invalidates_on_change_extra_missing_corrupt_and_symlink(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        from siftark.search import embeddings

        cache_dir = tmp_path / "cache"
        model_dir = cache_dir / "models--x--y" / "snapshots" / "abc"
        (model_dir / "onnx").mkdir(parents=True)
        onnx_file = model_dir / "onnx" / "model.onnx"
        tok_file = model_dir / "tokenizer.json"
        onnx_file.write_bytes(b"v1-onnx")
        tok_file.write_bytes(b'{"v":1}')

        calls: list[Path] = []
        orig_sha256 = embeddings.sha256_file

        def counting_sha256(path: Path) -> str:
            calls.append(Path(path))
            return orig_sha256(path)

        monkeypatch.setattr(embeddings, "sha256_file", counting_sha256)

        def run_rev() -> dict:
            p = FastembedProvider(cache_dir=str(cache_dir), isolated=False)
            p._embedding = _StubTextEmbedding(model_dir)
            return p.local_revision()

        run_rev()
        assert len(calls) == 2

        # Content/stamp mismatch recomputes and refreshes cache.
        calls.clear()
        onnx_file.write_bytes(b"v2-onnx-different")
        rev_v2 = run_rev()
        assert len(calls) == 2
        assert rev_v2["weights"]["onnx/model.onnx"] == hashlib.sha256(
            b"v2-onnx-different"
        ).hexdigest()

        # Extra file forces recompute.
        calls.clear()
        extra = model_dir / "onnx" / "model.onnx_extra"
        extra.write_bytes(b"extra-data")
        rev_extra = run_rev()
        assert len(calls) == 3
        assert "onnx/model.onnx_extra" in rev_extra["weights"]

        # Missing file forces recompute.
        calls.clear()
        extra.unlink()
        rev_missing = run_rev()
        assert len(calls) == 2
        assert "onnx/model.onnx_extra" not in rev_missing["weights"]

        # Corrupt cache forces recompute and refreshes cache to valid JSON.
        calls.clear()
        sidecar = cache_dir / embeddings.REVISION_CACHE_FILENAME
        sidecar.write_text("{corrupt", encoding="utf-8")
        run_rev()
        assert len(calls) == 2
        calls.clear()
        run_rev()
        assert calls == []

        # Symlink weight file never hits cache and recomputes SHA-256 every time.
        blob = cache_dir / "blob-target"
        blob.write_bytes(b"symlinked-weights")
        onnx_file.unlink()
        onnx_file.symlink_to(blob)
        calls.clear()
        rev_sym1 = run_rev()
        assert len(calls) == 2
        assert rev_sym1["weights"]["onnx/model.onnx"] == hashlib.sha256(
            b"symlinked-weights"
        ).hexdigest()
        calls.clear()
        run_rev()
        assert len(calls) == 2

    def test_revision_cache_ignores_readonly_write_errors(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        from siftark.search import embeddings

        cache_dir = tmp_path / "readonly-cache"
        model_dir = cache_dir / "models--x--y" / "snapshots" / "abc"
        (model_dir / "onnx").mkdir(parents=True)
        (model_dir / "onnx" / "model.onnx").write_bytes(b"ro-weights")

        def deny_mkstemp(**_kwargs):
            raise PermissionError("read-only filesystem")

        monkeypatch.setattr(embeddings.tempfile, "mkstemp", deny_mkstemp)
        provider = FastembedProvider(cache_dir=str(cache_dir), isolated=False)
        provider._embedding = _StubTextEmbedding(model_dir)
        rev = provider.local_revision()
        assert rev["weights"] == {
            "onnx/model.onnx": hashlib.sha256(b"ro-weights").hexdigest()
        }
        assert not (cache_dir / embeddings.REVISION_CACHE_FILENAME).exists()

    def test_revision_cache_never_writes_inside_app_bundle(self, tmp_path: Path):
        from siftark.search import embeddings

        bundle_emb = tmp_path / "Test.app" / "Contents" / "Resources" / "embeddings"
        model_dir = bundle_emb / "models--x--y" / "snapshots" / "abc"
        (model_dir / "onnx").mkdir(parents=True)
        (model_dir / "onnx" / "model.onnx").write_bytes(b"bundle-weights")
        (model_dir / "tokenizer.json").write_bytes(b'{"tok":1}')
        before_entries = sorted(p.relative_to(bundle_emb).as_posix() for p in bundle_emb.rglob("*"))

        provider = FastembedProvider(cache_dir=str(bundle_emb), isolated=False)
        provider._embedding = _StubTextEmbedding(model_dir)
        rev = provider.local_revision()
        assert rev["weights"] == {
            "onnx/model.onnx": hashlib.sha256(b"bundle-weights").hexdigest(),
            "tokenizer.json": hashlib.sha256(b'{"tok":1}').hexdigest(),
        }
        after_entries = sorted(p.relative_to(bundle_emb).as_posix() for p in bundle_emb.rglob("*"))
        assert after_entries == before_entries
        assert not (bundle_emb / embeddings.REVISION_CACHE_FILENAME).exists()
