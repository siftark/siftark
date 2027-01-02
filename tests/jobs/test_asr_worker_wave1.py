"""Offline unit tests for Wave-1 AsrWorker, DesktopAsrLoop, and StageWorker fixes."""

from __future__ import annotations

import json
import threading
from pathlib import Path

from siftark.jobs import JobState, new_ulid
from siftark.jobs.asr_worker import AsrWorker, DesktopAsrLoop, _finalize_recovered_asr_tx
from siftark.jobs.worker import StageWorker
from siftark.policy.default import DEFAULT_POLICY_DICT
from siftark.service import ClipService, LibraryConfig


def test_asr_worker_idle_run_once_executes_zero_write_locks(tmp_path: Path) -> None:
    cfg = LibraryConfig(library_root=tmp_path / "idle_asr")
    svc = ClipService(cfg)
    worker = AsrWorker(svc)

    # Track any write-connection acquisition during idle polls.
    orig_catalog_conn = svc.catalog_connection
    write_conn_calls = 0

    def _spy_catalog_conn():
        nonlocal write_conn_calls
        write_conn_calls += 1
        return orig_catalog_conn()

    svc.catalog_connection = _spy_catalog_conn  # type: ignore[method-assign]
    assert worker.run_once() is None
    assert worker.run_once() is None
    assert worker.run_once() is None
    assert write_conn_calls == 0

    # Once a queued ASR job arrives, data_version changes and worker wakes to claim it.
    svc.catalog_connection = orig_catalog_conn  # type: ignore[method-assign]
    jid = new_ulid()
    with svc.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO resources(resource_id, platform, native_id, content_type) "
            "VALUES ('r1', 'youtube', 'dQw4w9WgXcQ', 'video')"
        )
        conn.execute(
            "INSERT INTO jobs(job_id, resource_id, kind, state, permissions) "
            "VALUES (?, 'r1', 'asr', 'queued', '{\"asr\":true,\"vision\":false,"
            "\"cloud_processing\":false}')",
            (jid,),
        )
        conn.commit()
    res = worker.run_once()
    # Claimed (and failed cleanly due to missing capture-scoped grant)
    assert res is not None and res["job_id"] == jid


def test_asr_worker_recovered_job_enqueues_summary_for_local_llm(tmp_path: Path) -> None:
    cfg = LibraryConfig(library_root=tmp_path / "rec_local_llm")
    cfg.policy_path.parent.mkdir(parents=True, exist_ok=True)
    local_llm_policy = json.loads(json.dumps(DEFAULT_POLICY_DICT))
    local_llm_policy["llm"] = {
        "provider": "openai",
        "base_url": "http://127.0.0.1:8000/v1",
        "model": "local-qwen",
        "key_ref": "",
        "allow_local_http": True,
    }
    cfg.policy_path.write_text(json.dumps(local_llm_policy, ensure_ascii=False), encoding="utf-8")
    svc = ClipService(cfg)
    with svc.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO resources(resource_id, platform, native_id, content_type) "
            "VALUES ('r1', 'youtube', 'vid1', 'video'), ('r2', 'youtube', 'vid2', 'video')"
        )
        conn.execute(
            "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at, "
            "access_state, coverage_mode, dir) VALUES "
            "('c1', 'r1', 'https://www.youtube.com/watch?v=vid1', "
            "'2026-06-01T00:00:00Z', 'public', 'local_transcript', 'objects/r1/captures/c1'), "
            "('c2', 'r2', 'https://www.youtube.com/watch?v=vid2', "
            "'2026-06-01T00:00:00Z', 'public', 'local_transcript', 'objects/r2/captures/c2')"
        )
        conn.execute(
            "INSERT INTO jobs(job_id, resource_id, capture_id, kind, state, permissions) VALUES "
            "('j1', 'r1', 'c1', 'asr', 'processing', "
            "'{\"asr\":true,\"vision\":false,\"cloud_processing\":false}'), "
            "('j2', 'r2', 'c2', 'asr', 'processing', "
            "'{\"asr\":true,\"vision\":false,\"cloud_processing\":false}')"
        )
        conn.execute(
            "INSERT INTO action_requests(action_id, action_kind, resource_id, capture_id, "
            "execution_job_id, session_id, caller, state) VALUES "
            "('a1', 'transcribe_video', 'r1', 'c1', 'j1', 's1', 'ui', 'running'), "
            "('a2', 'transcribe_video', 'r2', 'c2', 'j2', 's1', 'ui', 'running')"
        )
        conn.execute(
            "INSERT INTO action_grants(grant_id, action_id, grant_type, action_kind, "
            "resource_id, capture_id, destination_mode, endpoint_fingerprint, "
            "policy_revision, decided_by, state) VALUES "
            "('g1', 'a1', 'single_action', 'transcribe_video', 'r1', 'c1', "
            "'local_only', 'fp1', '1', 'ui', 'active'), "
            "('g2', 'a2', 'single_action', 'transcribe_video', 'r2', 'c2', "
            "'local_only', 'fp2', '1', 'ui', 'active')"
        )
        conn.commit()

        # Without policy (legacy bug), local-LLM summary was NOT enqueued.
        changed_no_pol = _finalize_recovered_asr_tx(
            conn,
            job_id="j2",
            action_id="a2",
            resource_id="r2",
            capture_id="c2",
            final_state="completed",
            event_type="recovered_completed",
            detail={"final_state": "completed"},
            allowed_from=("confirmed", "queued", "running"),
            policy=None,
        )
        assert changed_no_pol is True
        assert (
            conn.execute(
                "SELECT 1 FROM jobs WHERE capture_id='c2' AND kind='summarize'"
            ).fetchone()
            is None
        )

        # With policy=svc.policy (fixed), local-LLM summary IS queued!
        changed = _finalize_recovered_asr_tx(
            conn,
            job_id="j1",
            action_id="a1",
            resource_id="r1",
            capture_id="c1",
            final_state="completed",
            event_type="recovered_completed",
            detail={"final_state": "completed"},
            allowed_from=("confirmed", "queued", "running"),
            policy=svc.policy,
        )
        assert changed is True
        sum_job = conn.execute(
            "SELECT kind, state, permissions FROM jobs "
            "WHERE capture_id='c1' AND kind='summarize'"
        ).fetchone()
        assert sum_job is not None
        assert sum_job["state"] == JobState.QUEUED.value
        assert json.loads(sum_job["permissions"]) == {"cloud_processing": False}


def test_asr_worker_policy_reload_syncs_service_engine(tmp_path: Path) -> None:
    cfg = LibraryConfig(library_root=tmp_path / "reload_engine")
    svc = ClipService(cfg)
    assert svc.engine.policy is svc.policy
    assert svc.engine.policy.permissions_default.asr is False

    # Mutate policy.json on disk and run a minimal ASR job to trigger _live_policy().
    updated = json.loads(json.dumps(DEFAULT_POLICY_DICT))
    updated["permissions_default"]["asr"] = True
    cfg.policy_path.write_text(json.dumps(updated, ensure_ascii=False), encoding="utf-8")

    with svc.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO resources(resource_id, platform, native_id, content_type) "
            "VALUES ('r1', 'youtube', 'vid2', 'video')"
        )
        conn.execute(
            "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at, "
            "access_state, adapter, coverage_mode, dir) "
            "VALUES ('c1', 'r1', 'https://www.youtube.com/watch?v=vid2', "
            "'2026-06-01T00:00:00Z', 'public', 'youtube', 'metadata_only', 'd')"
        )
        conn.execute(
            "INSERT INTO jobs(job_id, resource_id, capture_id, kind, state, permissions) "
            "VALUES ('j1', 'r1', 'c1', 'asr', 'queued', "
            "'{\"asr\":true,\"vision\":false,\"cloud_processing\":false}')"
        )
        conn.execute(
            "INSERT INTO action_requests(action_id, action_kind, resource_id, capture_id, "
            "execution_job_id, session_id, caller, state) "
            "VALUES ('a1', 'transcribe_video', 'r1', 'c1', 'j1', 's1', 'ui', 'confirmed')"
        )
        conn.execute(
            "INSERT INTO action_grants(grant_id, action_id, grant_type, action_kind, "
            "resource_id, capture_id, destination_mode, endpoint_fingerprint, "
            "policy_revision, decided_by, state) "
            "VALUES ('g1', 'a1', 'single_action', 'transcribe_video', 'r1', 'c1', "
            "'local_only', 'wrong-fp-to-stop-early', '1', 'ui', 'active')"
        )
        conn.commit()

    worker = AsrWorker(svc)
    res = worker.run_once()
    assert res is not None and res["state"] == "cancelled"
    assert svc.policy.permissions_default.asr is True
    assert svc.engine.policy is svc.policy
    assert svc.engine.policy.permissions_default.asr is True


def test_desktop_asr_loop_pause_and_drain(tmp_path: Path) -> None:
    cfg = LibraryConfig(library_root=tmp_path / "asr_drain")
    svc = ClipService(cfg)
    loop = DesktopAsrLoop(svc, poll_interval=0.05)

    entered = threading.Event()
    release = threading.Event()

    def _slow_run_once():
        entered.set()
        release.wait(2.0)
        return None

    loop.start()
    try:
        loop.worker.run_once = _slow_run_once  # type: ignore[method-assign]
        loop.kick()
        assert entered.wait(2.0)
        assert loop.pause_and_drain(0.05) is False
        assert loop.paused() is True
        release.set()
        assert loop.pause_and_drain(2.0) is True
        assert loop.busy() is False
        loop.resume()
        assert loop.paused() is False
    finally:
        release.set()
        loop.stop()


def test_stage_worker_can_skip_duplicate_acquisition_recovery(
    tmp_path: Path, monkeypatch
) -> None:
    cfg = LibraryConfig(library_root=tmp_path / "stage_skip")
    svc = ClipService(cfg)
    calls: list[int] = []
    monkeypatch.setattr(
        "siftark.agent.acquisition.recover_acquisition_checks",
        lambda _s, _c: calls.append(1) or 0,
    )
    w_skip = StageWorker(svc, kinds=("index",), recover_acquisitions=False)
    w_skip.run_once()
    assert calls == []

    w_default = StageWorker(svc, kinds=("summarize",))
    w_default.run_once()
    assert len(calls) == 1
