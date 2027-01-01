"""tests/service 公共夹具：全部离线，零网络，零真实库根。

- HTTP 一律 httpx.MockTransport（复用 tests/adapters/fixtures 的页面样本）；
- 网络闸门的 DNS 解析器注入假实现（任何 host → 公网 TEST-NET-3 地址），
  避免 capture 链路对 fixture 域名发起真实 DNS 查询；
- 库根用 tmp_path 假库根（LibraryConfig 显式传入，绝不依赖默认值）。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from siftark.jobs import new_ulid
from siftark.policy import NetworkGuard, Policy
from siftark.service import ClipService, LibraryConfig

FIXTURES_DIR = Path(__file__).parent.parent / "adapters" / "fixtures"

#: 正常文章页的 URL（canonical 形态 = resources.native_id）
ARTICLE_URL = "https://blog.example.com/posts/local-first-library"

#: 假 DNS 解析结果：TEST-NET-3（203.0.113.0/24，公网保留段，绝不命中内网清单）
_PUBLIC_ADDR = ["203.0.113.10"]


@pytest.fixture
def load_fixture() -> Callable[[str], str]:
    """按文件名读 tests/adapters/fixtures 的 HTML 样本。"""

    def _load(name: str) -> str:
        return (FIXTURES_DIR / name).read_text(encoding="utf-8")

    return _load


@pytest.fixture(autouse=True)
def _offline_guard(monkeypatch):
    """capture 链路内建的 NetworkGuard 走假 DNS 解析（零真实网络）。

    覆盖两处构造点：web 抓取管道与 orchestrator 的短链展开器（P04 起
    capture_url 在身份解析阶段即构造 NetworkGuard 做逐跳闸门）。
    """

    def _factory(policy: Policy) -> NetworkGuard:
        return NetworkGuard(policy, resolver=lambda host: _PUBLIC_ADDR)

    monkeypatch.setattr("siftark.adapters.web.pipeline.NetworkGuard", _factory)
    monkeypatch.setattr("siftark.service.orchestrator.NetworkGuard", _factory)


@pytest.fixture
def cfg(tmp_path: Path) -> LibraryConfig:
    """tmp_path 假库根的配置（显式传入，不依赖环境变量与默认值）。"""
    return LibraryConfig(library_root=tmp_path / "libroot")


@pytest.fixture
def make_transport(load_fixture) -> Callable[..., httpx.MockTransport]:
    """构造服务测试用 MockTransport：默认服务正常文章页（图片 404→missing）。"""

    def _make(page_html: str | None = None, *, page_url: str = ARTICLE_URL) -> httpx.MockTransport:
        html = page_html if page_html is not None else load_fixture("article.html")

        def handler(request: httpx.Request) -> httpx.Response:
            if str(request.url) == page_url:
                return httpx.Response(
                    200, text=html, headers={"Content-Type": "text/html; charset=utf-8"}
                )
            # 文章内图片等次要请求：404（→ completed + missing 记录，不影响主链）
            return httpx.Response(404, text="not found")

        return httpx.MockTransport(handler)

    return _make


@pytest.fixture
def service(cfg: LibraryConfig) -> ClipService:
    """默认配置（默认政策）的服务实例；transport 由各测试按需注入。"""
    return ClipService(cfg)


def seed_documents(
    cfg: LibraryConfig,
    *,
    resource_id: str,
    capture_id: str,
    platform: str = "web",
    content_type: str = "article",
    title: str | None = None,
    coverage_mode: str = "metadata_only",
    paragraphs: list[str] | None = None,
) -> list[str]:
    """直接写 catalog 造检索单元（documents 管线是 P3-1，服务测试用 SQL 造数）。

    返回按序生成的 doc_id 列表（与 paragraphs 一一对应；title 非空时 ord=0
    先写标题行，与 backfill 登记器口径一致）。
    """
    conn: sqlite3.Connection = sqlite3.connect(cfg.catalog_path)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN")
        conn.execute(
            "INSERT OR IGNORE INTO resources "
            "(resource_id, platform, native_id, part_id, content_type, title) "
            "VALUES (?, ?, ?, NULL, ?, ?)",
            (resource_id, platform, f"{platform}://{resource_id}", content_type, title),
        )
        conn.execute(
            "INSERT INTO captures "
            "(capture_id, resource_id, submitted_url, resolved_page_url, captured_at, "
            "access_state, adapter, adapter_revision, coverage_mode, coverage_complete, "
            "missing, published_at, dir) "
            "VALUES (?, ?, ?, NULL, '2026-10-04T00:00:00Z', 'public', 'backfill', 'p1-t8', "
            "?, 1, '[]', NULL, 'articles/fake.md')",
            (capture_id, resource_id, f"https://example.com/{resource_id}", coverage_mode),
        )
        doc_ids: list[str] = []
        order = 0
        if title:
            doc_id = new_ulid()
            conn.execute(
                "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text) "
                "VALUES (?, ?, ?, NULL, NULL, ?)",
                (doc_id, capture_id, order, title),
            )
            doc_ids.append(doc_id)
            order += 1
        for paragraph in paragraphs or []:
            doc_id = new_ulid()
            conn.execute(
                "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text) "
                "VALUES (?, ?, ?, NULL, NULL, ?)",
                (doc_id, capture_id, order, paragraph),
            )
            doc_ids.append(doc_id)
            order += 1
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()
    return doc_ids


@pytest.fixture
def seed(cfg: LibraryConfig):
    """往假库根 catalog 里直接造检索单元（documents 管线是 P3-1，测试用 SQL 造数）。"""

    def _seed(**kwargs) -> list[str]:
        return seed_documents(cfg, **kwargs)

    return _seed

