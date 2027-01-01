"""P3-2 service 集成测试：ClipService.search 换引擎后契约层行为。

- mode 正确透出（'fts'|'like'|'metadata'|'mixed'）；score 有值且口径正确；
- 既有契约不回归：空查询 ValueError、未知 filter ValueError、
  SearchOutcome(hits, total) 旧构造点向后兼容（mode 默认 None）；
- LIKE 语义等价迁移（两字词、每资源 ≤3 段）在 service 层同样成立。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from siftark.service import ClipService, LibraryConfig, SearchOutcome


@pytest.fixture
def service(tmp_path: Path) -> ClipService:
    """tmp 假库根的服务实例（检索不需要 transport；构造即建 v2 catalog）。"""
    return ClipService(LibraryConfig(library_root=tmp_path / "svcroot"))


def _seed(service: ClipService, *, resource_id: str, title: str, paragraphs: list[str]) -> None:
    """直写 catalog 造检索单元（服务测试惯用 SQL 造数，触发器同步 FTS）。"""
    from siftark.jobs import new_ulid

    conn = sqlite3.connect(service.cfg.catalog_path)
    conn.row_factory = sqlite3.Row
    capture_id = new_ulid()
    try:
        conn.execute("BEGIN")
        conn.execute(
            "INSERT INTO resources "
            "(resource_id, platform, native_id, part_id, content_type, title) "
            "VALUES (?, 'web', ?, NULL, 'article', ?)",
            (resource_id, f"https://example.com/{resource_id}", title),
        )
        conn.execute(
            "INSERT INTO captures "
            "(capture_id, resource_id, submitted_url, captured_at, access_state, adapter, "
            "coverage_mode, coverage_complete, missing, dir) "
            "VALUES (?, ?, ?, '2026-10-04T00:00:00Z', 'public', 'backfill', "
            "'metadata_only', 1, '[]', 'articles/svc.md')",
            (capture_id, resource_id, f"https://example.com/{resource_id}"),
        )
        for order, text in enumerate([title, *paragraphs]):
            conn.execute(
                "INSERT INTO documents (doc_id, capture_id, ord, text) VALUES (?, ?, ?, ?)",
                (new_ulid(), capture_id, order, text),
            )
        conn.commit()
    finally:
        conn.close()


def test_search_mode_and_score_by_channel(service):
    """search 返回 mode 正确：fts / like / metadata 三类查询各有口径。"""
    _seed(
        service,
        resource_id="01SVCRESEA0001",
        title="苔原生态观测手记",
        paragraphs=[
            "第一段讲苔原植被的分布规律与采样方法。",
            "第二段记录蓝鲸洄游路线的观测数据。",
        ],
    )
    # ≥3 字 CJK → fts：score = 1/(1+位次) ∈ (0,1]
    fts = service.search("苔原植被")
    assert fts.mode == "fts" and fts.total == 1
    hit = fts.hits[0]
    assert hit.score is not None and 0 < hit.score <= 1
    assert hit.doc_id is not None
    assert "苔原植被" in hit.snippet

    # 两字 CJK → like：score 固定 0.5（口径注明，不冒充语义分）
    like = service.search("蓝鲸")
    assert like.mode == "like" and like.total == 1
    assert like.hits[0].score == 0.5

    # 仅标题/作者/标签 → metadata：score 固定 0.6、doc_id None
    conn = sqlite3.connect(service.cfg.catalog_path)
    try:
        conn.execute(
            "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type, "
            "title, author) VALUES ('01SVCRESMETA01', 'web', 'https://example.com/m', NULL, "
            "'article', '深空摄影参数速查', '天文台账号')"
        )
        conn.commit()
    finally:
        conn.close()
    meta = service.search("参数速查")
    assert meta.mode == "metadata" and meta.total == 1
    assert meta.hits[0].doc_id is None
    assert meta.hits[0].score == 0.6
    assert meta.hits[0].snippet == "深空摄影参数速查"


def test_search_contract_unchanged(service):
    """既有契约：空查询与未知 filter ValueError；SearchOutcome 向后兼容。"""
    with pytest.raises(ValueError, match="不能为空"):
        service.search("   ")
    with pytest.raises(ValueError, match="platform/content_type"):
        service.search("关键词", {"author": "张三"})
    # 旧构造点（两字段）不填 mode 仍合法 → 默认 None（向后兼容）
    legacy = SearchOutcome(hits=(), total=0)
    assert legacy.mode is None


def test_search_like_semantics_equivalent_migration(service):
    """LIKE 语义等价迁移：两字词命中、每资源 ≤3 段、total 计截断前总数。"""
    _seed(
        service,
        resource_id="01SVCRESLKE001",
        title="无关键词标题",
        paragraphs=[f"第 {i} 段都有关键词雪鸮出没" for i in range(1, 6)],
    )
    outcome = service.search("雪鸮")
    assert outcome.mode == "like"
    # R03-T08 统一出口：total=可翻页集合（每资源≤3 段封顶后）——5 段单资源→3
    assert outcome.total == 3
    assert len(outcome.hits) == 3
    assert all(hit.doc_id is not None for hit in outcome.hits)


def test_search_filters_still_work(service):
    """filters platform/content_type 过滤照常生效（引擎内校验）。"""
    _seed(
        service,
        resource_id="01SVCRESEB0001",
        title="平台过滤样本",
        paragraphs=["含过滤词的正文段落"],
    )
    assert service.search("过滤词", {"platform": "web"}).total == 1
    assert service.search("过滤词", {"platform": "douyin"}).total == 0
