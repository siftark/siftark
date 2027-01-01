"""A reason for collecting something must not masquerade as its source text."""

import asyncio
import json
from dataclasses import replace
from functools import partial

import pytest
from PIL import Image

from siftark.agent.runtime import _BODY_ORIGINS
from siftark.agent.tools import AgentTools
from siftark.application.workspace import Workspace
from siftark.desktop import bridge, study, views
from siftark.jobs.worker import StageWorker
from siftark.search.embeddings import FakeEmbeddingProvider
from siftark.search.hybrid import search_hybrid
from siftark.search.scope import SearchScope
from siftark.search.vecindex import index_documents, open_vec
from siftark.service import ClipService, LibraryConfig, translation
from siftark.service.summary_requests import request_manual_summary
from siftark.summarize.llm import LlmCaps

PRIVATE = "留给自己的绿伞计划"


@pytest.mark.parametrize("kind", ["md", "html", "png", "mp4"])
def test_reasons_and_local_image_layout_are_not_evidence(tmp_path, kind):
    service = ClipService(LibraryConfig(tmp_path / "library"))
    w = Workspace(service)
    try:
        path = tmp_path / f"沿河散步.{kind}"
        if kind == "png":
            Image.new("RGB", (32, 20), "#82b585").save(path)
        elif kind == "mp4":
            path.write_bytes(b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"registration")
        elif kind == "md":
            path.write_text("# 河边的清晨\n\n树影沿着河岸移动。")
        else:
            path.write_text("<article><p>树影沿着河岸移动。</p></article>")
        original = path.read_bytes()
        receipt = bridge.capture(
            w, "https://walk.example/record." + kind, PRIVATE, "page", str(path)
        )
        assert path.read_bytes() == original
        assert "search/read" not in receipt["message"] and "approve_" not in receipt["message"]
        rid = receipt["id"]
        with service.catalog_connection() as db:
            cid = db.execute(
                "SELECT capture_id FROM captures WHERE resource_id=?", (rid,)
            ).fetchone()[0]
            article = views.article(w, rid, cid, None, None)
            assert len(article["notes"]) == 1
            if kind == "md":
                assert article["title"] == "河边的清晨"
            if kind == "png":
                assert article["images"] and not article["docs"] and not article["readable"]
                assert not request_manual_summary(
                    db, service.cfg.library_root, cid, fresh=True
                ).job_id
            if kind in ("mp4", "png"):
                assert PRIVATE in article["title"]
            else:
                assert PRIVATE not in article["title"]
            assert not db.execute(
                "SELECT 1 FROM documents WHERE text LIKE ?", ("%" + PRIVATE + "%",)
            ).fetchone()
            # Reproduce previous versions' catalog layouts without editing real user rows.
            db.execute("UPDATE resources SET title=? WHERE resource_id=?", (PRIVATE, rid))
            if kind == "png":
                db.execute("UPDATE documents SET text=? WHERE capture_id=?", (PRIVATE, cid))
            db.commit()
            before = list(db.execute("SELECT * FROM documents ORDER BY doc_id"))
            scope = SearchScope(origins=tuple(_BODY_ORIGINS), capture_id=cid)
            tools = AgentTools(
                db,
                library_root=service.cfg.library_root,
                policy=service.policy,
                scope=scope,
                resource_id=None,
                web_research=False,
                workdir=tmp_path,
            )
            ctx = asyncio.run(tools.initial_context())
            assert PRIVATE not in str(ctx)
            if kind in ("md", "html"):
                assert "树影" in str(ctx)
            assert PRIVATE not in str(asyncio.run(tools.search_library(PRIVATE)))
            assert PRIVATE not in str(asyncio.run(tools.search_library("树影")))
            open_vec(db)
            embedding = FakeEmbeddingProvider(dim=1024)
            index_documents(db, embedding, capture_id=cid)
            result = search_hybrid(db, PRIVATE, embedder=embedding, scope=scope)
            assert PRIVATE not in str(result.hits)
            assert all(hit.origin == "source" for hit in result.hits)
            if kind == "png":
                assert not result.hits
            assert list(db.execute("SELECT * FROM documents ORDER BY doc_id")) == before
            assert db.execute("SELECT count(*) FROM llm_requests").fetchone()[0] == 0
        found = views.search(w, text=PRIVATE, topic=None, cursor=None)
        assert [entry["origin"] for entry in found["items"]] == ["user_note"]
        assert found["items"][0]["note"] == article["notes"][0]["id"]
    finally:
        w.close()


def test_translation_keeps_local_title_for_integrity_only(tmp_path, monkeypatch):
    service = ClipService(LibraryConfig(tmp_path / "lib"))
    service.policy = replace(
        service.policy,
        permissions_default=replace(service.policy.permissions_default, cloud_processing=True),
    )
    src = tmp_path / "story.md"
    src.write_text(
        "Watch how the shadows move along the river before sunset. "
        "Follow the path until you reach the bridge. Look back at the water."
    )
    rid = service.import_manual_file(src, "https://walk.example/story", note=PRIVATE).resource_id
    with service.catalog_connection() as db:
        cid = db.execute("SELECT capture_id FROM captures WHERE resource_id=?", (rid,)).fetchone()[
            0
        ]
        db.execute("UPDATE resources SET title=? WHERE resource_id=?", (PRIVATE, rid))
        db.commit()
        translation.request(db, service.cfg.library_root, cid)
    inputs = []

    class LocalCopy:
        def complete(self, system, user, **kwargs):
            data = json.loads(user)
            inputs.append(data)
            return json.dumps(
                {
                    k: "日落前观察树影如何沿着河岸移动。沿着小路一直走到桥边，再回头看看水面。"
                    for k in data["待翻译"]
                },
                ensure_ascii=False,
            )

        def caps(self):
            return LlmCaps("fixture", "fixture://local", "test-translation")

    monkeypatch.setattr(
        translation, "generate", partial(translation.generate, provider=LocalCopy())
    )
    assert StageWorker(service, kinds=("translate",)).run_once()[0].outcome == "completed"
    assert inputs and PRIVATE not in str(inputs)
    with service.catalog_connection() as db:
        copy = translation.reading_copy(db, service.cfg.library_root, rid, cid, PRIVATE)
        assert copy["ready"]
        blocks = [{"id": copy["blocks"][0]["doc_id"]}, {"id": "older-extraction"}]
        language = views.reading_language(db, service.cfg.library_root, rid, cid, blocks)
        assert language == (None, None)
        assert all("translated" not in block for block in blocks)
        assert not translation.reading_copy(db, service.cfg.library_root, rid, cid, "unrelated")[
            "ready"
        ]
    requests = len(inputs)
    workspace = Workspace(service)
    try:
        block = copy["blocks"][0]
        note = study.collect_passage(workspace, rid, cid, block["doc_id"])["id"]
        review = study.review(workspace, note)
        assert review["hint"] == block["text"]
        assert PRIVATE not in review["hint"]
        assert "Watch how" in review["card"]["quote"]
        with service.catalog_connection() as db, db:
            db.execute("UPDATE resources SET title='New version' WHERE resource_id=?", (rid,))
        assert study.review(workspace, note)["hint"] is None
        assert len(inputs) == requests
    finally:
        workspace.close()
