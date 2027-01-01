"""tests/drill 公共夹具：tmp_path 假库（资料包型 + 回填型两类 artifacts）。

全部离线自制，绝不读写真实库根 ``~/Documents/Siftark Library/``。假库
由真实代码路径构造：资料包型走 ``objects.CaptureWriter``（含合法
manifest.json），回填型走 ``backfill.backfill_articles``（articles/ +
assets/ 快照），artifacts 表因此同时含 ``captures/<cid>/…``（相对
objects/<rid>/）与库根相对两种 path 语义，覆盖 files_present 检查两路。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path

import pytest

from siftark.backfill import backfill_articles
from siftark.catalog import connect
from siftark.jobs import new_ulid
from siftark.objects import CaptureWriter
from siftark.service import default_config, init_library

#: 资料包型 artifact 字节（离线自制，不要求真实格式）
PACK_HTML = b"<!doctype html><html><body><p>drill pack article body</p></body></html>"
PACK_SHOT = b"fake-webp-bytes-for-drill-tests-0123456789abcdef"

#: 回填型文章的快照字节
BACKFILL_SNAPSHOT = b"backfill-snapshot-webp-bytes-0123456789"

#: documents 探针文本（trigram 探针词 ≥3 字：独角兽卡片）
PACK_DOC_TITLE = "资料包文章标题"
PACK_DOC_BODY = "资料包正文第一段：离线演练探针词独角兽卡片在恢复库必须可检索。"

#: 回填文章文本（复刻真实格式形状：H1 + 元数据 + 全文归档分隔线）
BACKFILL_ARTICLE = """\
# 回填演练文章标题

- **URL**: https://example.com/posts/drill-backfill
- **类型**: #post
- **作者**: 演练作者
- **发布日期**: 2026-05-21
- **归档日期**: 2026-10-04
- **快照**: ![快照](../assets/drill-slug/2026-10-04-顶部.webp)

## 全文归档

说明段。

---

回填正文第一段：备份恢复演练的第二个探针词长颈鹿卡片。
"""


@dataclass(frozen=True)
class FakeLibrary:
    """一个含两类 artifacts 的假库（expected_counts 为源库四表计数）。"""

    root: Path
    pack_resource_id: str
    pack_capture_id: str
    expected_counts: dict[str, int]


def table_counts(root: Path) -> dict[str, int]:
    """对库根 catalog 数四表行数（源/恢复库同用一把尺子）。"""
    conn = sqlite3.connect(Path(root) / "catalog.sqlite")
    try:
        return {
            "resources": conn.execute("SELECT COUNT(*) FROM resources").fetchone()[0],
            "captures": conn.execute("SELECT COUNT(*) FROM captures").fetchone()[0],
            "artifacts": conn.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0],
            "documents": conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0],
        }
    finally:
        conn.close()


def _make_pack_capture(root: Path, conn: sqlite3.Connection) -> tuple[str, str]:
    """资料包型资源：CaptureWriter 真实落盘 + catalog 登记，返回 (rid, cid)。"""
    resource_id, capture_id = new_ulid(), new_ulid()
    writer = CaptureWriter(root, resource_id, capture_id)
    html = writer.write_artifact("source_html", "source.html", PACK_HTML, mime="text/html")
    shot = writer.write_artifact(
        "screenshot", "shot.webp", PACK_SHOT, mime="image/webp", subdir="screenshots"
    )
    writer.write_manifest(
        {
            "schema_version": 1,
            "resource_id": resource_id,
            "capture_id": capture_id,
            "submitted_url": "https://example.com/posts/drill-pack",
            "resolved_page_url": "https://example.com/posts/drill-pack",
            "canonical_identity": {
                "platform": "web",
                "native_id": "https://example.com/posts/drill-pack",
                "part_id": None,
            },
            "content_type": "article",
            "access_state": "public",
            "captured_at": "2026-10-04T00:00:00Z",
            "published_at": None,
            "provenance": {"adapter": "web", "adapter_revision": "p1-t7", "method": "fetch"},
            "coverage": {"mode": "full_text", "complete": True, "missing": []},
            "permissions": {"asr": False, "vision": False, "cloud_processing": False},
            "artifacts": [
                {
                    "kind": html.kind,
                    "path": html.path,
                    "mime": html.mime,
                    "bytes": html.bytes,
                    "sha256": html.sha256,
                    "model_revision": None,
                    "prompt_version": None,
                },
                {
                    "kind": shot.kind,
                    "path": shot.path,
                    "mime": shot.mime,
                    "bytes": shot.bytes,
                    "sha256": shot.sha256,
                    "model_revision": None,
                    "prompt_version": None,
                },
            ],
            "relations": [],
        }
    )
    result = writer.finish()

    url = "https://example.com/posts/drill-pack"
    conn.execute("BEGIN")
    try:
        conn.execute(
            "INSERT INTO resources "
            "(resource_id, platform, native_id, part_id, content_type, title) "
            "VALUES (?, 'web', ?, NULL, 'article', ?)",
            (resource_id, url, PACK_DOC_TITLE),
        )
        conn.execute(
            "INSERT INTO captures "
            "(capture_id, resource_id, submitted_url, resolved_page_url, captured_at, "
            "access_state, adapter, adapter_revision, coverage_mode, coverage_complete, "
            "missing, published_at, dir) "
            "VALUES (?, ?, ?, ?, '2026-10-04T00:00:00Z', 'public', 'web', 'p1-t7', "
            "'full_text', 1, '[]', NULL, ?)",
            (capture_id, resource_id, url, url, f"objects/{resource_id}"),
        )
        for record in result.artifacts:
            conn.execute(
                "INSERT INTO artifacts (artifact_id, capture_id, kind, path, mime, bytes, sha256) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    new_ulid(),
                    capture_id,
                    record.kind,
                    record.path,
                    record.mime,
                    record.bytes,
                    record.sha256,
                ),
            )
        for order, text in enumerate((PACK_DOC_TITLE, PACK_DOC_BODY)):
            conn.execute(
                "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text) "
                "VALUES (?, ?, ?, NULL, NULL, ?)",
                (new_ulid(), capture_id, order, text),
            )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return resource_id, capture_id


@pytest.fixture
def make_library(tmp_path: Path):
    """构造假库工厂：init_library → 回填登记 → 资料包 capture → 预置 cache 垃圾。"""

    def _make() -> FakeLibrary:
        root = tmp_path / "library"
        root.mkdir()
        init_library(default_config(root))

        article = root / "articles" / "drill-backfill.md"
        article.parent.mkdir(parents=True, exist_ok=True)
        article.write_text(BACKFILL_ARTICLE, encoding="utf-8")
        snapshot = root / "assets" / "drill-slug" / "2026-10-04-顶部.webp"
        snapshot.parent.mkdir(parents=True, exist_ok=True)
        snapshot.write_bytes(BACKFILL_SNAPSHOT)

        conn = connect(root / "catalog.sqlite")
        try:
            backfilled = backfill_articles(conn, root)
            assert len(backfilled.registered) == 1, "夹具腐烂：回填登记失败"
            assert not backfilled.failures, f"夹具腐烂：{backfilled.failures}"
            resource_id, capture_id = _make_pack_capture(root, conn)
        finally:
            conn.close()

        junk = root / "cache" / "media" / "junk.bin"
        junk.parent.mkdir(parents=True, exist_ok=True)
        junk.write_bytes(b"temp-media-not-an-asset")

        return FakeLibrary(
            root=root,
            pack_resource_id=resource_id,
            pack_capture_id=capture_id,
            expected_counts=table_counts(root),
        )

    return _make


@pytest.fixture
def library(make_library) -> FakeLibrary:
    """现成的假库（多数测试直接用）。"""
    return make_library()


@pytest.fixture
def counts():
    """四表计数函数（源库/恢复库同一把尺子）。"""
    return table_counts


@pytest.fixture
def backup_dir(library: FakeLibrary, tmp_path: Path) -> Path:
    """假库的一次性备份目录（backup_library 真实产物）。"""
    from siftark.drill import backup_library

    dest = tmp_path / "backup"
    backup_library(library.root, dest)
    return dest
