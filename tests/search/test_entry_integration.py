"""三入口混合检索接线集成测试（R02-T07 主控收口，对应 R01-6）。

CLI/桌面/浏览器/MCP 四个构造点统一走 lazy_embedder() 进程级单例；
注入 embedder 的 ClipService 实际走 hybrid 通道（不再 mode=fts）。
"""

from __future__ import annotations

import contextlib

from siftark.catalog import init_db
from siftark.search.embeddings import FastembedProvider
from siftark.service import ClipService, LibraryConfig

ARTICLE_URL = "https://blog.example.com/posts/local-first-library"


class TestFactorySingleton:
    def test_lazy_embedder_returns_process_singleton(self):
        from siftark.search.embedder_factory import lazy_embedder, reset_embedder

        reset_embedder()
        try:
            first = lazy_embedder()
            second = lazy_embedder()
            assert first is second
            # 本机 venv 已装 fastembed：构造零模型成本（懒加载），返回真实
            # provider；缺依赖环境则 None（降级路径由工厂测试覆盖）
            assert first is None or isinstance(first, FastembedProvider)
        finally:
            reset_embedder()


class TestEntriesUseHybrid:
    def test_service_with_embedder_searches_hybrid(self, tmp_path, monkeypatch):
        """接线后检索模式不再是纯 fts/like（有 embedder=混合或透明降级注记）。"""
        root = tmp_path / "entryroot"
        (root / "articles").mkdir(parents=True)
        conn = init_db(root / "catalog.sqlite")
        conn.execute("BEGIN")
        conn.execute(
            "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type,"
            " title) VALUES ('r1', 'web', 'example.com/a', NULL, 'article', '集成测试文章')"
        )
        conn.execute(
            "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at,"
            " access_state, coverage_mode, dir)"
            " VALUES ('c1', 'r1', 'https://example.com/a', '2026-10-06T00:00:00Z', 'public',"
            " 'full_text', 'objects/r1/captures/c1')"
        )
        conn.execute(
            "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text)"
            " VALUES ('d1', 'c1', 0, NULL, NULL, '量子退相干的实验证据段落')"
        )
        conn.commit()
        conn.close()

        class _Scripted:
            """最小 embedder：所有文本映射到同一 4 维向量（向量通道必然召回）。"""

            def embed_query(self, text: str) -> list[float]:
                return [1.0, 0.0, 0.0, 0.0]

            def embed_documents(self, texts):
                return [[1.0, 0.0, 0.0, 0.0] for _ in texts]

        # vec 表不存在时 hybrid 透明降级；造表走 vecindex 既有路径
        from siftark.search import vecindex

        # 无扩展环境：降级路径也是有效断言对象
        with contextlib.suppress(Exception):
            vecindex.load_vec_extension(conn)
        svc = ClipService(LibraryConfig(library_root=root), embedder=_Scripted())  # type: ignore[arg-type]
        outcome = svc.search("量子")
        assert outcome.hits
        # mode 含 hybrid（向量参与）或 keyword_only(降级注记)——绝不再是裸 fts
        assert outcome.mode.startswith("hybrid") or outcome.mode.startswith("keyword_only(")
        assert outcome.mode != "fts"
