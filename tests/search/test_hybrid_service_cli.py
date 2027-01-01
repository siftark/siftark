"""P3-4 service/CLI 集成测试：embedder 注入后 mode 变化、限额沿用、
clipctl reindex 冒烟（Fake provider，零网络零真实模型）。

- service 层：ClipService(embedder=...) 注入后 search 走 hybrid（mode 变为
  hybrid_*），未注入时与 P3-2 纯关键词路径逐字一致（既有契约零回归）；
- CLI 层：reindex 子命令调 vecindex.index_all + catalog_meta 记 marker
  （model/dim/indexed_at/rows/weights），EMBEDDER 模块变量注入 Fake；
- Phase 3 审查修复回归：I-1 降级库 reindex 自愈（补建 vec_docs +
  vec_extension marker 修正回 ok）；I-2 生产路径 HF_HUB_OFFLINE 钉定 +
  marker weights 字段（None → "unpinned"）。
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from pathlib import Path

import sqlite_vec

from siftark.catalog import connect as catalog_connect
from siftark.catalog import init_db
from siftark.cli.app import main
from siftark.jobs import new_ulid
from siftark.search.embeddings import (
    EMBEDDING_DIM,
    EmbeddingProvider,
    FakeEmbeddingProvider,
)
from siftark.search.vecindex import index_all
from siftark.service import ClipService, LibraryConfig


def _service(
    tmp_path: Path, embedder: EmbeddingProvider | None = None
) -> ClipService:
    return ClipService(LibraryConfig(library_root=tmp_path / "svcroot"), embedder=embedder)


def _seed(service: ClipService, resource_id: str, title: str, paragraphs: list[str]) -> None:
    """直写 catalog 造检索单元（服务测试惯用 SQL 造数，触发器同步 FTS）。"""
    conn = catalog_connect(service.cfg.catalog_path)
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
            "'full_text', 1, '[]', 'articles/svc.md')",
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


def test_service_mode_changes_with_embedder(tmp_path: Path) -> None:
    """embedder 注入后 mode 变化：fts → hybrid_semantic(fts)；命中同一 doc。"""
    svc = _service(tmp_path)
    _seed(svc, "01SVCHYB000001", "混合检索接线样本", ["苔原植被的采样方法与记录", "无关段落"])
    plain = svc.search("苔原植被")
    assert plain.mode == "fts"

    fake = FakeEmbeddingProvider(dim=EMBEDDING_DIM)
    conn = catalog_connect(svc.cfg.catalog_path)
    try:
        index_all(conn, fake)
    finally:
        conn.close()
    boosted = _service(tmp_path, embedder=fake).search("苔原植被")
    assert boosted.mode == "hybrid_semantic(fts)"
    assert boosted.hits[0].doc_id == plain.hits[0].doc_id  # keyword rank 0 永远第一
    assert boosted.total >= plain.total  # 向量补充只增不减（本例召回其余 doc）

    precise = _service(tmp_path, embedder=fake)
    _seed(precise, "01SVCHYB000002", "版本号样本", ["反向代理层采用 Caddy v2.11.3 部署"])
    hit = precise.search("v2.11.3")
    assert hit.mode == "hybrid_precise(fts)"


def test_service_per_resource_limit_with_embedder(tmp_path: Path) -> None:
    """注入 embedder 后每资源 ≤3 段 / total 语义沿用（融合后裁，不双计）。"""
    svc = _service(tmp_path)
    _seed(svc, "01SVCHYB000003", "限额样本", [f"雪鸮出没第 {i} 次观测" for i in range(1, 6)])
    fake = FakeEmbeddingProvider(dim=EMBEDDING_DIM)
    conn = catalog_connect(svc.cfg.catalog_path)
    try:
        index_all(conn, fake)
    finally:
        conn.close()
    outcome = _service(tmp_path, embedder=fake).search("雪鸮")
    assert outcome.mode == "hybrid_semantic(like)"
    assert len(outcome.hits) == 3
    # R03-T08 统一出口 total 口径：每资源≤3 封顶后（5 段→3）
    assert outcome.total == 3


def test_cli_reindex_smoke(tmp_path: Path, monkeypatch, capsys) -> None:
    """clipctl reindex 冒烟（Fake）：行数/耗时/marker 输出 + catalog_meta 落库。"""
    root = tmp_path / "cliroot"
    root.mkdir()
    conn = init_db(root / "catalog.sqlite")
    try:
        conn.execute("BEGIN")
        conn.execute(
            "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type, title)"
            " VALUES ('resREIDX00001', 'web', 'native-x', NULL, 'article', 'reindex 冒烟')"
        )
        conn.execute(
            "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at,"
            " access_state, coverage_mode, dir)"
            " VALUES ('capREIDX00001', 'resREIDX00001', 'https://example.com/x',"
            " '2026-10-04T00:00:00Z', 'public', 'full_text', 'articles/x')"
        )
        conn.execute(
            "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text)"
            " VALUES ('docREIDX00001', 'capREIDX00001', 0, NULL, NULL, '可索引的正文段落')"
        )
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setattr("siftark.cli.app.EMBEDDER", FakeEmbeddingProvider(dim=EMBEDDING_DIM))
    assert main(["reindex", "--root", str(root)]) == 0
    out = capsys.readouterr().out
    assert "索引行数: 1" in out
    assert "耗时:" in out
    assert "fake-sha256-v1" in out  # marker 元数据来自 provider.caps()（离线）
    assert "marker: catalog_meta.vec_index" in out
    assert "权重钉定" in out

    check = sqlite3.connect(root / "catalog.sqlite")
    try:
        value = check.execute(
            "SELECT value FROM catalog_meta WHERE key = 'vec_index'"
        ).fetchone()[0]
    finally:
        check.close()
    marker = json.loads(value)
    assert marker["model"] == "fake-sha256-v1"
    assert marker["dim"] == EMBEDDING_DIM
    assert marker["rows"] == 1
    assert marker["indexed_at"]
    # I-2：weights 字段 = provider.weights_digest()（embed 过 → 字典指纹）
    assert marker["weights"] == {
        "fake-sha256-v1": hashlib.sha256(b"fake-sha256-v1").hexdigest()
    }

    # --rebuild 二跑幂等（行数不变；不炸）
    assert main(["reindex", "--rebuild", "--root", str(root)]) == 0
    assert "索引行数: 1" in capsys.readouterr().out


def test_cli_reindex_selfheals_degraded_v3(tmp_path: Path, monkeypatch, capsys) -> None:
    """I-1 回归（CLI 路径）：无扩展环境迁移降级的库（无 vec_docs、marker
    unavailable）→ 「后来装好扩展」后 clipctl reindex 自愈——open_vec 补建
    表、vec_extension marker 修正回 ok，无需重跑迁移。"""

    def boom() -> str:
        msg = "simulated: sqlite-vec not installed"
        raise RuntimeError(msg)

    root = tmp_path / "cliroot"
    root.mkdir()
    monkeypatch.setattr(sqlite_vec, "loadable_path", boom)
    conn = init_db(root / "catalog.sqlite")  # 降级迁移：v3 但跳过 vec 表
    try:
        conn.execute("BEGIN")
        conn.execute(
            "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type, title)"
            " VALUES ('resREIDX00002', 'web', 'native-x2', NULL, 'article', '降级自愈样本')"
        )
        conn.execute(
            "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at,"
            " access_state, coverage_mode, dir)"
            " VALUES ('capREIDX00002', 'resREIDX00002', 'https://example.com/y',"
            " '2026-10-04T00:00:00Z', 'public', 'full_text', 'articles/y')"
        )
        conn.execute(
            "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text)"
            " VALUES ('docREIDX00002', 'capREIDX00002', 0, NULL, NULL, '降级库的可索引正文')"
        )
        conn.commit()
    finally:
        conn.close()

    monkeypatch.undo()  # 恢复真实扩展（模拟「后来装好 sqlite-vec」）
    monkeypatch.setattr(
        "siftark.cli.app.EMBEDDER", FakeEmbeddingProvider(dim=EMBEDDING_DIM)
    )
    assert main(["reindex", "--root", str(root)]) == 0
    out = capsys.readouterr().out
    assert "自愈" in out
    assert "索引行数: 1" in out

    check = sqlite3.connect(root / "catalog.sqlite")
    try:
        tables = {
            row[0]
            for row in check.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        extension = check.execute(
            "SELECT value FROM catalog_meta WHERE key = 'vec_extension'"
        ).fetchone()[0]
        marker = json.loads(
            check.execute(
                "SELECT value FROM catalog_meta WHERE key = 'vec_index'"
            ).fetchone()[0]
        )
    finally:
        check.close()
    assert "vec_docs" in tables  # 自愈补建的向量表
    assert extension == "ok"  # marker 修正回 ok
    assert marker["rows"] == 1  # 索引本体重建成功（恢复路径不再断裂）


def test_cli_reindex_production_pins_hf_hub_offline(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """I-2：生产路径（EMBEDDER=None）setdefault HF_HUB_OFFLINE=1（冷缓存明确
    报错让用户显式联网下载，热缓存离线跑）；用户显式设置不被覆盖。

    FastembedProvider 以模块名替换注入离线替身（零真实模型零网络）；
    空库零文档 → provider 未 embed → marker weights 记 "unpinned"。
    """
    root = tmp_path / "cliroot"
    root.mkdir()
    monkeypatch.setattr(
        "siftark.cli.app.FastembedProvider",
        lambda: FakeEmbeddingProvider(dim=EMBEDDING_DIM),
    )

    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    try:
        assert main(["reindex", "--root", str(root)]) == 0
        assert os.environ.get("HF_HUB_OFFLINE") == "1"  # 生产进程默认离线钉定
    finally:
        os.environ.pop("HF_HUB_OFFLINE", None)  # 生产码直写 env，手动清理防串扰

    # setdefault 语义：用户显式设 0（选择联网）→ 不覆盖
    monkeypatch.setenv("HF_HUB_OFFLINE", "0")
    assert main(["reindex", "--rebuild", "--root", str(root)]) == 0
    assert os.environ["HF_HUB_OFFLINE"] == "0"
    assert "unpinned" in capsys.readouterr().out

    check = sqlite3.connect(root / "catalog.sqlite")
    try:
        marker = json.loads(
            check.execute(
                "SELECT value FROM catalog_meta WHERE key = 'vec_index'"
            ).fetchone()[0]
        )
    finally:
        check.close()
    assert marker["rows"] == 0  # 空库
    assert marker["weights"] == "unpinned"  # 未 embed → None → "unpinned"
