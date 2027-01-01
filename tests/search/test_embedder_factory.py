"""R02-T07：惰性嵌入工厂与向量增量任务执行入口测试（契约 §2.8）。

全部离线：tmp_path 临时库、fake embedder（ScriptedProvider 模式，同
tests/search / tests/service 既有形态）、零网络、零真实库根、零凭证；
不触发真实模型加载（2.4GB 下载属真实运行，本文件绝不触碰）。

验收口径（任务卡 + r01-acceptance-map R01-6）：

- 工厂惰性：App 启动/服务构造零模型加载（不 import fastembed、权重
  不动）；三入口共用同一单例；构造失败返回 None + 原因可查且进程内
  不重试；
- 向量增量：新正文 → FTS 即时（触发器）+ index job 排队 →
  ``run_due_index_jobs`` 执行后向量通道生效；同义表达能找回目标，
  型号/数字/短词精确查询不退化（hybrid 现有行为回归）；降级
  keyword_only(<原因>) 不冒充语义成功；
- 入口一致性：同一 fixture 上经 ClipService（三入口的共同业务层，
  注入同一 embedder）与直接调引擎的检索模式与主要命中一致。
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import textwrap
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest

from siftark.catalog import connect as catalog_connect
from siftark.catalog import init_db
from siftark.jobs import new_ulid
from siftark.search.embedder_factory import (
    embedder_status,
    lazy_embedder,
    pending_index_jobs,
    reset_embedder,
    run_due_index_jobs,
    vector_search_status,
)
from siftark.search.embeddings import EMBEDDING_DIM, EmbeddingCaps, FakeEmbeddingProvider
from siftark.search.hybrid import search_hybrid
from siftark.search.keyword import search_keyword
from siftark.search.vecindex import index_all, open_vec
from siftark.service import ClipService, LibraryConfig
from siftark.service.indexing import index_capture_vector, write_document_spans

DIM = EMBEDDING_DIM

#: t07 工作树的 src 根（子进程冷启动检查用；确保 import 指向本工作树）
SRC_ROOT = Path(__file__).resolve().parents[2] / "src"


def _vec(*coords: float) -> list[float]:
    """稀疏坐标 → DIM 维稠密向量（未给分量为 0）。"""
    out = [0.0] * DIM
    for i, x in enumerate(coords):
        out[i] = x
    return out


_U = _vec(1.0)


class ScriptedProvider:
    """手工向量表 provider（未登记文本回退 sha256 确定向量，防 KeyError）。"""

    def __init__(self, mapping: dict[str, list[float]] | None = None) -> None:
        self._mapping = mapping or {}
        self._fallback = FakeEmbeddingProvider(dim=DIM)

    def caps(self) -> EmbeddingCaps:
        return EmbeddingCaps(provider_name="scripted-test", model_name="hand-made", dim=DIM)

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        return [self._mapping.get(text) or self._fallback.embed_texts([text])[0] for text in texts]


class FlakyCountingProvider:
    """第 N 次 embed_texts 调用起炸（模拟批中途失败：半批向量已写入）。"""

    def __init__(self, fail_on_call: int = 2) -> None:
        self._fail_on = fail_on_call
        self.calls = 0

    def caps(self) -> EmbeddingCaps:
        return EmbeddingCaps(provider_name="flaky", model_name="flaky-model", dim=DIM)

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        self.calls += 1
        if self.calls >= self._fail_on:
            msg = "simulated mid-batch failure"
            raise RuntimeError(msg)
        return [_U for _ in texts]


@dataclass
class Seeded:
    """一次 build_library 的返回（cfg + conn + 造出的资源/capture/doc）。"""

    cfg: LibraryConfig
    conn: sqlite3.Connection
    capture_id: str
    doc_ids: list[str]


def _seed_capture(
    conn: sqlite3.Connection,
    resource_id: str,
    capture_id: str,
    *,
    platform: str = "web",
    content_type: str = "article",
    title: str | None = None,
    paragraphs: Sequence[str] = (),
) -> list[str]:
    """造资源 + capture + documents（title 非空时 ord=0 标题行，同既有口径）。"""
    conn.execute("BEGIN")
    conn.execute(
        "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type, title)"
        " VALUES (?, ?, ?, NULL, ?, ?)",
        (resource_id, platform, f"{platform}://{resource_id}", content_type, title),
    )
    conn.execute(
        "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at,"
        " access_state, coverage_mode, dir)"
        " VALUES (?, ?, ?, '2026-10-06T00:00:00Z', 'public', 'full_text', 'articles/x')",
        (capture_id, resource_id, f"https://example.com/{resource_id}"),
    )
    texts = ([title] if title else []) + list(paragraphs)
    doc_ids: list[str] = []
    for order, text in enumerate(texts):
        doc_id = new_ulid()
        conn.execute(
            "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text)"
            " VALUES (?, ?, ?, NULL, NULL, ?)",
            (doc_id, capture_id, order, text),
        )
        doc_ids.append(doc_id)
    conn.commit()
    return doc_ids


def build_library(tmp_path: Path, paragraphs: Sequence[str], *, title: str | None = None) -> Seeded:
    """tmp 库 + 单资源单 capture + 指定正文段（FTS 触发器随 init_db 就位）。"""
    cfg = LibraryConfig(library_root=tmp_path / "libroot")
    cfg.library_root.mkdir(parents=True, exist_ok=True)
    conn = init_db(cfg.catalog_path)
    doc_ids = _seed_capture(
        conn, "resT070000001", "capT0700000001", title=title, paragraphs=paragraphs
    )
    return Seeded(cfg, conn, "capT0700000001", doc_ids)


def ensure_e2e_capture(conn: sqlite3.Connection) -> str:
    """端到端用 fixture：补资源 + capture 行（write_document_spans 的 FK 前置）。"""
    capture_id = "capT07E2E0001"
    conn.execute(
        "INSERT INTO resources (resource_id, platform, native_id, part_id,"
        " content_type, title) VALUES ('resT07E2E0001', 'web',"
        " 'web://resT07E2E0001', NULL, 'article', '知识库搭建研究')"
    )
    conn.execute(
        "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at,"
        " access_state, coverage_mode, dir)"
        " VALUES (?, 'resT07E2E0001', 'https://example.com/t07',"
        " '2026-10-06T00:00:00Z', 'public', 'full_text', 'articles/x')",
        (capture_id,),
    )
    conn.commit()
    return capture_id


@pytest.fixture(autouse=True)
def _reset_factory():
    """工厂是进程级单例：每测试前后清零，互不泄漏。"""
    reset_embedder()
    yield
    reset_embedder()


@pytest.fixture(autouse=True)
def _hf_env(monkeypatch):
    """隔离 HF_HUB_OFFLINE 环境变量（工厂 setdefault 语义不被测试间污染）。"""
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    yield


# ---------------------------------------------------------------------------
# 工厂：惰性 / 单例 / 失败缓存 / 状态
# ---------------------------------------------------------------------------


def test_lazy_singleton_zero_fastembed_import() -> None:
    """单例复用 + 构造零 fastembed import + 构造是廉价操作（启动零模型加载）。"""
    loaded_before = {name for name in sys.modules if "fastembed" in name}
    start = time.perf_counter()
    first = lazy_embedder()
    elapsed = time.perf_counter() - start
    assert first is not None
    assert lazy_embedder() is first  # 进程级单例
    loaded_after = {name for name in sys.modules if "fastembed" in name}
    assert loaded_after == loaded_before  # 不新增 fastembed 模块（零模型路径）
    assert elapsed < 0.5  # 廉价守卫：真实构造是微秒级对象创建
    status = embedder_status()
    assert status.state == "ready"
    assert status.model_name == "Qwen/Qwen3-Embedding-0.6B"
    assert status.model_loaded is False  # 权重未加载（首查才加载）


def test_lazy_embedder_pins_hf_hub_offline(monkeypatch) -> None:
    """未设置时 setdefault 为 1（查询期懒加载永不联网下载）；用户显式值不覆盖。"""
    lazy_embedder()
    assert os.environ["HF_HUB_OFFLINE"] == "1"
    reset_embedder()
    monkeypatch.setenv("HF_HUB_OFFLINE", "0")
    lazy_embedder()
    assert os.environ["HF_HUB_OFFLINE"] == "0"


def test_construction_failure_cached_with_reason(monkeypatch) -> None:
    """构造失败 → None + 脱敏原因可查，进程内不重试；reset 后可重来。"""

    class BrokenProvider:
        def __init__(self) -> None:
            msg = "simulated broken install"
            raise ImportError(msg)

    monkeypatch.setattr("siftark.search.embeddings.FastembedProvider", BrokenProvider)
    assert lazy_embedder() is None
    status = embedder_status()
    assert status.state == "failed"
    assert status.reason == "construction_failed(ImportError)"
    assert status.model_loaded is False
    assert lazy_embedder() is None  # 失败缓存：进程内不重试
    assert embedder_status().reason == "construction_failed(ImportError)"

    reset_embedder()
    assert embedder_status().state == "not_constructed"
    monkeypatch.setattr("siftark.search.embeddings.FastembedProvider", FakeEmbeddingProvider)
    assert lazy_embedder() is not None  # reset 后恢复正常路径


def test_embedder_status_model_loaded_flip(monkeypatch) -> None:
    """model_loaded：构造后 False，首次 embed 后 True（防御 getattr，非
    FastembedProvider 形态一律 False 不虚构）。"""

    class WarmableProvider(FakeEmbeddingProvider):
        def __init__(self) -> None:
            super().__init__(dim=8)
            self._embedding = None  # 模拟 FastembedProvider 的权重槽位

        def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
            result = super().embed_texts(texts)
            self._embedding = object()  # 首次 embed 后非 None（权重已载入）
            return result

    monkeypatch.setattr("siftark.search.embeddings.FastembedProvider", WarmableProvider)
    provider = lazy_embedder()
    assert provider is not None
    assert embedder_status().model_loaded is False
    provider.embed_texts(["warm"])
    assert embedder_status().model_loaded is True


def test_cold_process_factory_imports_no_fastembed() -> None:
    """子进程冷启动：lazy_embedder() 全程零 fastembed import（严格口径）。"""
    code = textwrap.dedent(
        """
        import sys
        from siftark.search.embedder_factory import lazy_embedder
        provider = lazy_embedder()
        ok = provider is not None and not any("fastembed" in m for m in sys.modules)
        print("COLD_OK" if ok else "COLD_BAD")
        """
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(SRC_ROOT)
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        cwd=SRC_ROOT,
        timeout=60,
        check=False,
    )
    assert "COLD_OK" in result.stdout, f"stderr={result.stderr}"
    assert "COLD_BAD" not in result.stdout


def test_service_construction_zero_model_load(tmp_path: Path) -> None:
    """三入口共同构造路径（ClipService + 工厂单例）：零模型加载、共享单例。

    R01-6 反向锚点：Desktop/UI 不再构造无 embedder 的服务（mode=fts）——
    接线后同一构造式在 CLI/UI/桌面三处注入工厂单例。
    """
    cfg = LibraryConfig(library_root=tmp_path / "libroot")
    service_a = ClipService(cfg, embedder=lazy_embedder())
    service_b = ClipService(cfg, embedder=lazy_embedder())
    assert service_a.embedder is service_b.embedder  # 三入口共用同一实例
    assert getattr(service_a.embedder, "_embedding", None) is None  # 权重未加载


# ---------------------------------------------------------------------------
# run_due_index_jobs：queued index job 执行入口
# ---------------------------------------------------------------------------


def test_run_due_executes_queued_jobs(tmp_path: Path) -> None:
    """queued job 执行 → completed + 向量行落库 + pending 清零；再跑幂等空。"""
    seeded = build_library(tmp_path, ["量子蜗牛的饲养心得第一段", "量子蜗牛的饲养心得第二段"])
    conn, cfg = seeded.conn, seeded.cfg
    assert index_capture_vector(conn, seeded.capture_id).registered is True
    assert pending_index_jobs(cfg) == 1

    provider = ScriptedProvider({"量子蜗牛": _U})
    result = run_due_index_jobs(cfg, provider)
    assert result.provider_missing is False
    assert [outcome.state for outcome in result.executed] == ["completed"]
    assert result.executed[0].indexed == 2
    assert result.failed == () and result.skipped == ()
    assert pending_index_jobs(cfg) == 0
    rows = conn.execute("SELECT COUNT(*) AS n FROM vec_docs").fetchone()["n"]
    assert rows == 2
    job = conn.execute("SELECT state, last_error FROM jobs WHERE kind = 'index'").fetchone()
    assert job["state"] == "completed"
    assert job["last_error"] is None

    again = run_due_index_jobs(cfg, provider)
    assert again.executed == () and again.failed == () and again.skipped == ()
    assert conn.execute("SELECT COUNT(*) AS n FROM vec_docs").fetchone()["n"] == 2


def test_run_due_provider_none_is_honest_noop(tmp_path: Path) -> None:
    """provider=None：jobs 原样 queued（不冒充执行），provider_missing 标记。"""
    seeded = build_library(tmp_path, ["正文一段"])
    conn, cfg = seeded.conn, seeded.cfg
    index_capture_vector(conn, seeded.capture_id)
    result = run_due_index_jobs(cfg, None)
    assert result.provider_missing is True
    assert result.executed == () and result.failed == ()
    state = conn.execute("SELECT state FROM jobs WHERE kind = 'index'").fetchone()["state"]
    assert state == "queued"
    assert pending_index_jobs(cfg) == 1


def test_run_due_catalog_missing_empty(tmp_path: Path) -> None:
    """catalog 不存在 → 空结果（查询/执行入口零副作用，不建库）。"""
    cfg = LibraryConfig(library_root=tmp_path / "nowhere")
    assert pending_index_jobs(cfg) == 0
    result = run_due_index_jobs(cfg, ScriptedProvider())
    assert result.executed == () and result.failed == () and result.skipped == ()
    assert result.provider_missing is False
    assert not cfg.catalog_path.exists()  # 零副作用


def test_run_due_failure_isolated(tmp_path: Path) -> None:
    """单条失败不牵连其余：失败 job 落 retryable_failure（internal_error、
    attempts+1），其 capture 向量零残留；其余 job 正常完成。"""
    cfg = LibraryConfig(library_root=tmp_path / "libroot")
    cfg.library_root.mkdir(parents=True, exist_ok=True)
    conn = init_db(cfg.catalog_path)
    doc_ids_a = _seed_capture(conn, "resA000000001", "capA0000000001", paragraphs=["会炸的段落"])
    doc_ids_b = _seed_capture(conn, "resB000000001", "capB0000000001", paragraphs=["正常段落乙"])
    index_capture_vector(conn, "capA0000000001")
    index_capture_vector(conn, "capB0000000001")

    class SelectiveBoom(ScriptedProvider):
        def embed_texts(self, texts: list[str]) -> list[list[float]]:
            if any("会炸" in t for t in texts):
                msg = "simulated per-capture failure"
                raise RuntimeError(msg)
            return super().embed_texts(texts)

    result = run_due_index_jobs(cfg, SelectiveBoom())
    assert len(result.failed) == 1 and len(result.executed) == 1
    failure = result.failed[0]
    assert failure.capture_id == "capA0000000001"
    assert failure.state == "retryable_failure"
    assert failure.error_category == "internal_error"
    row = conn.execute(
        "SELECT state, last_error, attempts FROM jobs WHERE capture_id = 'capA0000000001'"
    ).fetchone()
    assert row["state"] == "retryable_failure"
    assert row["last_error"] == "internal_error"
    assert row["attempts"] == 1
    left = conn.execute(
        "SELECT COUNT(*) AS n FROM vec_docs WHERE doc_id = ?", (doc_ids_a[0],)
    ).fetchone()["n"]
    assert left == 0  # 失败 capture 零向量残留
    ok = conn.execute(
        "SELECT COUNT(*) AS n FROM vec_docs WHERE doc_id = ?", (doc_ids_b[0],)
    ).fetchone()["n"]
    assert ok == 1  # 其余 job 照常
    assert pending_index_jobs(cfg) == 0


def test_run_due_midbatch_failure_zero_residue(tmp_path: Path) -> None:
    """批中途失败：半批向量写入回滚零残留，失败转移可靠落库（不被连带回滚）。"""
    paragraphs = [f"第 {i} 段：知识库整理的长文正文" for i in range(1, 66)]  # 65 段 → ≥2 批
    seeded = build_library(tmp_path, paragraphs)
    conn, cfg = seeded.conn, seeded.cfg
    index_capture_vector(conn, seeded.capture_id)

    provider = FlakyCountingProvider(fail_on_call=2)  # 第 1 批成功，第 2 批炸
    result = run_due_index_jobs(cfg, provider)
    assert provider.calls == 2
    assert len(result.failed) == 1
    assert result.failed[0].state == "retryable_failure"
    assert result.failed[0].error_category == "internal_error"
    # 半批向量全部回滚；失败转移已提交（连接重读断言，排除未提交残留）
    fresh = catalog_connect(cfg.catalog_path)
    try:
        open_vec(fresh)  # vec0 虚表查询需在连接上挂扩展（谁用谁挂）
        n = fresh.execute("SELECT COUNT(*) AS n FROM vec_docs").fetchone()["n"]
        assert n == 0
        row = fresh.execute("SELECT state, last_error FROM jobs WHERE kind = 'index'").fetchone()
        assert row["state"] == "retryable_failure"
        assert row["last_error"] == "internal_error"
    finally:
        fresh.close()


def test_run_due_stale_empty_capture_cancelled(tmp_path: Path) -> None:
    """登记后正文被重写为空：queued job 转 cancelled（skipped），不冒充完成。"""
    seeded = build_library(tmp_path, ["原始正文"])
    conn, cfg = seeded.conn, seeded.cfg
    index_capture_vector(conn, seeded.capture_id)
    stats = write_document_spans(conn, seeded.capture_id, [])  # 重写为空序列
    assert stats.spans == 0

    result = run_due_index_jobs(cfg, ScriptedProvider())
    assert result.executed == () and result.failed == ()
    assert len(result.skipped) == 1
    assert result.skipped[0].reason == "no_documents"
    assert result.skipped[0].state == "cancelled"
    assert pending_index_jobs(cfg) == 0


def test_run_due_limit(tmp_path: Path) -> None:
    """limit 截断每次处理的条数（runner 礼貌上限）。"""
    cfg = LibraryConfig(library_root=tmp_path / "libroot")
    cfg.library_root.mkdir(parents=True, exist_ok=True)
    conn = init_db(cfg.catalog_path)
    for i in range(3):
        _seed_capture(conn, f"resL{i}00000001", f"capL{i}000000001", paragraphs=[f"限量段落 {i}"])
        index_capture_vector(conn, f"capL{i}000000001")
    assert pending_index_jobs(cfg) == 3
    result = run_due_index_jobs(cfg, ScriptedProvider(), limit=2)
    assert len(result.executed) == 2
    assert pending_index_jobs(cfg) == 1


# ---------------------------------------------------------------------------
# 端到端：FTS 即时 + 向量增量 + 降级透明 + 入口一致性（R01-6 / R01-2 口径）
# ---------------------------------------------------------------------------

PARAGRAPHS = [
    "本文介绍个人知识库的搭建路径与工具取舍。",
    "反向代理采用 Caddy v2.11.3，启用 trigram 索引。",
    "设备侧使用 X-100 型号探测器，编号 8848。",
    "今天天气不错，适合喝咖啡。",
]


def _e2e_provider() -> ScriptedProvider:
    """端到端向量表：同义表达查询只与目标段相近（无关键词重叠，纯向量召回）。"""
    return ScriptedProvider(
        {
            "怎么搭一个自己的笔记系统": _U,
            "本文介绍个人知识库的搭建路径与工具取舍。": _U,
        }
    )


def test_new_body_searchable_then_vector_incremental(tmp_path: Path) -> None:
    """R01-2/T07 核心链：新正文 FTS 即时可查（无需 reindex）→ 排队向量增量
    → run_due 执行后语义召回生效；型号/数字精确查询不退化。"""
    cfg = LibraryConfig(library_root=tmp_path / "libroot")
    provider = _e2e_provider()
    service = ClipService(cfg, embedder=provider)
    conn = catalog_connect(cfg.catalog_path)
    capture_id = ensure_e2e_capture(conn)
    try:
        write_document_spans(conn, capture_id, PARAGRAPHS)
        doc_ids = [
            row["doc_id"]
            for row in conn.execute(
                "SELECT doc_id FROM documents WHERE capture_id = ? ORDER BY ord",
                (capture_id,),
            )
        ]

        # ① FTS 即时：独有词立刻命中（mode 已 hybrid——向量通道参与但
        # vec_docs 为空 → 仅关键词命中，不冒充语义召回）
        outcome = service.search("trigram")
        assert outcome.hits, "新正文应立即可关键词检索"
        assert outcome.mode.startswith("hybrid_")

        # ② 登记增量 job（T03 形态）→ 执行
        assert index_capture_vector(conn, capture_id).registered is True
        status = vector_search_status(cfg)
        assert status.pending_index_jobs == 1
        result = run_due_index_jobs(cfg, provider)
        assert [o.state for o in result.executed] == ["completed"]
        assert vector_search_status(cfg).pending_index_jobs == 0

        # ③ 语义召回：同义表达（无关键词重叠）经向量通道找回目标段
        recalled = service.search("怎么搭一个自己的笔记系统")
        target = doc_ids[0]
        assert any(hit.doc_id == target for hit in recalled.hits)
        assert recalled.mode.startswith("hybrid_semantic")
        engine_hit = search_hybrid(conn, "怎么搭一个自己的笔记系统", embedder=provider)
        target_hit = next(h for h in engine_hit.hits if h.doc_id == target)
        assert "vector" in target_hit.channels  # 确经向量通道召回

        # ④ 精确查询不退化：型号/版本号/数字关键词命中第一（precise 档）
        assert service.search("X-100").hits[0].doc_id == doc_ids[2]
        assert service.search("v2.11.3").hits[0].doc_id == doc_ids[1]
        assert service.search("8848").hits[0].doc_id == doc_ids[2]
        assert service.search("X-100").mode.startswith("hybrid_precise")
    finally:
        conn.close()


def test_entry_consistency_service_matches_engine(tmp_path: Path) -> None:
    """同一 fixture 上经 ClipService（三入口共同业务层）与直调引擎：
    模式与主要命中一致（R01-6「三入口检索模式一致」的引擎侧保证）。"""
    cfg = LibraryConfig(library_root=tmp_path / "libroot")
    provider = _e2e_provider()
    service = ClipService(cfg, embedder=provider)
    conn = catalog_connect(cfg.catalog_path)
    capture_id = ensure_e2e_capture(conn)
    try:
        write_document_spans(conn, capture_id, PARAGRAPHS)
        run_due_index_jobs(cfg, provider)
        for query in ("知识库", "怎么搭一个自己的笔记系统", "X-100", "v2.11.3"):
            via_service = service.search(query)
            via_engine = search_hybrid(conn, query, embedder=provider)
            assert via_service.mode == via_engine.mode
            assert [h.doc_id for h in via_service.hits] == [h.doc_id for h in via_engine.hits]
            assert via_service.total == via_engine.total
    finally:
        conn.close()


def test_keyword_only_degrade_transparent(tmp_path: Path) -> None:
    """工厂不可用（embedder=None）→ keyword_only(no_embedder) 如实注记；
    ClipService 无 embedder 时保持 P3-2 纯关键词行为（契约 §3 签名不变）。"""
    seeded = build_library(tmp_path, PARAGRAPHS)
    conn = seeded.conn
    outcome = search_hybrid(conn, "知识库", embedder=None)
    assert outcome.mode == "keyword_only(no_embedder)"
    assert outcome.note and "no_embedder" in outcome.note
    plain = search_keyword(conn, "知识库")
    assert [h.doc_id for h in outcome.hits] == [h.doc_id for h in plain.hits]
    conn.close()

    service = ClipService(seeded.cfg)  # 无 embedder（工厂失败时的三入口形态）
    via_service = service.search("知识库")
    assert via_service.mode == plain.mode  # P3-2 逐字不变，不冒充语义


def test_budget_batching_untouched(tmp_path: Path) -> None:
    """三预算切批回归锚点：65 段长文经工厂执行入口走 vecindex 既有切批
    （预算常量未被本卡改动——行为级回归：分段成功入库且行数与全量一致）。"""
    paragraphs = [f"第 {i} 段：预算回归的长文正文内容" for i in range(1, 66)]
    seeded = build_library(tmp_path, paragraphs)
    conn, cfg = seeded.conn, seeded.cfg
    index_capture_vector(conn, seeded.capture_id)
    result = run_due_index_jobs(cfg, ScriptedProvider())
    assert [o.state for o in result.executed] == ["completed"]
    assert result.executed[0].indexed == 65
    assert conn.execute("SELECT COUNT(*) AS n FROM vec_docs").fetchone()["n"] == 65
    # 增量路径与既有全量路径行数一致（按 capture 增量 = 该 capture 全量）
    assert index_all(conn, ScriptedProvider()) == 65
