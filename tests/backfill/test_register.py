"""backfill_articles 单测：登记行数与内容、幂等、失败不中断、只登记不移动。

全部离线：tmp_path 假库根 + conftest 自制 fixture；对真实库根零读写。
"""

import hashlib
from pathlib import Path

from siftark.backfill import (
    ArticleMeta,
    BackfillReport,
    ParseFailure,
    backfill_articles,
    parse_article,
)

_ARTICLE_FILENAME = "2026-10-04-alpha.md"
_SNAPSHOT_REL = "assets/alpha-slug/2026-10-04-顶部.webp"


def _counts(conn) -> dict[str, int]:
    return {
        "resources": conn.execute("SELECT COUNT(*) FROM resources").fetchone()[0],
        "captures": conn.execute("SELECT COUNT(*) FROM captures").fetchone()[0],
        "artifacts": conn.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0],
        "documents": conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0],
    }


def _tree_digest(root: Path) -> dict[str, str]:
    """库根全树字节指纹：文件记 sha256，目录记标记（不比对 mtime）。"""
    digest: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        digest[rel] = "<dir>" if path.is_dir() else hashlib.sha256(path.read_bytes()).hexdigest()
    return digest


class TestStandardRegistration:
    def test_registers_all_rows_with_expected_content(
        self, db, make_library, write_article, write_snapshot, texts
    ):
        root = make_library()
        article = write_article(root, _ARTICLE_FILENAME, texts.standard)
        snapshot = write_snapshot(root, _SNAPSHOT_REL)

        report = backfill_articles(db, root)

        assert report.failures == ()
        assert report.skipped == ()
        assert len(report.registered) == 1
        assert report.registered[0].filename == _ARTICLE_FILENAME

        resource = db.execute("SELECT * FROM resources").fetchone()
        assert resource["platform"] == "web"
        assert resource["native_id"] == "https://example.com/posts/alpha"
        assert resource["part_id"] is None
        assert resource["content_type"] == "article"
        assert resource["title"] == "自制测试文章标题"
        assert resource["author"] == "测试作者"
        assert resource["resource_id"] == report.registered[0].resource_id

        capture = db.execute("SELECT * FROM captures").fetchone()
        assert capture["capture_id"] == report.registered[0].capture_id
        assert capture["resource_id"] == resource["resource_id"]
        assert capture["submitted_url"] == "https://example.com/posts/alpha"
        assert capture["resolved_page_url"] is None
        assert capture["access_state"] == "public"
        assert capture["adapter"] == "backfill"
        assert capture["adapter_revision"] == "p1-t8"
        assert capture["coverage_mode"] == "metadata_only"
        assert capture["coverage_complete"] == 1
        assert capture["missing"] == "[]"
        assert capture["captured_at"] == "2026-10-04"
        assert capture["published_at"] == "2026-05-21"
        assert capture["dir"] == f"articles/{_ARTICLE_FILENAME}"

        artifacts = db.execute("SELECT * FROM artifacts ORDER BY kind").fetchall()
        assert [a["kind"] for a in artifacts] == ["screenshot", "source_text"]
        source = artifacts[1]
        raw = article.read_bytes()
        assert source["capture_id"] == capture["capture_id"]
        assert source["path"] == f"articles/{_ARTICLE_FILENAME}"
        assert source["mime"] == "text/markdown"
        assert source["bytes"] == len(raw)
        assert source["sha256"] == hashlib.sha256(raw).hexdigest()
        shot = artifacts[0]
        snap_raw = snapshot.read_bytes()
        assert shot["capture_id"] == capture["capture_id"]
        assert shot["path"] == _SNAPSHOT_REL
        assert shot["mime"] == "image/webp"
        assert shot["bytes"] == len(snap_raw)
        assert shot["sha256"] == hashlib.sha256(snap_raw).hexdigest()

        # documents：标题行 ord=0 + 每段落一行 ord 递增；文章无时间轴
        meta = parse_article(texts.standard, _ARTICLE_FILENAME)
        assert isinstance(meta, ArticleMeta)
        documents = db.execute("SELECT * FROM documents ORDER BY ord").fetchall()
        assert [d["ord"] for d in documents] == list(range(1 + len(meta.paragraphs)))
        assert documents[0]["text"] == "自制测试文章标题"
        assert [d["text"] for d in documents[1:]] == list(meta.paragraphs)
        assert all(d["capture_id"] == capture["capture_id"] for d in documents)
        assert all(d["start_ms"] is None and d["end_ms"] is None for d in documents)

    def test_snapshot_missing_means_no_screenshot_artifact(
        self, db, make_library, write_article, texts
    ):
        root = make_library()
        write_article(root, _ARTICLE_FILENAME, texts.standard)  # 引用快照但不写 webp

        report = backfill_articles(db, root)

        assert len(report.registered) == 1
        kinds = [r[0] for r in db.execute("SELECT kind FROM artifacts").fetchall()]
        assert kinds == ["source_text"]

    def test_missing_articles_dir_is_empty_report(self, db, tmp_path):
        root = tmp_path / "nowhere"
        root.mkdir()
        assert backfill_articles(db, root) == BackfillReport((), (), ())

    def test_custom_articles_dir(self, db, tmp_path, texts):
        root = tmp_path / "library2"
        (root / "clippings").mkdir(parents=True)
        (root / "clippings" / "one.md").write_text(texts.minimal, encoding="utf-8")

        report = backfill_articles(db, root, articles_dir="clippings")

        assert len(report.registered) == 1
        capture = db.execute("SELECT dir, submitted_url FROM captures").fetchone()
        assert capture["dir"] == "clippings/one.md"
        artifact = db.execute("SELECT path FROM artifacts").fetchone()
        assert artifact["path"] == "clippings/one.md"


class TestIdempotency:
    def test_second_run_all_skipped_zero_new_rows(
        self, db, make_library, write_article, write_snapshot, texts
    ):
        root = make_library()
        write_article(root, _ARTICLE_FILENAME, texts.standard)
        write_snapshot(root, _SNAPSHOT_REL)

        first = backfill_articles(db, root)
        assert len(first.registered) == 1
        counts_after_first = _counts(db)

        second = backfill_articles(db, root)

        assert second.registered == ()
        assert second.failures == ()
        assert len(second.skipped) == 1
        resource_id = db.execute("SELECT resource_id FROM resources").fetchone()[0]
        assert second.skipped[0] == f"{_ARTICLE_FILENAME}:{resource_id}"
        assert _counts(db) == counts_after_first


class TestFailuresDoNotInterrupt:
    def test_no_url_and_empty_failures_but_rest_registered(
        self, db, make_library, write_article, texts
    ):
        root = make_library()
        write_article(root, "01-no-url.md", texts.no_url)
        write_article(root, "02-good.md", texts.minimal)
        write_article(root, "03-empty.md", texts.empty)

        report = backfill_articles(db, root)

        assert [f.filename for f in report.failures] == ["01-no-url.md", "03-empty.md"]
        assert [f.reason for f in report.failures] == ["no_url", "empty"]
        assert [r.filename for r in report.registered] == ["02-good.md"]
        assert report.skipped == ()
        assert _counts(db)["resources"] == 1
        assert _counts(db)["captures"] == 1

    def test_short_link_recorded_as_failure_no_guess(self, db, make_library, write_article, texts):
        root = make_library()
        write_article(root, "short.md", texts.short_link)

        report = backfill_articles(db, root)

        assert report.failures == (ParseFailure("short.md", "unparseable"),)
        assert report.registered == ()
        assert _counts(db)["resources"] == 0

    def test_non_utf8_file_is_unparseable_failure(self, db, make_library):
        root = make_library()
        (root / "articles" / "bad-bytes.md").write_bytes(b"\xff\xfe\x00bad")

        report = backfill_articles(db, root)

        assert report.failures == (ParseFailure("bad-bytes.md", "unparseable"),)
        assert report.registered == ()


class TestIdentityIntegration:
    def test_utm_url_submitted_raw_native_cleaned(self, db, make_library, write_article, texts):
        root = make_library()
        write_article(root, "utm.md", texts.utm)
        submitted_raw = "https://example.com/page?utm_source=feed&utm_medium=rss"

        report = backfill_articles(db, root)

        assert len(report.registered) == 1
        capture = db.execute("SELECT submitted_url FROM captures").fetchone()
        assert capture["submitted_url"] == submitted_raw
        resource = db.execute("SELECT native_id FROM resources").fetchone()
        assert resource["native_id"] == "https://example.com/page"  # identity 清洗后


class TestReadOnlyDiscipline:
    def test_backfill_never_touches_library_files(
        self, db, make_library, write_article, write_snapshot, texts
    ):
        """只登记不移动：登记前后假库根文件集合与字节完全不变（幂等重跑同样只读）。"""
        root = make_library()
        write_article(root, _ARTICLE_FILENAME, texts.standard)
        write_snapshot(root, _SNAPSHOT_REL)
        write_article(root, "other.md", texts.minimal)
        before = _tree_digest(root)

        backfill_articles(db, root)
        backfill_articles(db, root)  # 第二遍（幂等路径）同样不得触碰

        assert _tree_digest(root) == before
        assert set(before) == {"articles", f"articles/{_ARTICLE_FILENAME}", "articles/other.md",
                               "assets", "assets/alpha-slug", _SNAPSHOT_REL}
