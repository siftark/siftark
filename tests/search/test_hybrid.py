"""P3-4 混合检索引擎测试：查询分类 / precise 关键词优先 / semantic RRF 数学
断言 / 降级透明 / channels / 限额 / filters 对向量补充的过滤。

全部离线：向量用手工构造的确定性 provider（相近文本给相近向量；
FakeEmbeddingProvider 的 sha256 向量无语义结构，只用作降级路径的占位），
sqlite-vec 用真扩展（本机依赖已装，P3-3 已实测其行为）。

RRF 口径（手算断言依据）：k=60、rank 取 **0 基位次**——第 1 名贡献
1/60，双通道第 1 名（kw rank 0 + vec rank 0）= 1/60 + 1/60。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
import sqlite_vec

from siftark.catalog import connect, init_db, migrate
from siftark.jobs import new_ulid
from siftark.search.embeddings import (
    EMBEDDING_DIM,
    EmbeddingCaps,
    FakeEmbeddingProvider,
)
from siftark.search.hybrid import (
    RRF_K,
    VECTOR_SUPPLEMENT_SCORE,
    classify_query,
    search_hybrid,
)
from siftark.search.keyword import search_keyword
from siftark.search.vecindex import index_all

DIM = EMBEDDING_DIM


def _vec(*coords: float) -> list[float]:
    """稀疏坐标 → DIM 维稠密向量（未给的分量为 0）。"""
    out = [0.0] * DIM
    for i, x in enumerate(coords):
        out[i] = x
    return out


_U = _vec(1.0)
_V = _vec(0.0, 1.0)


class ScriptedProvider:
    """手工向量表 provider（未登记文本回退 sha256 确定向量，防 KeyError）。"""

    def __init__(self, mapping: dict[str, list[float]]) -> None:
        self._mapping = mapping
        self._fallback = FakeEmbeddingProvider(dim=DIM)

    def caps(self) -> EmbeddingCaps:
        return EmbeddingCaps(provider_name="scripted-test", model_name="hand-made", dim=DIM)

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        return [
            self._mapping.get(text) or self._fallback.embed_texts([text])[0]
            for text in texts
        ]


class ExplodingProvider:
    """embed_texts 一触即炸的 provider（降级路径：向量是增强不是依赖）。"""

    def caps(self) -> EmbeddingCaps:
        return EmbeddingCaps(provider_name="boom", model_name="boom-model", dim=DIM)

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        msg = "simulated embedder failure"
        raise RuntimeError(msg)


def _seed_docs(
    conn: sqlite3.Connection,
    resource_id: str,
    paragraphs: list[str],
    *,
    platform: str = "web",
    title: str | None = None,
) -> list[str]:
    """造一个资源 + capture + documents（返回 doc_id 列表；title 非空时
    ord=0 先写标题行，与 tests/search/conftest.seed_resource 口径一致）。"""
    capture_id = f"cap{resource_id[-10:]}"
    conn.execute("BEGIN")
    conn.execute(
        "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type, title)"
        " VALUES (?, ?, ?, NULL, 'article', ?)",
        (resource_id, platform, f"https://example.com/{resource_id}", title),
    )
    conn.execute(
        "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at,"
        " access_state, coverage_mode, dir)"
        " VALUES (?, ?, ?, '2026-10-04T00:00:00Z', 'public', 'full_text', 'articles/x')",
        (capture_id, resource_id, f"https://example.com/{resource_id}"),
    )
    doc_ids: list[str] = []
    for order, text in enumerate(([title] if title else []) + paragraphs):
        doc_id = new_ulid()
        conn.execute(
            "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text)"
            " VALUES (?, ?, ?, NULL, NULL, ?)",
            (doc_id, capture_id, order, text),
        )
        doc_ids.append(doc_id)
    conn.commit()
    return doc_ids


# ---------------------------------------------------------------------------
# 查询分类（融合策略核心：§10.2 精确形态关键词优先）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("v2.11.3", "precise"),  # 版本号
        ("Caddy v2.11.3 部署", "precise"),
        ("X-100", "precise"),  # 型号（字母-数字经连字符）
        ("A5", "precise"),  # 型号（字母数字连写）
        ("iPhone15", "precise"),
        ("0.5%", "precise"),  # 百分数
        ("50 %", "precise"),
        ("￥199", "precise"),  # 金额
        ("199元", "precise"),
        ("8848", "precise"),  # ≥4 位纯数字
        ("20261004", "precise"),
        ('"精确短语"查询', "precise"),  # 引号锚定
        ("《微信视频号归档研究笔记》", "precise"),  # 书名号
        ("怎么搭建知识库", "semantic"),
        ("那个全文索引教程", "semantic"),
        ("微信", "semantic"),
        ("量子计算入门介绍", "semantic"),
    ],
)
def test_classify_query_matrix(query: str, expected: str) -> None:
    assert classify_query(query) == expected


# ---------------------------------------------------------------------------
# precise 档：关键词命中永远在前，向量只补尾（§10.2）
# ---------------------------------------------------------------------------


def test_precise_keyword_first_vector_supplements(corpus) -> None:
    """precise：keyword 命中文档 A（含 v2.11.3）第一，语义相近但无关键词的
    文档 B 只能作向量补充排在 A 之后（final_score 固定 0.3）。"""
    conn = corpus.conn
    art_doc = conn.execute(
        "SELECT doc_id FROM documents WHERE text LIKE '%v2.11.3%'"
    ).fetchone()["doc_id"]
    ts_doc = conn.execute(
        "SELECT doc_id FROM documents WHERE text LIKE '%第二部分讲 Caddy%'"
    ).fetchone()["doc_id"]
    # 查询向量只近 B（ts 的 Caddy 部署段）；A 距查询较远但仍在语义阈值内
    art_text = conn.execute(
        "SELECT text FROM documents WHERE doc_id = ?", (art_doc,)
    ).fetchone()["text"]
    provider = ScriptedProvider({
        "v2.11.3": _U,
        "[00:05:40] 第二部分讲 Caddy 的部署（Node X1 服务器）。": _U,
        art_text: _vec(0.6, 0.8),
    })
    index_all(conn, provider)

    outcome = search_hybrid(conn, "v2.11.3", embedder=provider)
    assert outcome.mode == "hybrid_precise(fts)"
    assert outcome.hits[0].doc_id == art_doc
    # keyword 命中沿用其口径分（FTS 第 1 名 = 1.0），且被向量表标注双通道
    assert outcome.hits[0].final_score == outcome.hits[0].score == 1.0
    assert outcome.hits[0].channels == ("fts", "vector")
    assert outcome.hits[0].vec_distance is not None

    b_positions = [i for i, hit in enumerate(outcome.hits) if hit.doc_id == ts_doc]
    assert b_positions, "语义相近但无关键词的文档 B 应作为向量补充出现"
    b_hit = outcome.hits[b_positions[0]]
    assert b_positions[0] > 0  # A 永远第一
    assert b_hit.channels == ("vector",)
    assert b_hit.final_score == VECTOR_SUPPLEMENT_SCORE == 0.3
    assert b_hit.vec_distance is not None
    assert b_hit.vec_distance < outcome.hits[0].vec_distance  # B 才是向量最近邻
    assert b_hit.capture_id is not None and b_hit.snippet  # 补充行带完整定位字段


def test_full_scope_candidates_are_read_once_without_changing_results(corpus, monkeypatch):
    from siftark.search import hybrid
    from siftark.search.scope import SearchScope

    conn = corpus.conn
    provider = FakeEmbeddingProvider(dim=DIM)
    index_all(conn, provider)
    expected = hybrid.search_hybrid(
        conn, "没有关键词的查询", embedder=provider, scope=SearchScope(),
        total_limit=hybrid.DEFAULT_VEC_TOP_K,
    )
    calls = []
    query_vec_in_memory = hybrid.query_vec_in_memory

    def observed_query(*args, **kwargs):
        calls.append(kwargs["top_k"])
        return query_vec_in_memory(*args, **kwargs)

    monkeypatch.setattr(hybrid, "query_vec_in_memory", observed_query)
    actual = hybrid.search_hybrid(
        conn, "没有关键词的查询", embedder=provider, scope=SearchScope(), total_limit=None,
    )
    assert actual == expected
    assert calls == [hybrid.DEFAULT_VEC_TOP_K]

# ---------------------------------------------------------------------------
# semantic 档：RRF 数学断言（k=60，rank 0 基）
# ---------------------------------------------------------------------------


def test_semantic_rrf_math(tmp_path: Path) -> None:
    """RRF 手算：keyword 排名 [A,B]、vector 排名 [B,C]（vec_top_k=2）→
    双通道 B 总分最高；final_score 与 1/(60+rank) 逐项一致。"""
    conn = init_db(tmp_path / "catalog.sqlite")
    try:
        # LIKE 通道按 resource_id 升序 → resSEMA < resSEMB：keyword 排名 [A, B]
        a_docs = _seed_docs(conn, "resSEMA00001", ["量子计算的入门介绍"], title="甲文")
        b_docs = _seed_docs(conn, "resSEMB00001", ["量子计算进阶话题"], title="乙文")
        c_docs = _seed_docs(conn, "resSEMC00001", ["经典力学复习"], title="丙文")
        provider = ScriptedProvider({
            "量子": _U,  # 查询侧
            "量子计算进阶话题": _U,  # B：dist 0 → vector rank 0
            "经典力学复习": _vec(0.9, 0.1),  # C：dist ≈ 0.14 → vector rank 1
            "量子计算的入门介绍": _V,  # A：dist ≈ 1.41 → top_k=2 之外
        })
        index_all(conn, provider)

        outcome = search_hybrid(conn, "量子", embedder=provider, vec_top_k=2)
        assert outcome.mode == "hybrid_semantic(like)"
        ids = [hit.doc_id for hit in outcome.hits]
        assert ids == [b_docs[1], a_docs[1], c_docs[1]]  # B > A > C
        # 手算断言：A = 1/60；B = 1/61 + 1/60；C = 1/61
        assert outcome.hits[0].final_score == pytest.approx(1 / (RRF_K + 1) + 1 / RRF_K)
        assert outcome.hits[1].final_score == pytest.approx(1 / RRF_K)
        assert outcome.hits[2].final_score == pytest.approx(1 / (RRF_K + 1))
        # channels：双通道命中标两通道（keyword 通道在前），单通道各标各的
        assert outcome.hits[0].channels == ("like", "vector")
        assert outcome.hits[1].channels == ("like",)
        assert outcome.hits[2].channels == ("vector",)
        assert outcome.hits[0].vec_distance == pytest.approx(0.0)
        assert outcome.total == 3
    finally:
        conn.close()


def test_semantic_metadata_integrated_into_rrf_with_priority_boost(tmp_path: Path) -> None:
    """semantic 档 metadata 标题命中参与 RRF 并获得正向优先加权，不再以 0.0 垫底。"""
    conn = init_db(tmp_path / "catalog.sqlite")
    try:
        _seed_docs(conn, "resMTA0000001", ["正文关键词命中段落"], title="甲文")
        conn.execute(
            "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type, title)"
            " VALUES ('resMTA0000002', 'web', 'https://example.com/only-meta', NULL,"
            " 'article', '标题关键词的仅元数据样本')"
        )
        conn.commit()
        outcome = search_hybrid(conn, "关键词", embedder=FakeEmbeddingProvider(dim=DIM))
        assert outcome.mode == "hybrid_semantic(mixed)"
        meta_hit = next(h for h in outcome.hits if h.channel == "metadata")
        assert meta_hit.doc_id is None
        assert meta_hit.final_score > 0.0
        assert meta_hit.channels == ("metadata",)
        # 标题匹配获得正向加权，排在单通道正文命中之前
        assert outcome.hits[0].resource_id == "resMTA0000002"
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 降级透明（向量是增强不是依赖）
# ---------------------------------------------------------------------------


def test_degrade_embedder_none(corpus) -> None:
    """embedder=None → keyword_only：结果与纯 keyword 引擎一致。"""
    outcome = search_hybrid(corpus.conn, "视频号归档", embedder=None)
    assert outcome.mode == "keyword_only(no_embedder)"
    assert outcome.note and "no_embedder" in outcome.note
    plain = search_keyword(corpus.conn, "视频号归档")
    assert [hit.doc_id for hit in outcome.hits] == [hit.doc_id for hit in plain.hits]
    assert outcome.total == plain.total
    assert all(hit.channels == (hit.channel,) for hit in outcome.hits)


def test_degrade_vec_table_missing(tmp_path: Path) -> None:
    """vec 表缺失（无扩展环境跳过过 v3 建表的库）→ 降级 + mode 注记，不炸。"""
    db = tmp_path / "catalog.sqlite"
    conn = connect(db)
    try:
        migrate(conn, target=2)  # 忠实构造 v2 库（无 vec_docs）
        _seed_docs(conn, "resDGRD000001", ["量子计算的入门介绍"], title="降级样本")
        outcome = search_hybrid(conn, "量子", embedder=FakeEmbeddingProvider(dim=DIM))
        assert outcome.mode == "keyword_only(vec_table_missing)"
        assert "vec_table_missing" in (outcome.note or "")
        assert [hit.doc_id for hit in outcome.hits]  # keyword 结果照常返回
        assert all(hit.vec_distance is None for hit in outcome.hits)
    finally:
        conn.close()


def test_degrade_extension_load_failed(tmp_path: Path, monkeypatch) -> None:
    """扩展挂载失败（新连接 + loadable_path 被破坏）→ 降级 + mode 注记。"""
    db = tmp_path / "catalog.sqlite"
    init_db(db).close()  # v3 库（vec 表已建）
    conn = connect(db)  # 新连接：扩展未挂（连接级状态）
    try:
        _seed_docs(conn, "resDGRD000002", ["量子计算的入门介绍"], title="降级样本")

        def boom() -> str:
            msg = "simulated: sqlite-vec not loadable"
            raise RuntimeError(msg)

        monkeypatch.setattr(sqlite_vec, "loadable_path", boom)
        outcome = search_hybrid(conn, "量子", embedder=FakeEmbeddingProvider(dim=DIM))
        assert outcome.mode == "keyword_only(extension_load_failed)"
        assert "extension_load_failed" in (outcome.note or "")
    finally:
        conn.close()


def test_degrade_embedder_exception(tmp_path: Path) -> None:
    """embedder 抛其他异常 → 同样降级 + mode 注记（异常类型名），不炸。"""
    conn = init_db(tmp_path / "catalog.sqlite")
    try:
        _seed_docs(conn, "resDGRD000003", ["量子计算的入门介绍"], title="降级样本")
        outcome = search_hybrid(conn, "量子", embedder=ExplodingProvider())
        assert outcome.mode.startswith("keyword_only(vec_query_failed")
        assert "RuntimeError" in outcome.mode  # 脱敏：只含异常类型名
        assert [hit.doc_id for hit in outcome.hits]
    finally:
        conn.close()


def test_empty_query_never_touches_embedder(tmp_path: Path) -> None:
    """空/仅标点查询：与 keyword 引擎口径一致（mode 'like' + 注记），
    embedder 零调用（ExplodingProvider 若被调用会炸）。"""
    conn = init_db(tmp_path / "catalog.sqlite")
    try:
        outcome = search_hybrid(conn, "   ", embedder=ExplodingProvider())
        assert outcome.hits == ()
        assert outcome.total == 0
        assert outcome.mode == "like"
        assert outcome.note == "查询为空或仅标点"
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 限额（融合后再裁）与 filters
# ---------------------------------------------------------------------------


def test_limits_carried_after_fusion(tmp_path: Path) -> None:
    """每资源 ≤3 段 / 总量 ≤50 融合后统一裁；total 不因通道重入双计。"""
    conn = init_db(tmp_path / "catalog.sqlite")
    try:
        _seed_docs(
            conn,
            "resLIM0000001",
            [f"雪鸮出没第 {i} 次观测记录" for i in range(1, 7)],
            title="限额样本",
        )
        provider = ScriptedProvider(
            {
                "雪鸮": _U,
                "限额样本": _vec(0.9, 0.436),
                **{f"雪鸮出没第 {i} 次观测记录": _vec(0.95, 0.312) for i in range(1, 7)},
            }
        )
        index_all(conn, provider)
        outcome = search_hybrid(conn, "雪鸮", embedder=provider)
        assert outcome.mode == "hybrid_semantic(like)"
        # keyword 取 3 段 + 向量补回被裁的 3 段与不含关键词的标题行 → 融合
        # 排序后再裁到 3；total = distinct 命中（6 段 + 1 标题行 = 7，不双计）
        assert len(outcome.hits) == 3
        assert outcome.total == 7
        capped = search_hybrid(conn, "雪鸮", embedder=provider, total_limit=2)
        assert len(capped.hits) == 2
        assert capped.total == 7
    finally:
        conn.close()


def test_vector_supplement_respects_filters(tmp_path: Path) -> None:
    """filters 对向量补充同样生效（query_vec 无过滤，补充行按同一 WHERE 筛）。"""
    conn = init_db(tmp_path / "catalog.sqlite")
    try:
        a_docs = _seed_docs(conn, "resFLT0000001", ["量子纠缠实验记录"], title="甲文")
        b_docs = _seed_docs(
            conn, "resFLT0000002", ["隐形传态的通俗讲解"], platform="douyin", title="乙文"
        )
        provider = ScriptedProvider({"纠缠": _U, "隐形传态的通俗讲解": _U})
        index_all(conn, provider)

        open_outcome = search_hybrid(conn, "纠缠", embedder=provider)
        assert any(hit.doc_id == b_docs[1] for hit in open_outcome.hits)  # 无过滤：B 补充出现

        filtered = search_hybrid(
            conn, "纠缠", embedder=provider, filters={"platform": "web"}
        )
        # douyin 资源 B 整体被筛掉（正文与向量补充都不出现）；A 的命中保留
        assert all(hit.resource_id != "resFLT0000002" for hit in filtered.hits)
        assert filtered.hits[0].doc_id == a_docs[1]
        assert all(hit.platform == "web" for hit in filtered.hits)
    finally:
        conn.close()
