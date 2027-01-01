"""Regression tests for search, scope, embeddings, process errors, and organizer fixes."""

from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path

import pytest

from siftark.catalog import init_db
from siftark.search import embedder_factory, embeddings
from siftark.search.embedding_process import EmbeddingProcess, EmbeddingWorkerError
from siftark.search.keyword import _snippet_locate, search_keyword
from siftark.search.retrieval import BadCursorError, search_scoped
from siftark.service import organize, reader_nav, topics


def test_search_image_content_shadowing_inactive_tags_mixed_emoji_and_case_snippet(
    tmp_path: Path,
) -> None:
    conn = init_db(tmp_path / "search.sqlite")
    try:
        conn.execute(
            "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type, title)"
            " VALUES ('r1', 'web', 'https://example.com/1', NULL, 'article', 'Doc One')"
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
            "VALUES ('c2', 'r1', 'https://example.com/1', '2026-10-02T00:00:00Z', "
            "'public', 'image_content', '')"
        )
        conn.execute(
            "INSERT INTO documents (doc_id, capture_id, ord, text) "
            "VALUES ('d1', 'c1', 0, 'unique_marker_xyz 🚀 tutorial 微信 "
            + "A" * 100
            + " PythonRocksTarget end')"
        )
        conn.execute(
            "INSERT INTO documents (doc_id, capture_id, ord, text) "
            "VALUES ('d2', 'c2', 0, 'image caption')"
        )
        conn.execute(
            "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type, title)"
            " VALUES ('r2', 'web', 'https://example.com/2', NULL, 'article', 'Doc Two')"
        )
        conn.execute(
            "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at, "
            "access_state, coverage_mode, dir) "
            "VALUES ('c3', 'r2', 'https://example.com/2', '2026-10-01T00:00:00Z', "
            "'public', 'full_text', '')"
        )
        conn.execute(
            "INSERT INTO documents (doc_id, capture_id, ord, text) "
            "VALUES ('d3', 'c3', 0, 'Just a generic English tutorial with no Chinese word.')"
        )
        conn.execute(
            "INSERT INTO user_notes (note_id, resource_id, kind, body, author, status) "
            "VALUES ('n1', 'r1', 'tag', 'secret_pending_tag', 'agent', 'pending')"
        )
        conn.execute(
            "INSERT INTO user_notes (note_id, resource_id, kind, body, author, status) "
            "VALUES ('n2', 'r1', 'tag', 'rejected_old_tag', 'user', 'rejected')"
        )
        conn.execute(
            "INSERT INTO user_notes (note_id, resource_id, kind, body, author, status) "
            "VALUES ('n3', 'r2', 'tag', 'removed_member_tag', 'user', 'active')"
        )
        conn.execute(
            "INSERT INTO topics (topic_id, title) VALUES ('t1', 'Topic 1')"
        )
        conn.execute(
            "INSERT INTO topic_members (topic_id, resource_id) VALUES ('t1', 'r2')"
        )
        conn.commit()
        organize.soft_remove(conn, "r2")

        # CORE-BUG-04: newer image_content capture must not shadow full_text capture
        res_shadow = search_scoped(conn, "unique_marker_xyz")
        assert res_shadow.total == 1

        # CORE-BUG-05: pending/rejected tags & soft-removed topic member tags excluded
        assert search_keyword(conn, "secret_pending_tag").total == 0
        assert search_keyword(conn, "rejected_old_tag").total == 0
        assert topics.list_topics(conn)[0].tags == ()

        # CORE-BUG-06: mixed short CJK + long ASCII must not drop short token
        mixed = search_keyword(conn, "微信 tutorial")
        assert [h.resource_id for h in mixed.hits] == ["r1"]

        # CORE-BUG-20: emoji-only query works
        emoji_res = search_keyword(conn, "🚀")
        assert emoji_res.total == 1

        # CORE-BUG-26: case-insensitive snippet locate
        pos = _snippet_locate("A" * 100 + " PythonRocksTarget", ["pythonrockstarget"])
        assert pos == 101

        # CORE-BUG-27: control separator \x1f rejected in tags
        with pytest.raises(ValueError, match="control separator"):
            organize.add_tag(conn, "r1", "alpha\x1fbeta")

        # CORE-BUG-19: empty query with tampered offset cursor raises BadCursorError
        import base64

        from siftark.search.scope import SearchScope, scope_hash

        bad_cursor = base64.urlsafe_b64encode(
            json.dumps(
                {"v": 1, "scope_hash": scope_hash(SearchScope()), "sort_key": None, "offset": 999}
            ).encode()
        ).decode()
        with pytest.raises(BadCursorError):
            search_scoped(conn, "nonexistent_zzzz", cursor=bad_cursor)

        # CORE-BUG-29: reader_nav redacts full capture_id in error
        long_cid = "0123456789ABCDEFGHJKMNPQRS"
        with pytest.raises(LookupError) as ei:
            reader_nav._locate_anchor(conn, long_cid, "d3", [])
        assert long_cid not in str(ei.value)
    finally:
        conn.close()


def test_embeddings_validation_offline_reset_bundle_and_progress(
    tmp_path: Path, monkeypatch
) -> None:
    # CMCP-BUG-04: reject 0-byte and garbage weights
    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / "model.onnx").write_bytes(b"")
    (bad / "tokenizer.json").write_bytes(b"")
    assert embeddings._cache_has_weights(bad) == (False, 0)

    (bad / "model.onnx").write_bytes(b"NOT AN ONNX MODEL" * 4)
    (bad / "tokenizer.json").write_text("{broken json", encoding="utf-8")
    assert embeddings._cache_has_weights(bad) == (False, 0)

    good = tmp_path / "good"
    good.mkdir()
    # Protobuf wire tag 0x08 (field 1, varint) + >=16 bytes
    (good / "model.onnx").write_bytes(b"\x08\x07" + b"\x12\x02hi" * 8)
    (good / "tokenizer.json").write_text('{"version":"1.0"}', encoding="utf-8")
    ok, size = embeddings._cache_has_weights(good)
    assert ok is True and size > 0

    # CORE-BUG-18: download_embeddings clears HF_HUB_OFFLINE temporarily and emits progress
    seen_env: list[str | None] = []
    events: list[dict] = []
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setattr(
        embeddings.FastembedProvider,
        "_materialize_onnx_links",
        lambda self, models: 0,
    )
    embeddings.download_embeddings(
        cache_dir=good,
        downloader=lambda **_kw: seen_env.append(os.environ.get("HF_HUB_OFFLINE")) or str(good),
        progress_callback=events.append,
    )
    assert seen_env == [None]
    assert os.environ.get("HF_HUB_OFFLINE") == "1"
    assert [e["stage"] for e in events] == ["starting", "downloading", "finalizing", "done"]

    # cancel_event stops before download
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(RuntimeError, match="download_cancelled"):
        embeddings.download_embeddings(cache_dir=good, cancel_event=cancel)

    # CDX-BUG-09: reset_embedder does not close previous instance by default
    closed = []

    class Dummy:
        def close(self):
            closed.append(True)

    monkeypatch.setattr(embedder_factory, "_embedder", Dummy())
    monkeypatch.setattr(embedder_factory, "_attempted", True)
    embedder_factory.reset_embedder()
    assert closed == []

    # CDX-BUG-10: bundled Resources/embeddings lookup
    fake_resources = tmp_path / "Siftark.app" / "Contents" / "Resources"
    fake_exe = fake_resources / "runtime" / "bin" / "python"
    fake_exe.parent.mkdir(parents=True)
    fake_exe.write_text("", encoding="utf-8")
    emb = fake_resources / "embeddings"
    emb.mkdir(parents=True)
    (emb / "model.onnx").write_bytes(b"\x08\x07" + b"\x12\x02hi" * 8)
    (emb / "tokenizer.json").write_text('{"version":"1.0"}', encoding="utf-8")
    monkeypatch.setattr(sys, "executable", str(fake_exe))
    assert embeddings._bundled_embedding_cache_dir() == emb


def test_embedding_process_preserves_safe_error_codes_only(tmp_path: Path) -> None:
    worker = tmp_path / "fake_worker.py"
    worker.write_text(
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    req = json.loads(line)\n"
        "    payload = {'id': req['id'], 'ok': False, 'error': 'weights_changed'}\n"
        "    sys.stdout.write(json.dumps(payload) + '\\n')\n"
        "    sys.stdout.flush()\n",
        encoding="utf-8",
    )
    proc = EmbeddingProcess(
        "m", str(tmp_path), 4, command=[sys.executable, str(worker)], timeout=5.0
    )
    try:
        with pytest.raises(EmbeddingWorkerError, match="weights_changed"):
            proc.request("ping")
    finally:
        proc.close()
