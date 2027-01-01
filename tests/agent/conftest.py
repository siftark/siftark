from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from siftark.catalog import init_db
from siftark.policy import Policy
from siftark.policy.default import DEFAULT_POLICY_DICT


@pytest.fixture
def policy() -> Policy:
    return Policy.from_dict(DEFAULT_POLICY_DICT)


@pytest.fixture
def agent_conn(tmp_path: Path):
    conn = init_db(tmp_path / "catalog.sqlite")
    yield conn
    conn.close()


def seed(
    conn: sqlite3.Connection,
    rid: str,
    *,
    title: str = "工具安全视频",
    texts: list[str] | None = None,
    capture: str | None = None,
    captured_at: str = "2026-10-08T00:00:00Z",
    intent: str = "page",
    derivation: str | None = None,
    removed: bool = False,
) -> list[str]:
    cid = capture or rid + "-capture"
    conn.execute(
        "INSERT OR IGNORE INTO resources"
        "(resource_id,platform,native_id,content_type,title,save_intent) "
        "VALUES (?,'web',?,'article',?,?)",
        (rid, rid, title, intent),
    )
    conn.execute(
        "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,access_state,"
        "coverage_mode,coverage_complete,dir) VALUES (?,?,? ,?,'public','full_text',1,'fake')",
        (cid, rid, f"https://example.com/{rid}", captured_at),
    )
    ids = []
    for index, text in enumerate(texts or []):
        did = cid + f"-d{index}"
        conn.execute(
            "INSERT INTO documents(doc_id,capture_id,ord,start_ms,end_ms,text,derivation_id)"
            "VALUES (?,?,?,?,?,?,?)",
            (did, cid, index, index * 1_000, (index + 1) * 1_000, text, derivation),
        )
        ids.append(did)
    if removed:
        conn.execute(
            "INSERT INTO resource_user_state(resource_id,removed_at) VALUES (?,'2026-10-08')",
            (rid,),
        )
    conn.commit()
    return ids
