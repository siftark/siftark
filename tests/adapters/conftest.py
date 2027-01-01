"""tests/adapters 公共夹具：全部离线，零网络。

- HTTP 一律走 httpx.MockTransport（handler 由各测试自建）；
- 网络闸门的 DNS 解析器注入假实现（任何 host → 公网 TEST-NET-3 地址），
  避免 guard 对 fixture 域名发起真实 DNS 查询；
- 库根用 tmp_path，绝不触碰真实库根 ~/Documents/Siftark Library/。
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from pathlib import Path

import pytest

from siftark.catalog import init_db
from siftark.identity import parse
from siftark.jobs import JobQueue, SubmitResult
from siftark.policy import NetworkGuard, Policy, PolicyEngine, load_policy
from siftark.policy.default import DEFAULT_POLICY_DICT

FIXTURES_DIR = Path(__file__).parent / "fixtures"

#: 正常文章页的规范 URL（resources.native_id 形态：追踪参数已剥、尾斜杠已归一）
ARTICLE_URL = "https://blog.example.com/posts/local-first-library"

#: 假 DNS 解析结果：TEST-NET-3（203.0.113.0/24，公网保留段，绝不命中内网清单）
_PUBLIC_ADDR = ["203.0.113.10"]


@pytest.fixture
def load_fixture() -> Callable[[str], str]:
    """按文件名读 fixture HTML（utf-8 文本）。"""

    def _load(name: str) -> str:
        return (FIXTURES_DIR / name).read_text(encoding="utf-8")

    return _load


@pytest.fixture
def fixture_path() -> Callable[[str], Path]:
    """fixture 文件的绝对路径（字节级断言用）。"""

    def _path(name: str) -> Path:
        return FIXTURES_DIR / name

    return _path


@pytest.fixture
def policy_obj(tmp_path: Path) -> Policy:
    """默认 policy.json（§3.4）加载出的 Policy。"""
    policy_path = tmp_path / "policy.json"
    policy_path.write_text(
        json.dumps(DEFAULT_POLICY_DICT, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return load_policy(policy_path)


@pytest.fixture
def public_guard(policy_obj: Policy) -> NetworkGuard:
    """DNS 解析恒返回公网地址的闸门：fixture 域名全部放行，零真实 DNS。"""
    return NetworkGuard(policy_obj, resolver=lambda host: _PUBLIC_ADDR)


@pytest.fixture(autouse=True)
def _offline_pipeline_guard(monkeypatch):
    """pipeline 内部自建的 NetworkGuard 也走假 DNS 解析（零真实网络）。

    生产路径不受影响：仅测试进程内把 siftark.adapters.web.pipeline
    的 NetworkGuard 构造替换为注入假 resolver 的版本。
    """

    def _factory(policy: Policy) -> NetworkGuard:
        return NetworkGuard(policy, resolver=lambda host: _PUBLIC_ADDR)

    monkeypatch.setattr("siftark.adapters.web.pipeline.NetworkGuard", _factory)


@pytest.fixture
def db(tmp_path: Path, policy_obj: Policy):
    """（conn, queue）一套：tmp_path 临时 catalog + 同连接的 JobQueue。"""
    conn: sqlite3.Connection = init_db(tmp_path / "catalog.sqlite")
    queue = JobQueue(conn, PolicyEngine(policy_obj))
    yield conn, queue
    conn.close()


@pytest.fixture
def submit_web(db):
    """把 web URL 提交进队列（默认正常文章页 URL）→ SubmitResult 工厂。"""
    _, queue = db

    def _submit(url: str = ARTICLE_URL) -> SubmitResult:
        result = queue.submit(parse(url))
        assert not result.duplicate
        return result

    return _submit
