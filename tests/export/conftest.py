"""R03-T21 输出 bundle 测试夹具：tmp 临时库（init_db）+ 假库根 + 程序化造数。

全部离线：零网络、零真实库根、零凭证（凭证**形状样本**只作为恶意字符串
进库，绝不来自/匹配任何真实凭证）。fixture 覆盖验收要求的四类资源：

- ``res_article``：文章（多章节块/表格/代码 + 标签 + 用户与 agent 笔记 +
  质量 + 摘要文件，摘要带引文块）；
- ``res_video``：视频（带 start_ms/end_ms 时间码块 + 摘要带 ``[[mm:ss]]``
  与 ``[doc:…]`` 标记 + 库内音频附件文件）；
- ``res_removed``：软移除 + capture 无 documents（缺原件）；
- ``res_nocap``：仅有 resources 行（无 capture）；
- ``res_evil``：恶意样本（标题 ``<script>``/javascript: URL/控制字符/
  伪 ``~/.secrets/`` 路径/凭证形状/穿越附件路径）；
- ``res_long``：520 块超上限（截断路径）。
"""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from siftark.catalog import init_db
from siftark.contracts import ContentBlock
from siftark.service.indexing import write_blocks
from siftark.service.quality import upsert_quality

# 固定生成时间（确定性导出的 now 注入；验收「重复导出字节稳定」）
FIXED_NOW = "2026-10-06T12:00:00.000Z"


@pytest.fixture
def conn(tmp_path: Path):
    c = init_db(tmp_path / "catalog.sqlite")
    yield c
    c.close()


@pytest.fixture
def libroot(tmp_path: Path) -> Path:
    return tmp_path / "libroot"


def _add_resource(
    c: sqlite3.Connection,
    rid: str,
    *,
    title: str | None,
    content_type: str = "article",
    author: str | None = None,
) -> None:
    c.execute(
        "INSERT INTO resources (resource_id, platform, native_id, part_id, "
        "content_type, title, author) VALUES (?, 'web', ?, NULL, ?, ?, ?)",
        (rid, f"https://example.com/{rid}", content_type, title, author),
    )


def _add_capture(
    c: sqlite3.Connection,
    rid: str,
    cid: str,
    *,
    submitted_url: str | None = None,
    captured_at: str = "2026-10-01T00:00:00Z",
    coverage_mode: str = "full_text",
    coverage_complete: int = 1,
) -> None:
    c.execute(
        "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at, "
        "access_state, adapter, coverage_mode, coverage_complete, dir) "
        "VALUES (?, ?, ?, ?, 'public', 'web', ?, ?, ?)",
        (
            cid,
            rid,
            submitted_url or f"https://example.com/{rid}",
            captured_at,
            coverage_mode,
            coverage_complete,
            f"objects/{rid}/captures/{cid}",
        ),
    )


def _stable_num(*parts: str) -> int:
    """跨进程稳定的数字指纹（hash() 受 PYTHONHASHSEED 随机化——不用）。"""
    digest = hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()[:8]
    return int(digest, 16)


def _add_note(
    c: sqlite3.Connection,
    rid: str,
    body: str,
    *,
    kind: str = "note",
    author: str = "user",
    status: str = "active",
    created_at: str = "2026-10-02T08:00:00Z",
) -> str:
    note_id = f"note-{rid[:12]}-{author[:6]}-{_stable_num(rid, body) % 9973:04d}"
    c.execute(
        "INSERT INTO user_notes (note_id, resource_id, kind, body, author, status, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (note_id, rid, kind, body, author, status, created_at),
    )
    return note_id


def _write_file(libroot: Path, rid: str, rel: str, payload: str | bytes) -> str:
    """写库内文件（objects/<rid>/<rel>）并返回相对 resource 目录的登记路径（=rel）。"""
    target = libroot / "objects" / rid / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    data = payload.encode("utf-8") if isinstance(payload, str) else payload
    target.write_bytes(data)
    return rel


def _add_artifact(
    c: sqlite3.Connection,
    cid: str,
    kind: str,
    path: str,
    *,
    mime: str | None = None,
    bytes_: int | None = None,
    sha: str | None = None,
) -> str:
    artifact_id = f"art-{cid[:12]}-{kind[:8]}-{_stable_num(cid, kind, path) % 9973:04d}"
    c.execute(
        "INSERT INTO artifacts (artifact_id, capture_id, kind, path, mime, bytes, sha256) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (artifact_id, cid, kind, path, mime, bytes_, sha),
    )
    return artifact_id


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _mk(text: str, ord_: int, **kwargs) -> ContentBlock:
    kwargs.setdefault("anchor", f"b-{ord_:06d}")
    kwargs.setdefault("kind", "paragraph")
    return ContentBlock(text=text, ord=ord_, **kwargs)


@pytest.fixture
def library(conn: sqlite3.Connection, libroot: Path) -> SimpleNamespace:
    """造四类资源 + 恶意样本 + 超长资源；返回 id/映射命名空间。"""

    # --- res_article：文章（章节块 + 表格 + 代码；摘要带引文块） ---
    _add_resource(conn, "res_article", title="缓存一致性深度长文", author="某作者")
    _add_capture(conn, "res_article", "cap_article")
    article_blocks = [
        _mk("引言：缓存是性能与正确性的平衡木。", 0),
        _mk("第一章 基础", 1, kind="heading", section=("第一章 基础",)),
        _mk("写穿透模式下缓存与存储同步更新，读请求优先命中缓存。", 2, section=("第一章 基础",)),
        _mk("给每条缓存设置过期时间兜底，避免冷数据长存。", 3, section=("第一章 基础",)),
        _mk("第二章 实践", 4, kind="heading", section=("第二章 实践",)),
        _mk(
            "TABLE_ROW 命中率 | 92%",
            5,
            kind="table_row",
            section=("第二章 实践",),
            meta={"headers": ["命中率", "92%"]},
        ),
        _mk(
            "CODE print('hello')",
            6,
            kind="code_block",
            section=("第二章 实践",),
            meta={"language": "python"},
        ),
    ]
    write_blocks(conn, "cap_article", article_blocks)
    conn.execute(
        "INSERT INTO user_notes (note_id, resource_id, kind, body, created_at) "
        "VALUES ('note-article-tag-1', 'res_article', 'tag', '分布式', '2026-10-02T01:00:00Z')"
    )
    conn.execute(
        "INSERT INTO user_notes (note_id, resource_id, kind, body, created_at) "
        "VALUES ('note-article-tag-2', 'res_article', 'tag', '缓存', '2026-10-02T01:01:00Z')"
    )
    _add_note(conn, "res_article", "读后感：写穿透一节值得复查。")
    _add_note(
        conn,
        "res_article",
        '{"basis": "检索相似资源对比", "body": "建议：补一段读写穿透的对比。"}',
        # C2 审查 P1-1：agent 建议用真实 T20 形态（kind='suggestion' 的
        # pending 信封行）——导出面默认隔离该审计行（bundle 只收用户笔记）
        kind="suggestion",
        author="agent",
        status="pending",
    )
    article_summary = (
        "## 一句话摘要\n"
        "缓存一致性要在性能与正确性之间权衡。\n\n"
        "## 关键要点\n"
        "- 要点一：写穿透保证缓存与存储同步\n"
        "  > 写穿透模式下缓存与存储同步更新\n"
        "- 要点二：过期时间兜底冷数据\n"
        "  > 给每条缓存设置过期时间兜底\n"
    )
    _write_file(libroot, "res_article", "captures/cap_article/summary.md", article_summary)
    _add_artifact(
        conn,
        "cap_article",
        "summary",
        "captures/cap_article/summary.md",
        mime="text/markdown",
        bytes_=len(article_summary.encode()),
        sha=_sha256_text(article_summary),
    )
    _write_file(
        libroot, "res_article", "captures/cap_article/source.html", "<html>原文快照</html>"
    )
    _add_artifact(
        conn, "cap_article", "source_html", "captures/cap_article/source.html", mime="text/html"
    )
    upsert_quality(
        conn,
        "cap_article",
        fetch="ok",
        extract="ok",
        index_status="ok",
        summary_status="ok",
        sections_found=[{"title": "第一章 基础", "blocks": 3}],
        missing_detail=[],
        method="t06-checker",
        checked_at="2026-10-02T00:00:00Z",
    )

    # --- res_video：视频（时间码块；摘要带 [[mm:ss]] 与 [doc:…]） ---
    _add_resource(conn, "res_video", title="视频：系统设计入门", content_type="video")
    _add_capture(conn, "res_video", "cap_video", coverage_mode="platform_subtitle")
    video_blocks = [
        _mk(
            f"视频第 {i} 句：这是第 {i} 段完整台词内容。",
            i,
            start_ms=i * 5000,
            end_ms=(i + 1) * 5000 - 1,
            meta={"timecode_precision": "exact"},
        )
        for i in range(6)
    ]
    write_blocks(conn, "cap_video", video_blocks)
    doc_rows = conn.execute(
        "SELECT doc_id, ord FROM documents WHERE capture_id='cap_video' ORDER BY ord"
    ).fetchall()
    doc_of = {int(r["ord"]): str(r["doc_id"]) for r in doc_rows}
    video_summary = (
        "## 一句话摘要\n"
        "系统设计从容量估算入手。\n\n"
        "## 关键要点\n"
        "- 开场介绍 [[00:07]]\n"
        "  > 视频第 1 句：这是第 1 段完整台词内容\n"
        f"- 尾声引用 [doc:{doc_of[5]}]\n"
        "## 时间定位\n"
        "- [[00:23]] 尾声\n"
        "- [[55:55]] 不存在的时刻\n"
    )
    _write_file(libroot, "res_video", "captures/cap_video/summary.md", video_summary)
    _add_artifact(
        conn,
        "cap_video",
        "summary",
        "captures/cap_video/summary.md",
        mime="text/markdown",
        bytes_=len(video_summary.encode()),
        sha=_sha256_text(video_summary),
    )
    audio_path = _write_file(libroot, "res_video", "captures/cap_video/audio.m4a", "FAKE-AUDIO")
    _add_artifact(
        conn,
        "cap_video",
        "audio",
        audio_path,
        mime="audio/mp4",
        bytes_=10,
        sha=_sha256_text("FAKE-AUDIO"),
    )
    upsert_quality(
        conn,
        "cap_video",
        fetch="ok",
        extract="partial",
        index_status="ok",
        summary_status="ok",
        sections_found=None,
        missing_detail=[{"layer": "extract", "why": "部分段落无字幕"}],
        checked_at="2026-10-02T00:00:00Z",
    )

    # --- res_removed：软移除 + capture 无 documents（缺原件） ---
    _add_resource(conn, "res_removed", title="失效链接文章")
    _add_capture(
        conn, "res_removed", "cap_removed", coverage_mode="metadata_only", coverage_complete=0
    )
    conn.execute(
        "INSERT INTO resource_user_state (resource_id, read_status, removed_at, updated_at) "
        "VALUES ('res_removed', 'unread', '2026-10-03T00:00:00Z', '2026-10-03T00:00:00Z')"
    )

    # --- res_nocap：仅有 resources 行 ---
    _add_resource(conn, "res_nocap", title="待抓取占位")

    # --- res_evil：恶意样本 ---
    _add_resource(
        conn, "res_evil", title="<script>alert(1)</script> 标题\x07注入"
    )
    _add_capture(
        conn,
        "res_evil",
        "cap_evil",
        submitted_url="javascript:alert(1)",
        coverage_mode="metadata_only",
    )
    evil_blocks = [_mk("正文含 <img src=x onerror=alert(2)> 与 token=abcdef123456789", 0)]
    write_blocks(conn, "cap_evil", evil_blocks)
    _add_note(
        conn,
        "res_evil",
        "凭证泄漏样本 Authorization: Bearer AAAABBBBCCCCDDDD 与 "
        "cookie: SESSDATA=xyz123456 以及 ~/.secrets/bilibili_sessdata 路径",
    )
    _add_artifact(conn, "cap_evil", "note", "../../outside.txt")
    # 远端 URL 形态的登记路径（copy_local 必须直接 ValueError——零网络硬边界）
    _add_artifact(conn, "cap_evil", "video", "https://cdn.example.com/far.mp4")

    # --- res_long：520 块超上限（截断路径） ---
    _add_resource(conn, "res_long", title="超长正文")
    _add_capture(conn, "res_long", "cap_long")
    write_blocks(
        conn, "cap_long", [_mk(f"长文第 {i} 段正文内容。", i) for i in range(520)]
    )

    conn.commit()
    return SimpleNamespace(
        article="res_article",
        article_capture="cap_article",
        article_summary=article_summary,
        video="res_video",
        video_capture="cap_video",
        video_summary=video_summary,
        video_doc_of=doc_of,
        removed="res_removed",
        nocap="res_nocap",
        evil="res_evil",
        evil_capture="cap_evil",
        long="res_long",
        audio_relpath=audio_path,
    )
