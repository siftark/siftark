"""tests/mcp_server 公共夹具：离线 + tmp_path 假库根 + 内存 MCP 会话。

内存会话模式参考 mcp SDK 自身测试：``create_client_server_memory_streams``
+ 底层 Server.run + ``ClientSession``（SDK 未提供现成的
create_connected_server_and_client 类助手，本文件即该助手的最小实现）。
"""

from __future__ import annotations

import sqlite3
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import anyio
import httpx
import pytest
from mcp.client.session import ClientSession
from mcp.shared.memory import create_client_server_memory_streams

from siftark.jobs import new_ulid
from siftark.mcp_server import build_server
from siftark.policy import NetworkGuard, Policy
from siftark.service import ClipService, LibraryConfig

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
def cfg(tmp_path: Path) -> LibraryConfig:
    return LibraryConfig(library_root=tmp_path / "mcproot")


@pytest.fixture
def service(cfg: LibraryConfig) -> ClipService:
    """带 MockTransport 的服务实例（正常文章页；图片 404 → completed + missing）。

    b23.tv 短链请求 → ConnectError（离线模拟「短链展开失败：network_error」，
    供 capture_url 的 needs_client 兜底路径走通，零真实网络）。
    """
    html = (FIXTURES_DIR / "article.html").read_text(encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == ARTICLE_URL:
            return httpx.Response(
                200, text=html, headers={"Content-Type": "text/html; charset=utf-8"}
            )
        if (request.url.host or "").endswith(("b23.tv", "bit.ly")):
            raise httpx.ConnectError("offline short link expansion")
        return httpx.Response(404, text="not found")

    return ClipService(cfg, transport=httpx.MockTransport(handler))


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
async def session(service: ClipService) -> AsyncIterator[ClientSession]:
    """连到 build_server(service) 的内存 ClientSession（已 initialize）。"""
    server = build_server(service)
    async with create_client_server_memory_streams() as (client_streams, server_streams):
        # MCPServer 的公开 run 只有 stdio 形态；内存会话需要驱动其底层
        # low-level Server（SDK 自身测试同款模式，私有属性访问仅限测试）
        lowlevel = server._lowlevel_server
        async with anyio.create_task_group() as tg:
            tg.start_soon(
                lowlevel.run,
                server_streams[0],
                server_streams[1],
                lowlevel.create_initialization_options(),
            )
            async with ClientSession(*client_streams) as client:
                await client.initialize()
                yield client
            tg.cancel_scope.cancel()


def seed_document(service: ClipService, *, text: str, title: str | None = None) -> str:
    """往服务库根造一个可检索 span（documents 管线是 P3-1），返回 doc_id。"""
    conn = sqlite3.connect(service.cfg.catalog_path)
    try:
        conn.execute("BEGIN")
        resource_id, capture_id, doc_id = new_ulid(), new_ulid(), new_ulid()
        conn.execute(
            "INSERT INTO resources "
            "(resource_id, platform, native_id, part_id, content_type, title) "
            "VALUES (?, 'web', ?, NULL, 'article', ?)",
            (resource_id, f"https://example.com/{resource_id}", title),
        )
        conn.execute(
            "INSERT INTO captures (capture_id, resource_id, submitted_url, resolved_page_url, "
            "captured_at, access_state, adapter, adapter_revision, coverage_mode, "
            "coverage_complete, missing, published_at, dir) "
            "VALUES (?, ?, ?, NULL, '2026-10-04T00:00:00Z', 'public', 'backfill', 'p1-t8', "
            "'metadata_only', 1, '[]', NULL, 'articles/mcp.md')",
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


@pytest.fixture
def seeder(service) -> Callable[..., str]:
    return lambda **kwargs: seed_document(service, **kwargs)
