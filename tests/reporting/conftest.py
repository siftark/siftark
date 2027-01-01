"""tests/reporting 公共夹具：tmp 假库根 + 纯 SQL 造数，零网络零真实库根。

报告页是 catalog 只读视图，测试直接用 SQL 造 resources/captures/jobs 行
（不经 capture 管道），完全离线。
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from pathlib import Path

import pytest

from siftark.catalog import connect as catalog_connect
from siftark.catalog import init_db
from siftark.jobs import new_ulid
from siftark.service import LibraryConfig


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """tmp_path 假库根（绝不触碰默认真实库根）。"""
    return tmp_path / "libroot"


@pytest.fixture
def cfg(root: Path) -> LibraryConfig:
    """假库根配置（显式传入，不依赖环境变量）。"""
    return LibraryConfig(library_root=root)


@pytest.fixture
def connect(root: Path) -> Callable[[], sqlite3.Connection]:
    """打开（必要时先建）假库根 catalog 的连接，调用方负责 close。"""

    def _connect() -> sqlite3.Connection:
        root.mkdir(parents=True, exist_ok=True)
        catalog = root / "catalog.sqlite"
        if not catalog.exists():
            init_db(catalog).close()
        return catalog_connect(catalog)

    return _connect


@pytest.fixture
def seed_job(root: Path) -> Callable[..., str]:
    """造一个 resource（可选带一个 capture）+ 一个 job，返回 job_id。

    - ``coverage_mode=None``：不建 capture（needs_login 等无内容场景）；
    - ``missing``：capture.missing 的 JSON 数组内容；
    - ``created_at``：显式时间戳（默认值便于倒序断言）。
    """

    def _seed(
        *,
        state: str,
        last_error: str | None = None,
        title: str | None = None,
        platform: str = "web",
        coverage_mode: str | None = None,
        missing: list[str] | None = None,
        created_at: str = "2026-10-04T08:00:00Z",
    ) -> str:
        root.mkdir(parents=True, exist_ok=True)
        catalog = root / "catalog.sqlite"
        if not catalog.exists():
            init_db(catalog).close()
        resource_id, job_id = new_ulid(), new_ulid()
        conn = sqlite3.connect(catalog)
        try:
            conn.execute("BEGIN")
            conn.execute(
                "INSERT OR IGNORE INTO resources "
                "(resource_id, platform, native_id, part_id, content_type, title) "
                "VALUES (?, ?, ?, NULL, 'article', ?)",
                (resource_id, platform, f"https://example.com/{resource_id}", title),
            )
            if coverage_mode is not None:
                conn.execute(
                    "INSERT INTO captures "
                    "(capture_id, resource_id, submitted_url, resolved_page_url, "
                    "captured_at, access_state, adapter, adapter_revision, coverage_mode, "
                    "coverage_complete, missing, published_at, dir) "
                    "VALUES (?, ?, ?, NULL, ?, 'public', 'seed', 't11', ?, 1, ?, NULL, "
                    "'articles/seed.md')",
                    (
                        new_ulid(),
                        resource_id,
                        f"https://example.com/{resource_id}",
                        created_at,
                        coverage_mode,
                        json.dumps(missing or []),
                    ),
                )
            conn.execute(
                "INSERT INTO jobs "
                "(job_id, resource_id, capture_id, kind, state, permissions, "
                "attempts, max_attempts, last_error, created_at, updated_at) "
                "VALUES (?, ?, NULL, 'capture', ?, '{}', 0, 3, ?, ?, ?)",
                (job_id, resource_id, state, last_error, created_at, created_at),
            )
            conn.commit()
        finally:
            conn.close()
        return job_id

    return _seed
