"""Regression test for CDX-BUG-13: unique filenames on fresh regeneration."""

from __future__ import annotations

import json
from pathlib import Path

from siftark.catalog import init_db
from siftark.jobs import new_ulid
from siftark.summarize.artifacts import persist_summary
from siftark.summarize.citations import CitationCheck


def test_fresh_generation_creates_unique_version_file(tmp_path: Path):
    conn = init_db(tmp_path / "catalog.sqlite")
    rid, cid = new_ulid(), new_ulid()
    cap_dir = tmp_path / "objects" / rid / "captures" / cid
    cap_dir.mkdir(parents=True)
    manifest = {
        "schema_version": 1,
        "resource_id": rid,
        "capture_id": cid,
        "submitted_url": "https://example.com/a",
        "resolved_page_url": "https://example.com/a",
        "canonical_identity": {
            "platform": "web",
            "native_id": "https://example.com/a",
            "part_id": None,
        },
        "content_type": "article",
        "access_state": "public",
        "captured_at": "2026-01-01T00:00:00Z",
        "published_at": None,
        "provenance": {"adapter": "web", "adapter_revision": "1", "method": "http"},
        "coverage": {"mode": "full_text", "complete": True, "missing": []},
        "permissions": {"asr": False, "vision": False, "cloud_processing": False},
        "artifacts": [],
        "relations": [],
    }
    (tmp_path / "objects" / rid / "manifest.json").write_text(json.dumps(manifest))
    conn.execute(
        "INSERT INTO resources(resource_id, platform, native_id, content_type) "
        "VALUES(?, 'web', 'https://example.com/a', 'article')",
        (rid,),
    )
    conn.execute(
        "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at, access_state, "
        "adapter, adapter_revision, coverage_mode, coverage_complete, dir) "
        "VALUES(?, ?, 'https://example.com/a', '2026-01-01T00:00:00Z', 'public', 'web', '1', "
        "'full_text', 1, ?)",
        (cid, rid, f"objects/{rid}/captures/{cid}"),
    )
    conn.commit()
    check = CitationCheck(True, 1, 1, (), ())

    first = persist_summary(
        conn, tmp_path, resource_id=rid, capture_id=cid,
        summary_text="initial", model_revision="m1", check=check,
        dropped_points=(), number_warnings=(),
    )
    second = persist_summary(
        conn, tmp_path, resource_id=rid, capture_id=cid,
        summary_text="fresh-1", model_revision="m1", check=check,
        dropped_points=(), number_warnings=(), generation="gen-1",
    )
    third = persist_summary(
        conn, tmp_path, resource_id=rid, capture_id=cid,
        summary_text="fresh-2", model_revision="m1", check=check,
        dropped_points=(), number_warnings=(), generation="gen-2",
    )
    assert first.ok and second.ok and third.ok
    assert len({first.summary_path, second.summary_path, third.summary_path}) == 3
    assert (tmp_path / "objects" / rid / third.summary_path).read_text() == "fresh-2"
    conn.close()
