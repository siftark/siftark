"""tests/cli 公共夹具：离线（假 DNS + MockTransport）+ tmp_path 假库根。

CLI 层测试直接调 ``main(argv)``；capture 走 monkeypatch 服务工厂的
transport 参数（``siftark.cli.app.TRANSPORT``）。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from siftark.jobs import new_ulid
from siftark.policy import NetworkGuard, Policy

ARTICLE_URL = "https://blog.example.com/posts/local-first-library"
FIXTURES_DIR = Path(__file__).parent.parent / "adapters" / "fixtures"
_PUBLIC_ADDR = ["93.184.216.34"]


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
def root(tmp_path: Path) -> Path:
    """tmp_path 假库根（CLI --root 显式传入，零真实库根）。"""
    return tmp_path / "cliroot"


@pytest.fixture
def make_transport() -> Callable[[], httpx.MockTransport]:
    """服务正常文章页的 MockTransport（图片 404 → completed + missing）。"""
    html = (FIXTURES_DIR / "article.html").read_text(encoding="utf-8")

    def _make() -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            if str(request.url) == ARTICLE_URL:
                return httpx.Response(
                    200, text=html, headers={"Content-Type": "text/html; charset=utf-8"}
                )
            return httpx.Response(404, text="not found")

        return httpx.MockTransport(handler)

    return _make


@pytest.fixture
def seed_doc(root: Path) -> Callable[..., str]:
    """往假库根 catalog 造一个可检索 span，返回 doc_id（默认文案含「独角兽卡片」）。"""

    def _seed(*, text: str = "CLI 冒烟检索命中词独角兽卡片") -> str:
        root.mkdir(parents=True, exist_ok=True)
        if not (root / "catalog.sqlite").exists():
            from siftark.catalog import init_db
            init_db(root / "catalog.sqlite").close()
        conn = sqlite3.connect(root / "catalog.sqlite")
        try:
            conn.execute("BEGIN")
            resource_id, capture_id, doc_id = new_ulid(), new_ulid(), new_ulid()
            conn.execute(
                "INSERT INTO resources "
                "(resource_id, platform, native_id, part_id, content_type, title) "
                "VALUES (?, 'web', ?, NULL, 'article', 'CLI 冒烟文章')",
                (resource_id, f"https://example.com/{resource_id}"),
            )
            conn.execute(
                "INSERT INTO captures "
                "(capture_id, resource_id, submitted_url, resolved_page_url, "
                "captured_at, access_state, adapter, adapter_revision, coverage_mode, "
                "coverage_complete, missing, published_at, dir) "
                "VALUES (?, ?, ?, NULL, '2026-10-04T00:00:00Z', 'public', 'backfill', 'p1-t8', "
                "'metadata_only', 1, '[]', NULL, 'articles/cli.md')",
                (capture_id, resource_id, f"https://example.com/{resource_id}"),
            )
            conn.execute(
                "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text) "
                "VALUES (?, ?, 1, NULL, NULL, ?)",
                (doc_id, capture_id, text),
            )
            conn.commit()
        finally:
            conn.close()
        return doc_id

    return _seed


@pytest.fixture
def fetch_scalar(root: Path) -> Callable[..., object]:
    """对假库根 catalog 执行单值查询。"""

    def _fetch(sql: str, params: tuple = ()) -> object:
        conn = sqlite3.connect(root / "catalog.sqlite")
        try:
            return conn.execute(sql, params).fetchone()[0]
        finally:
            conn.close()

    return _fetch
