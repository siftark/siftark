"""tests/jobs 公用夹具：全部离线，tmp_path 临时库 + 默认 policy（P1-T5）。"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import pytest

from siftark.catalog import init_db
from siftark.identity.types import CanonicalIdentity, UrlIdentity
from siftark.jobs.queue import JobQueue
from siftark.policy import PolicyEngine, load_policy
from siftark.policy.default import DEFAULT_POLICY_DICT


@pytest.fixture
def conn(tmp_path: Path):
    """已建到最新版本的 catalog 连接（用后关闭，不触碰真实库根）。"""
    c = init_db(tmp_path / "catalog.sqlite")
    yield c
    c.close()


@pytest.fixture
def policy_engine(tmp_path: Path) -> PolicyEngine:
    """默认 policy.json（§3.4 原文）构造的 PolicyEngine。"""
    policy_path = tmp_path / "policy.json"
    policy_path.write_text(
        json.dumps(DEFAULT_POLICY_DICT, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return PolicyEngine(load_policy(policy_path))


@pytest.fixture
def queue(conn, policy_engine) -> JobQueue:
    return JobQueue(conn, policy_engine)


@pytest.fixture
def make_identity() -> Callable[..., UrlIdentity]:
    """构造 UrlIdentity 的工厂（默认 OSS YouTube）。"""

    def _make(
        platform: str = "youtube",
        native_id: str = "dQw4w9WgXcQ",
        part_id: str | None = None,
    ) -> UrlIdentity:
        url = f"https://www.youtube.com/watch?v={native_id}"
        if part_id is not None:
            url = f"{url}&index={part_id}"
        return UrlIdentity(
            submitted_url=url,
            resolved_page_url=None,
            identity=CanonicalIdentity(platform=platform, native_id=native_id, part_id=part_id),
        )

    return _make
