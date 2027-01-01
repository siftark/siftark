"""R03-T21：ExportScope 三形态 + 有界解析（资源上限/未知 id/专题注入）。"""

from __future__ import annotations

import pytest

from siftark.export import MAX_EXPORT_RESOURCES, ExportScope


class TestScopeForms:
    def test_resource_form(self, conn, library):
        resolved = ExportScope(resource_ids=[library.article]).resolve(conn)
        assert resolved.kind == "resources"
        assert resolved.resource_ids == (library.article,)
        assert resolved.explicit_captures == {}
        assert resolved.unknown == ()
        assert "共 1 个资源" in resolved.description

    def test_capture_form_sets_explicit(self, conn, library):
        resolved = ExportScope(capture_ids=[library.video_capture]).resolve(conn)
        assert resolved.kind == "captures"
        assert resolved.resource_ids == (library.video,)
        assert resolved.explicit_captures == {library.video: library.video_capture}

    def test_union_merges_resource_and_capture(self, conn, library):
        resolved = ExportScope(
            resource_ids=[library.article], capture_ids=[library.video_capture]
        ).resolve(conn)
        assert resolved.kind == "resources"  # 多形态并存归并进 resources
        assert resolved.resource_ids == (library.article, library.video)
        assert resolved.explicit_captures == {library.video: library.video_capture}

    def test_duplicate_ids_deduped_in_order(self, conn, library):
        resolved = ExportScope(
            resource_ids=[library.article, library.article, " res_video "]
        ).resolve(conn)
        assert resolved.resource_ids == (library.article, library.video)

    def test_topic_form_with_resolver(self, conn, library):
        resolved = ExportScope(
            topic_id="topic-1", topic_resolver=lambda _t: (library.article, library.video)
        ).resolve(conn)
        assert resolved.kind == "topic"
        assert resolved.resource_ids == (library.article, library.video)

    def test_topic_form_without_resolver_rejected(self):
        with pytest.raises(ValueError, match="topic_resolver"):
            ExportScope(topic_id="topic-1")

    def test_topic_resolver_unknown_topic_reported(self, conn, library):
        def boom(_topic_id: str) -> tuple[str, ...]:
            raise LookupError("no such topic")

        resolved = ExportScope(topic_id="topic-x", topic_resolver=boom).resolve(conn)
        assert resolved.resource_ids == ()
        assert len(resolved.unknown) == 1
        assert resolved.unknown[0].kind == "topic"

    def test_empty_scope_rejected(self):
        with pytest.raises(ValueError, match="不能为空"):
            ExportScope()


class TestBounds:
    def test_unknown_ids_reported_not_raised(self, conn, library):
        resolved = ExportScope(
            resource_ids=["res-missing", library.article],
            capture_ids=["cap-missing"],
        ).resolve(conn)
        assert resolved.resource_ids == (library.article,)
        kinds = {u.kind for u in resolved.unknown}
        assert kinds == {"resource", "capture"}
        assert all("不存在" in u.reason for u in resolved.unknown)

    def test_over_limit_rejected_with_batch_hint(self, conn):
        conn.execute("BEGIN")
        for i in range(MAX_EXPORT_RESOURCES + 1):
            conn.execute(
                "INSERT INTO resources (resource_id, platform, native_id, content_type) "
                "VALUES (?, 'web', ?, 'article')",
                (f"res-bulk-{i:03d}", f"https://example.com/{i}"),
            )
        conn.commit()
        scope = ExportScope(resource_ids=[f"res-bulk-{i:03d}" for i in range(201)])
        with pytest.raises(ValueError, match="分批"):
            scope.resolve(conn)

    def test_topic_members_count_toward_limit(self, conn):
        conn.execute("BEGIN")
        for i in range(MAX_EXPORT_RESOURCES + 1):
            conn.execute(
                "INSERT INTO resources (resource_id, platform, native_id, content_type) "
                "VALUES (?, 'web', ?, 'article')",
                (f"res-bulk-{i:03d}", f"https://example.com/{i}"),
            )
        conn.commit()
        scope = ExportScope(
            topic_id="t",
            topic_resolver=lambda _t: tuple(f"res-bulk-{i:03d}" for i in range(201)),
        )
        with pytest.raises(ValueError, match="分批"):
            scope.resolve(conn)
