"""分层质量报告存取（R03-T02，契约 §1.3）与审批请求（契约 §1.5）。"""

from __future__ import annotations

import json
import sqlite3

import pytest

from siftark.catalog import init_db
from siftark.contracts import ApprovalStatus
from siftark.service.approvals import (
    create_request,
    decide,
    effective_approval,
    expire,
    list_requests,
    revoke,
)
from siftark.service.quality import get_quality, upsert_quality


@pytest.fixture
def conn(cfg) -> sqlite3.Connection:
    cfg.library_root.mkdir(parents=True, exist_ok=True)
    conn = init_db(cfg.catalog_path)
    yield conn
    conn.close()


@pytest.fixture
def seeded(seed) -> str:
    seed(
        resource_id="RID-QA-1",
        capture_id="CID-QA-1",
        paragraphs=["正文"],
    )
    return "CID-QA-1"


class TestQuality:
    def test_roundtrip_and_missing_row(self, conn, seeded):
        assert get_quality(conn, seeded) is None  # 无行=未评估
        conn.execute("BEGIN")
        report = upsert_quality(
            conn,
            seeded,
            fetch="ok",
            extract="partial",
            index_status="pending",
            summary_status="unknown",
            sections_found=[{"section": "对比表", "obtained": False}],
            missing_detail=[{"aspect": "动态表格", "reason": "仅表头", "next_action": "渲染补取"}],
            method="quality-v1",
        )
        conn.commit()
        assert report.extract == "partial" and report.confidence == "scoped"
        fresh = get_quality(conn, seeded)
        assert fresh is not None
        assert json.loads(fresh.missing_detail)[0]["aspect"] == "动态表格"
        assert json.loads(fresh.sections_found)[0]["obtained"] is False

        # 覆盖重评估幂等（INSERT OR REPLACE 整体替换）
        conn.execute("BEGIN")
        upsert_quality(
            conn, seeded,
            fetch="ok", extract="ok", index_status="ok", summary_status="ok",
            method="quality-v2",
        )
        conn.commit()
        updated = get_quality(conn, seeded)
        assert updated is not None
        assert updated.extract == "ok" and updated.sections_found is None

    def test_closed_set_validation(self, conn, seeded):
        with pytest.raises(ValueError, match="封闭集"):
            upsert_quality(conn, seeded, fetch="fine", extract="ok",
                           index_status="ok", summary_status="ok")
        with pytest.raises(ValueError, match="封闭集"):
            upsert_quality(conn, seeded, fetch="ok", extract="ok",
                           index_status="later", summary_status="ok")
        with pytest.raises(ValueError, match="confidence"):
            upsert_quality(conn, seeded, fetch="ok", extract="ok",
                           index_status="ok", summary_status="ok",
                           confidence="99%")


class TestApprovals:
    def test_create_idempotent_and_scope_validation(self, conn, seeded):
        conn.execute("BEGIN")
        first = create_request(conn, "RID-QA-1", ["asr", "vision"], "mcp")
        conn.commit()
        conn.execute("BEGIN")
        dup = create_request(conn, "RID-QA-1", ["vision", "asr"], "mcp")  # 集合等价
        conn.commit()
        assert dup.request_id == first.request_id  # 幂等
        assert first.status == "pending" and first.requested_by == "mcp"

        with pytest.raises(ValueError, match="未知值"):
            create_request(conn, "RID-QA-1", ["asr", "rm-rf"], "mcp")
        with pytest.raises(ValueError, match="封闭集"):
            create_request(conn, "RID-QA-1", ["asr"], "agent")  # 只有 mcp|cli|ui

    def test_decide_revoke_expire_transitions(self, conn, seeded):
        conn.execute("BEGIN")
        req = create_request(conn, "RID-QA-1", ["vision"], "mcp")
        conn.commit()
        conn.execute("BEGIN")
        approved = decide(conn, req.request_id, "approved", decided_by="user-cli")
        conn.commit()
        assert approved.status == "approved" and approved.decided_by == "user-cli"
        assert effective_approval(conn, "RID-QA-1", "vision").request_id == req.request_id
        assert effective_approval(conn, "RID-QA-1", "asr") is None  # scope 不扩散

        # 撤销后不再有效（V23：失效后不能继续新调用）
        conn.execute("BEGIN")
        revoked = revoke(conn, req.request_id, decided_by="user-cli")
        conn.commit()
        assert revoked.status == "revoked"
        assert effective_approval(conn, "RID-QA-1", "vision") is None

        # 终态不可再流转
        with pytest.raises(ValueError, match="不允许流转"):
            decide(conn, req.request_id, "approved", decided_by="user-cli")

    def test_deny_is_terminal_and_scope_subset(self, conn, seeded):
        conn.execute("BEGIN")
        req = create_request(conn, "RID-QA-1", ["cloud_processing"], "ui")
        conn.commit()
        conn.execute("BEGIN")
        denied = decide(conn, req.request_id, "denied", decided_by="user")
        conn.commit()
        assert denied.status == "denied"
        assert effective_approval(conn, "RID-QA-1", "cloud_processing") is None
        with pytest.raises(ValueError, match="不允许流转"):
            expire(conn, req.request_id)

    def test_list_requests_filter(self, conn, seeded):
        conn.execute("BEGIN")
        a = create_request(conn, "RID-QA-1", ["asr"], "mcp")
        b = create_request(conn, "RID-QA-1", ["vision"], "cli")
        conn.commit()
        assert {r.request_id for r in list_requests(conn, resource_id="RID-QA-1")} == {
            a.request_id, b.request_id,
        }
        assert all(
            r.status == "pending" for r in list_requests(conn, status="pending")
        )
        # scopes JSON 序列化稳定（排序去重）
        assert json.loads(b.scopes) == ["vision"]
        assert ApprovalStatus.value_of("pending") is ApprovalStatus.PENDING
