"""Regression tests for jobs queue, leasing, approvals, stages, indexing, and actions."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from siftark.catalog import init_db
from siftark.identity import parse as parse_identity
from siftark.jobs import JobQueue, JobState
from siftark.jobs.worker import StageWorker
from siftark.policy import PolicyEngine
from siftark.policy.engine import LlmConfig
from siftark.service import ClipService, LibraryConfig, approvals, stages
from siftark.service.actions import _running_job
from siftark.service.indexing import index_capture_vector


def _default_policy(tmp_path: Path):
    svc = ClipService(LibraryConfig(tmp_path / "pol_lib"))
    return svc.policy


def test_queue_recover_skips_live_leased_job_and_claim_avoids_starvation(tmp_path: Path) -> None:
    conn = init_db(tmp_path / "q.sqlite")
    queue = JobQueue(conn, PolicyEngine(_default_policy(tmp_path)))
    try:
        live = queue.submit(parse_identity("https://example.com/live"))
        queue.transition(live.job_id, JobState.PROBING)
        queue.hold(live.job_id, "live-owner:1", lease_seconds=3600)

        stale = queue.submit(parse_identity("https://example.com/stale"))
        queue.transition(stale.job_id, JobState.PROBING)

        recovered = queue.recover()
        assert [r.job_id for r in recovered] == [stale.job_id]
        assert queue.get(live.job_id).state is JobState.PROBING
        queue.cancel(stale.job_id)

        # 20 leased older queued jobs must not starve job #21
        for i in range(20):
            res = queue.submit(parse_identity(f"https://example.com/leased-{i}"))
            queue.hold(res.job_id, f"other-{i}", lease_seconds=3600)
        free = queue.submit(parse_identity("https://example.com/free-21"))
        claimed = queue.claim("capture", "worker-x", lease_seconds=60)
        assert claimed is not None and claimed.job_id == free.job_id
    finally:
        conn.close()


def test_approvals_dedup_past_20_reject_non_human_and_cli_resolves_mcp_pending(
    tmp_path: Path,
) -> None:
    svc = ClipService(LibraryConfig(tmp_path / "lib"))
    with svc.catalog_connection() as conn:
        for i in range(21):
            conn.execute(
                "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type) "
                "VALUES (?, 'youtube', ?, NULL, 'video')",
                (f"res-{i:02d}", f"vid-{i:02d}"),
            )
            approvals.create_request(
                conn,
                f"res-{i:02d}",
                ["asr"],
                "mcp",
                capture_id=f"cap-{i:02d}",
            )
        conn.commit()
        dup = approvals.create_request(conn, "res-00", ["asr"], "mcp", capture_id="cap-00")
        assert dup.status == "pending"
        count = conn.execute(
            "SELECT COUNT(*) FROM approval_requests WHERE resource_id='res-00' AND status='pending'"
        ).fetchone()[0]
        assert count == 1

        for bad in ("mcp", "agent", "system", ""):
            with pytest.raises(ValueError, match="人类裁决者"):
                approvals.decide(conn, dup.request_id, "approved", decided_by=bad)

        # CLI approve resolves existing MCP pending request on same target capture
        conn.execute(
            "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at, "
            "access_state, coverage_mode, dir) "
            "VALUES ('cap-00', 'res-00', 'https://youtube.com/watch?v=vid-00', "
            "'2026-10-01T00:00:00Z', 'public', 'metadata_only', '')"
        )
        conn.execute(
            "INSERT INTO jobs (job_id, resource_id, capture_id, kind, state, permissions) "
            "VALUES ('job-00', 'res-00', 'cap-00', 'capture', 'awaiting_deep_read', '{}')"
        )
        conn.commit()

    svc.approve("res-00", ["asr"], channel="cli", capture_id="cap-00")
    with svc.catalog_connection() as conn:
        rows = approvals.list_requests(conn, resource_id="res-00")
        assert len(rows) == 1
        assert rows[0].status == "approved"
        assert rows[0].decided_by == "cli"


def test_running_job_ignores_stale_older_processing_after_newer_completed(tmp_path: Path) -> None:
    conn = init_db(tmp_path / "act.sqlite")
    queue = JobQueue(conn, PolicyEngine(_default_policy(tmp_path)))
    try:
        j1 = queue.submit(parse_identity("https://example.com/a"))
        queue.transition(j1.job_id, JobState.PROBING)
        queue.transition(j1.job_id, JobState.METADATA_SAVED)
        queue.transition(j1.job_id, JobState.CONTENT_SAVED)
        queue.transition(j1.job_id, JobState.PROCESSING)

        j2_id = queue.new_job(j1.resource_id)
        queue.transition(j2_id, JobState.PROBING)
        queue.transition(j2_id, JobState.METADATA_SAVED)
        queue.transition(j2_id, JobState.CONTENT_SAVED)
        queue.transition(j2_id, JobState.COMPLETED)

        assert _running_job(queue.get_by_resource(j1.resource_id)) is None
    finally:
        conn.close()


def test_run_due_stages_claims_atomically_and_worker_fences_owner(tmp_path: Path) -> None:
    svc = ClipService(LibraryConfig(tmp_path / "lib"))
    with svc.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type) "
            "VALUES ('r1', 'web', 'https://example.com/1', NULL, 'article')"
        )
        conn.execute(
            "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at, "
            "access_state, coverage_mode, dir) "
            "VALUES ('c1', 'r1', 'https://example.com/1', '2026-10-01T00:00:00Z', "
            "'public', 'full_text', '')"
        )
        conn.execute(
            "INSERT INTO jobs (job_id, resource_id, capture_id, kind, state, permissions, "
            "owner, lease_expires_at) "
            "VALUES ('j1', 'r1', 'c1', 'summarize', 'queued', '{}', 'other-worker', "
            "'2099-01-01T00:00:00.000Z')"
        )
        conn.commit()

    assert stages.run_due_stages(svc) == []
    worker = StageWorker(svc, owner="lost-worker")
    assert worker._finish_stage("j1", JobState.COMPLETED, None) == "superseded"


def test_index_prefers_queued_over_retryable_failure(tmp_path: Path) -> None:
    conn = init_db(tmp_path / "idx.sqlite")
    try:
        conn.execute(
            "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type) "
            "VALUES ('r1', 'web', 'https://example.com/1', NULL, 'article')"
        )
        conn.execute(
            "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at, "
            "access_state, coverage_mode, dir) "
            "VALUES ('c1', 'r1', 'https://example.com/1', '2026-10-01T00:00:00Z', "
            "'public', 'full_text', '')"
        )
        conn.execute(
            "INSERT INTO documents (doc_id, capture_id, ord, text) VALUES ('d1', 'c1', 0, 'hello')"
        )
        conn.execute(
            "INSERT INTO jobs (job_id, resource_id, capture_id, kind, state, permissions, "
            "created_at) VALUES ('j1', 'r1', 'c1', 'index', 'retryable_failure', '{}', "
            "'2026-10-01T00:00:00.000Z')"
        )
        conn.execute(
            "INSERT INTO jobs (job_id, resource_id, capture_id, kind, state, permissions, "
            "created_at) VALUES ('j2', 'r1', 'c1', 'index', 'queued', '{}', "
            "'2026-10-01T00:01:00.000Z')"
        )
        conn.commit()
        res = index_capture_vector(conn, "c1")
        assert res.job_id == "j2"
        assert res.state == "queued"
    finally:
        conn.close()


def test_import_manual_file_failure_cancels_probing_job(tmp_path: Path, monkeypatch) -> None:
    svc = ClipService(LibraryConfig(tmp_path / "lib"))
    src = tmp_path / "doc.md"
    src.write_text("# Title\n\nBody text.", encoding="utf-8")

    def _boom(*_args, **_kwargs):
        raise sqlite3.OperationalError("simulated db fail")

    monkeypatch.setattr("siftark.service.local_files.write_blocks", _boom)
    with pytest.raises(sqlite3.OperationalError, match="simulated db fail"):
        svc.import_manual_file(src, "https://example.com/fail-import")

    with svc.catalog_connection() as conn:
        row = conn.execute(
            "SELECT state, resource_id FROM jobs ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
        assert row["state"] == "cancelled"
        manifest = tmp_path / "lib" / "objects" / row["resource_id"] / "manifest.json"
        assert not manifest.exists()


def test_local_loopback_llm_exempt_from_cloud_processing_gate(tmp_path: Path) -> None:
    import dataclasses

    pol = _default_policy(tmp_path)
    local_pol = dataclasses.replace(
        pol,
        permissions_default=dataclasses.replace(pol.permissions_default, cloud_processing=False),
        llm=LlmConfig(
            provider="openai_compatible",
            base_url="http://127.0.0.1:11434/v1",
            model="qwen3:8b",
            key_ref="",
            allow_local_http=True,
        ),
    )
    assert ClipService._llm_is_local(local_pol) is True
    # Does not raise cloud_not_allowed
    fake = SimpleNamespace(policy=local_pol, _llm_is_local=ClipService._llm_is_local)
    ClipService._check_agent_cloud_permission(fake)


def test_run_due_stages_skips_fresh_head_renews_lease_and_checks_owner(
    tmp_path: Path, monkeypatch
) -> None:
    """Codex #8 & #9: fresh job doesn't block normal job; lease renews; lost lease superseded."""
    import time

    from siftark.jobs.queue import FRESH_SUMMARY_PREFIX
    from siftark.service.actions import ActionResult, ActionStatus

    svc = ClipService(LibraryConfig(tmp_path / "lib"))
    with svc.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type) "
            "VALUES ('r1', 'web', 'https://example.com/1', NULL, 'article')"
        )
        conn.execute(
            "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at, "
            "access_state, coverage_mode, dir) "
            "VALUES ('c1', 'r1', 'https://example.com/1', '2026-10-01T00:00:00Z', "
            "'public', 'full_text', '')"
        )
        conn.execute(
            "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at, "
            "access_state, coverage_mode, dir) "
            "VALUES ('c2', 'r1', 'https://example.com/2', '2026-10-01T00:01:00Z', "
            "'public', 'full_text', '')"
        )
        conn.execute(
            "INSERT INTO jobs (job_id, resource_id, capture_id, kind, state, permissions, "
            "idempotency_key, created_at) "
            "VALUES ('j_fresh', 'r1', 'c1', 'summarize', 'queued', '{}', ?, "
            "'2026-10-01T00:00:00.000Z')",
            (f"{FRESH_SUMMARY_PREFIX}1",),
        )
        conn.execute(
            "INSERT INTO jobs (job_id, resource_id, capture_id, kind, state, permissions, "
            "created_at) VALUES ('j_norm', 'r1', 'c2', 'summarize', 'queued', '{}', "
            "'2026-10-01T00:01:00.000Z')"
        )
        conn.commit()

    seen_lease: list[str | None] = []

    def _slow_regen(capture_id: str):
        assert capture_id == "c2"
        with svc.catalog_connection() as c:
            before = c.execute(
                "SELECT lease_expires_at FROM jobs WHERE job_id='j_norm'"
            ).fetchone()[0]
        time.sleep(0.25)
        with svc.catalog_connection() as c:
            after = c.execute(
                "SELECT lease_expires_at FROM jobs WHERE job_id='j_norm'"
            ).fetchone()[0]
        seen_lease.extend([before, after])
        return ActionResult(
            ok=True, action_status=ActionStatus.ACCEPTED, next_action="", message=""
        )

    monkeypatch.setattr(svc, "regenerate_summary", _slow_regen)
    events = stages.run_due_stages(svc, lease_seconds=0.15)
    assert [e.job_id for e in events] == ["j_norm"]
    assert events[0].outcome == "completed"
    assert seen_lease[0] is not None and seen_lease[1] > seen_lease[0]
    with svc.catalog_connection() as conn:
        st = dict(
            conn.execute("SELECT job_id, state FROM jobs").fetchall()
        )
    assert st["j_fresh"] == "queued"
    assert st["j_norm"] == "completed"

    # Lost lease before _finish_stage reports superseded instead of completed.
    with svc.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO jobs (job_id, resource_id, capture_id, kind, state, permissions, "
            "created_at) VALUES ('j_steal', 'r1', 'c2', 'summarize', 'queued', '{}', "
            "'2026-10-01T00:02:00.000Z')"
        )
        conn.commit()

    def _stolen_regen(_capture_id: str):
        with svc.catalog_connection() as c:
            c.execute("UPDATE jobs SET owner='other-worker' WHERE job_id='j_steal'")
            c.commit()
        return ActionResult(
            ok=True, action_status=ActionStatus.ACCEPTED, next_action="", message=""
        )

    monkeypatch.setattr(svc, "regenerate_summary", _stolen_regen)
    events2 = stages.run_due_stages(svc, lease_seconds=30.0)
    assert [(e.job_id, e.outcome) for e in events2] == [("j_steal", "superseded")]


def test_worker_force_retranslate_and_https_loopback(tmp_path: Path, monkeypatch) -> None:
    """Codex #10 + HTTPS loopback helper alignment."""
    import dataclasses

    from siftark.service import translation as trans_mod

    pol = _default_policy(tmp_path)
    https_local_pol = dataclasses.replace(
        pol,
        permissions_default=dataclasses.replace(pol.permissions_default, cloud_processing=False),
        llm=LlmConfig(
            provider="openai_compatible",
            base_url="https://127.0.0.1:8443/v1",
            model="qwen3:8b",
            key_ref="",
            allow_local_http=True,
        ),
    )
    assert ClipService._llm_is_local(https_local_pol) is True

    svc = ClipService(LibraryConfig(tmp_path / "lib"))
    svc.policy = https_local_pol
    with svc.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type, title)"
            " VALUES ('r1', 'web', 'https://example.com/en', NULL, 'article', 'English')"
        )
        conn.execute(
            "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at, "
            "access_state, coverage_mode, dir) "
            "VALUES ('c1', 'r1', 'https://example.com/en', '2026-10-01T00:00:00Z', "
            "'public', 'full_text', '')"
        )
        conn.execute(
            "INSERT INTO jobs (job_id, resource_id, capture_id, kind, state, permissions, "
            "idempotency_key, owner, lease_expires_at) "
            "VALUES ('j_tr', 'r1', 'c1', 'translate', 'queued', '{\"force_retranslate\": true}', "
            "'translation:j_tr', 'w1', '2099-01-01T00:00:00.000Z')"
        )
        conn.commit()

    calls: list[dict] = []
    monkeypatch.setattr(
        trans_mod,
        "reading_copy",
        lambda *_a, **_kw: {"ready": True, "needed": True},
    )

    def _fake_generate(_svc, capture_id: str, *, job_id: str, owner: str, force_retranslate=False):
        calls.append(
            {
                "capture_id": capture_id,
                "job_id": job_id,
                "owner": owner,
                "force_retranslate": force_retranslate,
            }
        )
        return "completed"

    monkeypatch.setattr(trans_mod, "generate", _fake_generate)

    worker = StageWorker(svc, owner="w1")
    with svc.catalog_connection() as conn:
        job = JobQueue(conn, svc.engine).get("j_tr")
    assert job is not None
    events = worker._execute_translation(job)
    assert events[0].outcome == "completed"
    assert calls == [
        {"capture_id": "c1", "job_id": "j_tr", "owner": "w1", "force_retranslate": True}
    ]


def test_b5_lost_lease_aborts_billing_and_renew_blocks_terminal_state(
    tmp_path: Path, monkeypatch
) -> None:
    """Codex R2 B5: lost owner/lease stops cost_recorder and renewal fails on terminal state."""
    import threading

    from siftark.jobs.queue import LeaseLostError
    from siftark.service import actions as actions_mod
    from siftark.summarize.llm import DeepSeekLlmProvider

    svc = ClipService(LibraryConfig(tmp_path / "lib"))
    with svc.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type) "
            "VALUES ('r1', 'web', 'https://example.com/b5', NULL, 'article')"
        )
        conn.execute(
            "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at, "
            "access_state, coverage_mode, dir) "
            "VALUES ('c1', 'r1', 'https://example.com/b5', '2026-10-01T00:00:00Z', "
            "'public', 'full_text', '')"
        )
        conn.execute(
            "INSERT INTO jobs (job_id, resource_id, capture_id, kind, state, permissions, "
            "owner, lease_expires_at, cost_calls, cost_budget) "
            "VALUES ('j_b5', 'r1', 'c1', 'summarize', 'queued', '{}', "
            "'owner-a', '2099-01-01T00:00:00.000Z', 0, 5)"
        )
        conn.commit()
        q = JobQueue(conn, svc.engine)
        assert q.renew_lease("j_b5", "owner-a", require_state="queued") is True
        conn.execute("UPDATE jobs SET state='cancelled' WHERE job_id='j_b5'")
        conn.commit()
        assert q.renew_lease("j_b5", "owner-a") is False
        assert q.renew_lease("j_b5", "owner-a", require_state="queued") is False
        conn.execute("UPDATE jobs SET state='queued' WHERE job_id='j_b5'")
        conn.commit()

    def _steal_then_charge(*_args, cost_recorder, **_kwargs):
        with svc.catalog_connection() as steal_conn:
            steal_conn.execute("UPDATE jobs SET owner='owner-b' WHERE job_id='j_b5'")
            steal_conn.commit()
        cost_recorder(1)
        raise AssertionError("cost_recorder should have raised LeaseLostError")

    monkeypatch.setattr(actions_mod, "summarize_resource", _steal_then_charge)
    fake_provider = object.__new__(DeepSeekLlmProvider)
    lease_lost = threading.Event()
    with svc.catalog_connection() as conn:
        with pytest.raises(LeaseLostError):
            actions_mod.regenerate_summary(
                conn,
                library_root=tmp_path / "lib",
                capture_id="c1",
                provider=fake_provider,
                policy=svc.policy,
                claim_job_id="j_b5",
                claim_owner="owner-a",
                lease_lost=lease_lost,
            )
        row = conn.execute("SELECT cost_calls, owner FROM jobs WHERE job_id='j_b5'").fetchone()
    assert lease_lost.is_set() is True
    assert row["cost_calls"] == 0
    assert row["owner"] == "owner-b"


def test_b5_run_due_stages_renewal_failure_emits_superseded(tmp_path: Path, monkeypatch) -> None:
    """Codex R2 B5: failed background lease renewal signals lease_lost and emits superseded."""
    import time

    svc = ClipService(LibraryConfig(tmp_path / "lib"))
    with svc.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type) "
            "VALUES ('r1', 'web', 'https://example.com/b5s', NULL, 'article')"
        )
        conn.execute(
            "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at, "
            "access_state, coverage_mode, dir) "
            "VALUES ('c1', 'r1', 'https://example.com/b5s', '2026-10-01T00:00:00Z', "
            "'public', 'full_text', '')"
        )
        conn.execute(
            "INSERT INTO jobs (job_id, resource_id, capture_id, kind, state, permissions) "
            "VALUES ('j_b5s', 'r1', 'c1', 'summarize', 'queued', '{}')"
        )
        conn.commit()

    def _cancelled_mid_flight(
        _capture_id: str, *, claim_job_id=None, claim_owner=None, lease_lost=None
    ):
        assert claim_job_id == "j_b5s" and claim_owner is not None and lease_lost is not None
        with svc.catalog_connection() as c:
            c.execute("UPDATE jobs SET state='cancelled' WHERE job_id='j_b5s'")
            c.commit()
        time.sleep(0.18)
        assert lease_lost.is_set() is True
        from siftark.service.actions import ActionResult, ActionStatus

        return ActionResult(
            ok=True, action_status=ActionStatus.ACCEPTED, next_action="", message=""
        )

    monkeypatch.setattr(svc, "regenerate_summary", _cancelled_mid_flight)
    events = stages.run_due_stages(svc, lease_seconds=0.15)
    assert [(e.job_id, e.outcome) for e in events] == [("j_b5s", "superseded")]
    with svc.catalog_connection() as conn:
        state = conn.execute("SELECT state FROM jobs WHERE job_id='j_b5s'").fetchone()[0]
    assert state == "cancelled"


def test_b6_live_cloud_gate_binds_to_provider_endpoint_not_latest_policy(tmp_path: Path) -> None:
    """Codex R2 B6: switching service.policy to HTTPS localhost cannot exempt a remote provider."""
    import dataclasses

    from siftark.agent.model import AgentModelError
    from siftark.summarize.llm import DeepSeekLlmProvider

    pol = _default_policy(tmp_path)
    remote_pol = dataclasses.replace(
        pol,
        permissions_default=dataclasses.replace(pol.permissions_default, cloud_processing=True),
        llm=LlmConfig(
            provider="openai",
            base_url="https://api.openai.com/v1",
            model="gpt-4o-mini",
            key_ref="",
            allow_local_http=False,
        ),
    )
    local_https_pol = dataclasses.replace(
        pol,
        permissions_default=dataclasses.replace(pol.permissions_default, cloud_processing=False),
        llm=LlmConfig(
            provider="openai",
            base_url="https://127.0.0.1:8443/v1",
            model="qwen3:8b",
            key_ref="",
            allow_local_http=True,
        ),
    )

    def _stub_provider(provider_policy):
        p = object.__new__(DeepSeekLlmProvider)
        p.policy = provider_policy
        p.endpoint = f"{provider_policy.llm.base_url.rstrip('/')}/chat/completions"
        p._is_local_loopback = bool(
            provider_policy.llm.allow_local_http
            and provider_policy.llm.base_url.startswith("https://127.0.0.1")
        )
        return p

    svc = ClipService(LibraryConfig(tmp_path / "lib"))
    remote_provider = _stub_provider(remote_pol)
    local_provider = _stub_provider(local_https_pol)
    svc.policy = local_https_pol

    with pytest.raises(AgentModelError, match="你已关闭 AI 处理"):
        svc._check_agent_cloud_permission(remote_provider)

    # Bound loopback provider remains allowed.
    svc._check_agent_cloud_permission(local_provider)


def test_b5_closeout_expired_lease_guards_and_worker_lease_fence(
    tmp_path: Path, monkeypatch
) -> None:
    """Close-out B5: expired lease blocks renew/_finish_stage; StageWorker passes lease fence."""
    import time

    svc = ClipService(LibraryConfig(tmp_path / "lib"))
    with svc.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type) "
            "VALUES ('r1', 'web', 'https://example.com/b5c', NULL, 'article')"
        )
        conn.execute(
            "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at, "
            "access_state, coverage_mode, dir) "
            "VALUES ('c1', 'r1', 'https://example.com/b5c', '2026-10-01T00:00:00Z', "
            "'public', 'full_text', '')"
        )
        conn.execute(
            "INSERT INTO jobs (job_id, resource_id, capture_id, kind, state, permissions, "
            "owner, lease_expires_at) "
            "VALUES ('j_exp', 'r1', 'c1', 'summarize', 'queued', '{}', "
            "'stale-owner', '2020-01-01T00:00:00.000Z')"
        )
        conn.commit()
        q = JobQueue(conn, svc.engine)
        assert q.renew_lease("j_exp", "stale-owner") is False
        assert q.renew_lease("j_exp", "stale-owner", require_state="queued") is False
        assert (
            stages._finish_stage(conn, "j_exp", JobState.COMPLETED, None, owner="stale-owner")
            is False
        )
        assert conn.execute("SELECT state FROM jobs WHERE job_id='j_exp'").fetchone()[0] == "queued"

        conn.execute("UPDATE jobs SET owner=NULL, lease_expires_at=NULL WHERE job_id='j_exp'")
        conn.commit()

    seen: dict[str, object] = {}

    def _worker_regen(
        _capture_id: str, *, claim_job_id=None, claim_owner=None, lease_lost=None
    ):
        seen["claim_job_id"] = claim_job_id
        seen["claim_owner"] = claim_owner
        seen["lease_lost"] = lease_lost
        with svc.catalog_connection() as c:
            c.execute(
                "UPDATE jobs SET owner='other-worker', "
                "lease_expires_at='2099-01-01T00:00:00.000Z' WHERE job_id='j_exp'"
            )
            c.commit()
        time.sleep(0.18)
        assert lease_lost is not None and lease_lost.is_set() is True
        from siftark.service.actions import ActionResult, ActionStatus

        return ActionResult(
            ok=True, action_status=ActionStatus.ACCEPTED, next_action="", message=""
        )

    monkeypatch.setattr(svc, "regenerate_summary", _worker_regen)
    worker = StageWorker(svc, kinds=("summarize",), owner="w-closeout", lease_seconds=0.15)
    events = worker.run_once()
    assert seen["claim_job_id"] == "j_exp"
    assert seen["claim_owner"] == "w-closeout"
    assert [(e.job_id, e.outcome) for e in events] == [("j_exp", "superseded")]
    with svc.catalog_connection() as conn:
        row = conn.execute("SELECT state, owner FROM jobs WHERE job_id='j_exp'").fetchone()
    assert (row["state"], row["owner"]) == ("queued", "other-worker")
