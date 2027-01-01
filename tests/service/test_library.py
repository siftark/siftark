"""init_library 单测：骨架创建、幂等二跑零变化、绝不触碰既有内容。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from siftark.catalog import connect, current_version, migrate
from siftark.policy.default import DEFAULT_POLICY_DICT
from siftark.service import DIR_SKELETON, InitReport, init_library


def _snapshot(root: Path) -> dict[str, tuple[int, str]]:
    """库根全量快照：相对路径 → (字节长度, sha256)；目录标 "dir"。"""
    out: dict[str, tuple[int, str]] = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_dir():
            out[rel + "/"] = (0, "dir")
        else:
            data = path.read_bytes()
            out[rel] = (len(data), hashlib.sha256(data).hexdigest())
    return out


def test_init_creates_skeleton_on_empty_root(cfg):
    report = init_library(cfg)
    assert isinstance(report, InitReport)
    assert report.changed
    assert report.created_dirs == DIR_SKELETON
    assert report.policy_created
    assert report.catalog_created
    for rel in DIR_SKELETON:
        assert (cfg.library_root / rel).is_dir(), rel
    assert cfg.policy_path.is_file()
    assert cfg.catalog_path.is_file()
    # catalog 建到已知版本且外键生效
    conn = connect(cfg.catalog_path)
    try:
        assert current_version(conn) >= 1
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    finally:
        conn.close()


def test_init_idempotent_second_run_zero_changes(cfg):
    init_library(cfg)
    before = _snapshot(cfg.library_root)
    report = init_library(cfg)
    assert not report.changed
    assert report.created_dirs == ()
    assert not report.policy_created
    assert not report.catalog_created
    assert _snapshot(cfg.library_root) == before


def test_init_never_touches_existing_content(cfg):
    # 预置既有 web-clips 内容（articles/ assets/）与自定义 policy.json
    articles = cfg.library_root / "articles"
    articles.mkdir(parents=True)
    article_file = articles / "old-note.md"
    article_bytes = "# 既有文章\n\n正文不动。\n".encode()
    article_file.write_bytes(article_bytes)
    assets_dir = cfg.library_root / "assets" / "shots"
    assets_dir.mkdir(parents=True)
    shot = assets_dir / "x.bin"
    shot_bytes = b"\x00snapshot-byte\xff"
    shot.write_bytes(shot_bytes)
    cfg.policy_path.parent.mkdir(parents=True, exist_ok=True)
    custom_policy = {**DEFAULT_POLICY_DICT, "privacy_mode": "strict_local"}
    cfg.policy_path.write_text(json.dumps(custom_policy, ensure_ascii=False), encoding="utf-8")

    report = init_library(cfg)

    # 既有文件字节不变、目录不消失
    assert article_file.read_bytes() == article_bytes
    assert shot.read_bytes() == shot_bytes
    # 自定义 policy 不被覆盖
    assert json.loads(cfg.policy_path.read_text(encoding="utf-8"))["privacy_mode"] == "strict_local"
    assert not report.policy_created
    # 骨架目录补齐，但 articles/assets 原样保留
    for rel in DIR_SKELETON:
        assert (cfg.library_root / rel).is_dir()
    assert articles.is_dir() and assets_dir.is_dir()


def test_init_partial_skeleton_only_fills_gaps(cfg):
    # 只预建 objects/ 与合法 policy.json，再 init 只补缺（不重建已有项）
    (cfg.library_root / "objects").mkdir(parents=True)
    cfg.policy_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.policy_path.write_text(
        json.dumps(DEFAULT_POLICY_DICT, ensure_ascii=False), encoding="utf-8"
    )

    report = init_library(cfg)

    assert report.created_dirs == ("cache/media", "jobs", "exports")  # objects 已存在
    assert not report.policy_created
    assert report.catalog_created


def test_init_upgrades_existing_v1_catalog_to_latest(cfg):
    """既有 v1 库 init 时迁移升到最新（P3-3 起 v3：触发器 + vec_docs），数据不丢。"""
    cfg.library_root.mkdir(parents=True)
    cfg.policy_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.policy_path.write_text(json.dumps(DEFAULT_POLICY_DICT, ensure_ascii=False), "utf-8")
    conn = connect(cfg.catalog_path)
    try:
        migrate(conn, target=1)  # 忠实构造 v1 库（无触发器）并落一行 documents
        conn.execute(
            "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type)"
            " VALUES ('r1', 'bilibili', 'BV1xx', NULL, 'video')"
        )
        conn.execute(
            "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at,"
            " access_state, coverage_mode, dir)"
            " VALUES ('c1', 'r1', 'https://example.com/v', '2026-10-04T00:00:00Z',"
            " 'public', 'full', '2026/10/r1')"
        )
        conn.execute(
            "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text)"
            " VALUES ('d1', 'c1', 0, NULL, NULL, '长颈鹿卡片探针词')"
        )
        conn.commit()
    finally:
        conn.close()

    report = init_library(cfg)

    assert not report.catalog_created
    assert report.catalog_migrated
    assert report.changed
    conn = connect(cfg.catalog_path)
    try:
        from siftark.catalog.schema import MIGRATIONS

        assert current_version(conn) == max(MIGRATIONS)  # R03-T02 起 v5
        triggers = {
            row["name"]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")
        }
        assert {"documents_ai", "documents_ad", "documents_au"} <= triggers
        # v1 旧行被迁移末尾的 rebuild 灌进索引（≥3 字 trigram 命中）
        hits = conn.execute(
            "SELECT COUNT(*) FROM docs_fts WHERE docs_fts MATCH ?", ('"长颈鹿卡"',)
        ).fetchone()[0]
        assert hits == 1
    finally:
        conn.close()

    # 幂等：再 init 一次零变化（不再报告迁移）
    report2 = init_library(cfg)
    assert not report2.catalog_migrated
    assert not report2.changed
