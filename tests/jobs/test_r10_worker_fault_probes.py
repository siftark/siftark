"""Bounded fault injection for two worker cleanup paths; temporary-library only.

These probes require actual index/job persistence and retain the normal secrets
guard. They use a fake embedder, inject SQLite busy at named cleanup boundaries,
and assert the expected recovery contract instead of accepting a stranded job.
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from siftark.jobs import JobQueue, JobState
from siftark.jobs.ulid import new_ulid
from siftark.jobs.worker import StageWorker
from siftark.search.embeddings import FakeEmbeddingProvider
from siftark.service import ClipService, LibraryConfig, indexing


@pytest.fixture
def index_fixture(tmp_path):
    service = ClipService(LibraryConfig(library_root=tmp_path / "fault-library"))
    resource_id, capture_id, job_id, doc_id = [new_ulid() for _ in range(4)]
    with service.catalog_connection() as conn:
        conn.execute("BEGIN")
        conn.execute(
            "INSERT INTO resources (resource_id, platform, native_id, content_type) "
            "VALUES (?, 'web', ?, 'article')",
            (resource_id, f"https://fault.example.com/{resource_id}"),
        )
        conn.execute(
            "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at, "
            "access_state, adapter, coverage_mode, dir) "
            "VALUES (?, ?, ?, '2026-10-11T00:00:00Z', 'public', 'web', 'full_text', ?)",
            (capture_id, resource_id, f"https://fault.example.com/{resource_id}",
             f"objects/{resource_id}/captures/{capture_id}"),
        )
        conn.execute(
            "INSERT INTO documents (doc_id, capture_id, ord, text, origin) "
            "VALUES (?, ?, 0, '本地离线故障注入正文。', 'source')",
            (doc_id, capture_id),
        )
        conn.execute(
            "INSERT INTO jobs (job_id, resource_id, capture_id, kind, state, permissions) "
            "VALUES (?, ?, ?, 'index', 'queued', '{}')",
            (job_id, resource_id, capture_id),
        )
        conn.commit()
    return service, job_id


def _read_job(service, job_id):
    with service.catalog_connection() as conn:
        return dict(conn.execute(
            "SELECT job_id, state, attempts, owner, last_error FROM jobs WHERE job_id=?",
            (job_id,),
        ).fetchone())


def test_completed_index_notification_survives_release_busy(index_fixture, monkeypatch):
    service, job_id = index_fixture
    collected = []
    worker = StageWorker(service, embedder=FakeEmbeddingProvider(dim=1024), kinds=("index",),
                         owner="release-fault-worker", on_event=collected.append)
    release_calls = 0

    def fail_release(self, claimed_id, owner):
        nonlocal release_calls
        release_calls += 1
        assert claimed_id == job_id and owner == worker.owner
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(JobQueue, "release", fail_release)
    caught = None
    try:
        worker.run_once(limit=1)
    except sqlite3.OperationalError as exc:
        caught = type(exc).__name__
    row = _read_job(service, job_id)
    facts = {"job": row, "release_calls": release_calls, "exception": caught,
             "events": [[event.job_id, event.outcome] for event in collected]}
    print("release_busy_probe=" + json.dumps(facts, sort_keys=True))
    assert row["state"] == "completed" and release_calls == 6
    assert [(event.job_id, event.outcome) for event in collected] == [(job_id, "completed")]


@pytest.mark.parametrize("busy_phase", ["transition", "retry"])
def test_index_failure_busy_is_retried_before_owner_release(
    index_fixture, monkeypatch, busy_phase
):
    service, job_id = index_fixture
    collected = []

    class BrokenEmbedder(FakeEmbeddingProvider):
        def embed_texts(self, texts):
            raise ValueError("injected offline embedding failure")

    real_job_transition = indexing._job_transition

    def index_failure_transition(conn, changed_id, target, *, error_category=None):
        if target is JobState.RETRYABLE_FAILURE:
            raise sqlite3.OperationalError("database is locked")
        return real_job_transition(conn, changed_id, target, error_category=error_category)

    monkeypatch.setattr(indexing, "_job_transition", index_failure_transition)
    real_queue_transition = JobQueue.transition
    real_queue_retry = JobQueue.retry
    recovery_calls = 0
    retry_calls = 0

    def recover_with_one_busy(self, changed_id, target, *, error_category=None):
        nonlocal recovery_calls
        if changed_id == job_id and target is JobState.RETRYABLE_FAILURE:
            recovery_calls += 1
            if busy_phase == "transition" and recovery_calls == 1:
                raise sqlite3.OperationalError("database is locked")
        return real_queue_transition(self, changed_id, target, error_category=error_category)

    def retry_with_one_busy(self, changed_id):
        nonlocal retry_calls
        assert changed_id == job_id
        retry_calls += 1
        if busy_phase == "retry" and retry_calls == 1:
            raise sqlite3.OperationalError("database is locked")
        return real_queue_retry(self, changed_id)

    monkeypatch.setattr(JobQueue, "transition", recover_with_one_busy)
    monkeypatch.setattr(JobQueue, "retry", retry_with_one_busy)
    worker = StageWorker(service, embedder=BrokenEmbedder(dim=1024), kinds=("index",),
                         owner="failure-fault-worker", on_event=collected.append)
    worker.run_once(limit=1)
    row = _read_job(service, job_id)
    facts = {"job": row, "recovery_calls": recovery_calls, "retry_calls": retry_calls,
             "busy_phase": busy_phase,
             "events": [[event.job_id, event.outcome, event.detail] for event in collected]}
    print("recovery_busy_probe=" + json.dumps(facts, sort_keys=True))
    assert row["state"] == "queued" and row["attempts"] == 1 and row["owner"] is None
    assert recovery_calls == (2 if busy_phase == "transition" else 1)
    assert retry_calls == (2 if busy_phase == "retry" else 1)
    assert [(event.job_id, event.outcome, event.detail) for event in collected] == [
        (job_id, "failed", "requeued")
    ]


def test_index_failure_busy_exhaustion_retains_claim(index_fixture, monkeypatch):
    service, job_id = index_fixture
    collected = []
    embedding_calls = 0
    recovery_calls = 0

    class BrokenEmbedder(FakeEmbeddingProvider):
        def embed_texts(self, texts):
            nonlocal embedding_calls
            embedding_calls += 1
            raise ValueError("injected offline embedding failure")

    real_job_transition = indexing._job_transition

    def index_failure_transition(conn, changed_id, target, *, error_category=None):
        if target is JobState.RETRYABLE_FAILURE:
            raise sqlite3.OperationalError("database is locked")
        return real_job_transition(conn, changed_id, target, error_category=error_category)

    real_queue_transition = JobQueue.transition

    def recovery_always_busy(self, changed_id, target, *, error_category=None):
        nonlocal recovery_calls
        if changed_id == job_id and target is JobState.RETRYABLE_FAILURE:
            recovery_calls += 1
            raise sqlite3.OperationalError("database is locked")
        return real_queue_transition(self, changed_id, target, error_category=error_category)

    monkeypatch.setattr(indexing, "_job_transition", index_failure_transition)
    monkeypatch.setattr(JobQueue, "transition", recovery_always_busy)
    worker = StageWorker(service, embedder=BrokenEmbedder(dim=1024), kinds=("index",),
                         owner="exhausted-fault-worker", on_event=collected.append)
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        worker.run_once(limit=1)
    row = _read_job(service, job_id)
    assert row["state"] == "processing" and row["attempts"] == 0
    assert row["owner"] == worker.owner
    assert recovery_calls == 6 and embedding_calls == 1
    assert collected == []


@pytest.mark.parametrize(
    ("race_phase", "terminal_state", "attempts", "outcome"),
    [
        ("transition", JobState.CANCELLED, 0, "cancelled"),
        ("transition", JobState.COMPLETED, 0, "completed"),
        ("transition", JobState.UNAVAILABLE, 0, "failed"),
        ("retry", JobState.CANCELLED, 1, "cancelled"),
        ("retry", JobState.UNAVAILABLE, 1, "failed"),
    ],
)
def test_index_failure_recovery_preserves_concurrent_terminal(
    index_fixture, monkeypatch, race_phase, terminal_state, attempts, outcome
):
    service, job_id = index_fixture
    collected = []
    race_calls = 0

    class BrokenEmbedder(FakeEmbeddingProvider):
        def embed_texts(self, texts):
            raise ValueError("injected offline embedding failure")

    real_job_transition = indexing._job_transition
    real_queue_transition = JobQueue.transition
    real_queue_retry = JobQueue.retry

    def index_failure_transition(conn, changed_id, target, *, error_category=None):
        if target is JobState.RETRYABLE_FAILURE:
            raise sqlite3.OperationalError("database is locked")
        return real_job_transition(conn, changed_id, target, error_category=error_category)

    def land_terminal(queue):
        nonlocal race_calls
        race_calls += 1
        if terminal_state is JobState.CANCELLED:
            queue.cancel(job_id)
        else:
            real_queue_transition(
                queue, job_id, terminal_state,
                error_category="internal_error" if terminal_state is JobState.UNAVAILABLE else None,
            )

    def recovery_race(self, changed_id, target, *, error_category=None):
        if (
            changed_id == job_id and target is JobState.RETRYABLE_FAILURE
            and race_phase == "transition"
        ):
            land_terminal(self)
        return real_queue_transition(self, changed_id, target, error_category=error_category)

    def retry_race(self, changed_id):
        assert changed_id == job_id
        if race_phase == "retry":
            land_terminal(self)
        return real_queue_retry(self, changed_id)

    monkeypatch.setattr(indexing, "_job_transition", index_failure_transition)
    monkeypatch.setattr(JobQueue, "transition", recovery_race)
    monkeypatch.setattr(JobQueue, "retry", retry_race)
    worker = StageWorker(service, embedder=BrokenEmbedder(dim=1024), kinds=("index",),
                         owner="terminal-fault-worker", on_event=collected.append)
    worker.run_once(limit=1)
    row = _read_job(service, job_id)
    assert row["state"] == terminal_state.value and row["attempts"] == attempts
    assert row["owner"] is None and race_calls == 1
    assert [(event.job_id, event.outcome, event.detail) for event in collected] == [
        (job_id, outcome, None if outcome == "completed" else terminal_state.value)
    ]


def test_quit_while_embedding_releases_unfinished_work_and_allows_pinning(index_fixture):
    import threading

    from siftark.application.workspace import Workspace
    from siftark.desktop.bridge import mark
    from siftark.service import organize

    service, job_id = index_fixture
    started, closed = threading.Event(), threading.Event()

    class Interrupted(FakeEmbeddingProvider):
        def embed_texts(self, texts):
            started.set()
            assert closed.wait(7), "quit must signal inference before waiting for the runner"
            raise RuntimeError("embedding_closed")

        def close(self):
            closed.set()

    service.embedder = Interrupted(dim=1024)
    workspace = Workspace(service)
    with service.catalog_connection() as conn:
        rid = conn.execute("SELECT resource_id FROM resources").fetchone()[0]
    workspace.start()
    try:
        assert started.wait(5)
        assert _read_job(service, job_id)["state"] == "processing"
        assert mark(workspace, rid, "pin", True)["id"] == rid
    finally:
        workspace.close()
    row = _read_job(service, job_id)
    assert (row["state"], row["attempts"], row["owner"], row["last_error"]) == (
        "queued", 0, None, None,
    )
    with service.catalog_connection() as conn:
        assert organize.get_user_state(conn, rid).pinned
    resumed = StageWorker(service, embedder=FakeEmbeddingProvider(dim=1024), kinds=("index",))
    assert [event.outcome for event in resumed.run_once()] == ["completed"]
    assert _read_job(service, job_id)["attempts"] == 0


@pytest.mark.parametrize("race", ["new_source", "cancelled", "new_lease"])
def test_inference_does_not_publish_a_stale_or_unowned_batch(index_fixture, race):
    from siftark.search.vecindex import open_vec

    service, job_id = index_fixture

    class Mutating(FakeEmbeddingProvider):
        def embed_texts(self, texts):
            with service.catalog_connection() as db, db:
                db.execute("PRAGMA busy_timeout=150")
                if race == "new_source":
                    db.execute("UPDATE documents SET text='补全后的正文。'")
                elif race == "cancelled":
                    JobQueue(db, service.engine).cancel(job_id)
                else:
                    db.execute("UPDATE jobs SET owner='new-worker' WHERE job_id=?", (job_id,))
            return super().embed_texts(texts)

    worker = StageWorker(service, embedder=Mutating(dim=1024), kinds=("index",))
    event = worker.run_once(limit=1)[0]
    job = _read_job(service, job_id)
    assert job["attempts"] == 0
    assert event.outcome == ("cancelled" if race == "cancelled" else "superseded")
    with service.catalog_connection() as conn:
        assert open_vec(conn).execute("SELECT COUNT(*) FROM vec_docs").fetchone()[0] == 0
    if race == "new_source":
        assert job["state"] == "queued" and job["owner"] is None
        worker.embedder = FakeEmbeddingProvider(dim=1024)
        assert worker.run_once(limit=1)[0].outcome == "completed"
    elif race == "cancelled":
        assert job["state"] == "cancelled" and job["owner"] is None
    else:
        assert job["state"] == "processing" and job["owner"] == "new-worker"


def test_empty_current_source_closes_only_its_own_leased_index(index_fixture):
    service, job_id = index_fixture
    with service.catalog_connection() as db, db:
        db.execute("DELETE FROM documents")
    worker = StageWorker(service, embedder=FakeEmbeddingProvider(dim=1024), kinds=("index",))
    assert [event.outcome for event in worker.run_once()] == ["cancelled"]
    assert worker.run_once() == []
    row = _read_job(service, job_id)
    assert row["state"] == "cancelled" and row["owner"] is None and row["attempts"] == 0
