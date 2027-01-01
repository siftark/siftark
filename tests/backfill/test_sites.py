"""R02-T14 sites.md 解析与幂等回填（离线：tmp 库根 + 纯字符串样本）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from siftark.backfill.sites import backfill_sites_report, parse_sites_md
from siftark.catalog import connect as catalog_connect
from siftark.catalog import init_db

SAMPLE = """# 收藏的网站

按收藏时间倒序排列。

---

## Vibe-Trading
- **URL**: https://github.com/HKUDS/Vibe-Trading
- **类型**: #repo / GitHub 开源个人交易智能体
- **收藏日期**: 2026-10-04
- **标签**: #ai-agent #量化交易 #开源

**简介**：港大出品的个人交易智能体。34.6k stars。

**页面特征**（归档时核实）：GitHub 仓库主页。

**快照**：![快照](assets/vibe-trading/2026-10-04-home.webp)
（2026-10-04 渲染）

---

## 无链接条目
- **类型**: #article / 只有类型没有 URL

---

## Oil Media Skills
- **URL**: https://github.com/oil-oil/oil-media-skills
- **标签**: #自媒体 #合集

**简介**：自媒体内容线伞形合集仓。

---
"""


@pytest.fixture
def conn(root: Path):
    root.mkdir(parents=True, exist_ok=True)
    handle = init_db(root / "catalog.sqlite")
    handle.close()
    conn = catalog_connect(root / "catalog.sqlite")
    yield conn
    conn.close()


class TestParse:
    def test_full_entry(self):
        sites, failures = parse_sites_md(SAMPLE)
        assert len(failures) == 1 and failures[0].title == "无链接条目"
        assert "缺 **URL**" in failures[0].reason
        first = sites[0]
        assert first.title == "Vibe-Trading"
        assert first.url == "https://github.com/HKUDS/Vibe-Trading"
        assert first.collected_at == "2026-10-04"
        assert first.tags == ("ai-agent", "量化交易", "开源")
        assert first.category.startswith("#repo")
        assert "34.6k stars" in first.description
        assert "页面特征" not in first.description  # 简介止于下一字段
        assert first.snapshot_path == "assets/vibe-trading/2026-10-04-home.webp"
        # 无日期条目如实 None
        assert sites[1].collected_at is None

    def test_header_and_separators_ignored(self):
        sites, failures = parse_sites_md("# 收藏的网站\n\n只有说明行\n")
        assert sites == () and failures == ()


class TestBackfill:
    def test_apply_then_idempotent(self, conn, root):
        report = backfill_sites_report(conn, SAMPLE, library_root=root)
        assert len(report.created) == 2
        assert len(report.failures) == 1
        rows = conn.execute(
            "SELECT content_type, title FROM resources ORDER BY title"
        ).fetchall()
        assert {r["content_type"] for r in rows} == {"site"}
        again = backfill_sites_report(conn, SAMPLE, library_root=root)
        assert len(again.created) == 0
        assert len(again.reused) == 2  # 二次回填零重复
        assert len(again.failures) == 1

    def test_dry_run_writes_nothing(self, conn, root):
        report = backfill_sites_report(conn, SAMPLE, library_root=root, apply=False)
        assert len(report.created) == 2 and report.created[0].resource_id == "(dry-run)"
        n = conn.execute("SELECT COUNT(*) AS n FROM resources").fetchone()["n"]
        assert n == 0

    def test_snapshot_registered_when_file_exists(self, conn, root):
        snap = root / "assets" / "vibe-trading" / "2026-10-04-home.webp"
        snap.parent.mkdir(parents=True)
        snap.write_bytes(b"WEBPDATA")
        backfill_sites_report(conn, SAMPLE, library_root=root)
        row = conn.execute(
            "SELECT kind, path, bytes FROM artifacts LIMIT 1"
        ).fetchone()
        assert row["kind"] == "screenshot"
        assert row["path"] == "assets/vibe-trading/2026-10-04-home.webp"
        assert row["bytes"] == 8

    def test_description_documents_and_tags(self, conn, root):
        backfill_sites_report(conn, SAMPLE, library_root=root)
        doc = conn.execute(
            "SELECT text FROM documents WHERE text LIKE '%34.6k%'"
        ).fetchone()
        assert doc is not None
        tags = {
            r["body"]
            for r in conn.execute("SELECT body FROM user_notes WHERE kind='tag'").fetchall()
        }
        assert "量化交易" in tags
        category_notes = conn.execute(
            "SELECT body FROM user_notes WHERE kind='note'"
        ).fetchall()
        assert any("#repo" in r["body"] for r in category_notes)

    def test_search_finds_site_description(self, conn, root):
        from siftark.service import ClipService, LibraryConfig

        backfill_sites_report(conn, SAMPLE, library_root=root)
        service = ClipService(LibraryConfig(library_root=root))
        outcome = service.search("34.6k stars")
        assert outcome.total == 1  # 简介入 documents → 全文可检
        meta = service.search("Vibe-Trading")
        assert meta.total >= 1  # 标题元数据通道

    def test_reuses_article_resource_same_identity(self, conn, root):
        """同身份（platform+native_id）已按 article 登记过 → 复用不建第二行。"""
        from siftark.jobs import new_ulid

        conn.execute("BEGIN")
        rid, cid = new_ulid(), new_ulid()
        conn.execute(
            "INSERT INTO resources (resource_id, platform, native_id, part_id, "
            "content_type, title, author) VALUES (?, 'web', ?, NULL, 'article', '旧文章', NULL)",
            (rid, "https://github.com/oil-oil/oil-media-skills"),
        )
        conn.execute(
            "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at, "
            "access_state, adapter, adapter_revision, coverage_mode, coverage_complete, "
            "missing, dir) VALUES (?, ?, ?, '2026-10-01', 'public', 'seed', 'x', 'full', "
            "1, '[]', 'articles/old.md')",
            (cid, rid, "https://github.com/oil-oil/oil-media-skills"),
        )
        conn.commit()
        report = backfill_sites_report(conn, SAMPLE, library_root=root)
        assert any(item.reused and item.resource_id == rid for item in report.reused)
        n = conn.execute(
            "SELECT COUNT(*) AS n FROM resources WHERE native_id=?",
            ("https://github.com/oil-oil/oil-media-skills",),
        ).fetchone()["n"]
        assert n == 1


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "siteroot"
