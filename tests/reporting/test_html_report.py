"""html_report 单测：单文件生成、徽标/统计/失败类别、XSS 防线、原子写（P1-T11）。

全部离线：tmp 假库根 + 纯 SQL 造数（conftest.seed_job），零网络零真实库根。
"""

from __future__ import annotations

import re
from pathlib import Path

from siftark.reporting import STATUS_FILENAME, html_report

XSS_TITLE = "<script>alert(1)</script>"


def _read_page(root: Path) -> str:
    return (root / "exports" / STATUS_FILENAME).read_text(encoding="utf-8")


def _state_count(content: str, state: str) -> int:
    """从头部统计卡取某状态的计数（无该状态卡时为 0）。"""
    match = re.search(
        rf'data-state="{re.escape(state)}">.*?<span class="count">(\d+)</span>',
        content,
        flags=re.DOTALL,
    )
    return int(match.group(1)) if match else 0


def _seed_full_library(seed_job) -> None:
    """≥6 个 job 覆盖不同状态（任务卡要求的状态清单 + duplicate 标记行）。"""
    seed_job(
        state="completed",
        title="全文文章",
        coverage_mode="full_text",
        missing=["image_1", "image_2"],
        created_at="2026-10-03T08:00:00Z",
    )
    seed_job(  # 无 capture：登录墙后，什么都没抓到
        state="needs_login",
        last_error="needs_login",
        title=None,
        created_at="2026-10-03T09:00:00Z",
    )
    seed_job(
        state="awaiting_deep_read",
        title="无字幕视频",
        coverage_mode="metadata_only",
        created_at="2026-10-03T10:00:00Z",
    )
    seed_job(
        state="retryable_failure",
        last_error="network_error",
        title="网络抖动页",
        created_at="2026-10-03T11:00:00Z",
    )
    seed_job(  # XSS 标题（Q14 防线）
        state="queued",
        title=XSS_TITLE,
        created_at="2026-10-04T09:00:00Z",
    )
    seed_job(
        state="cancelled",
        title="不要了",
        created_at="2026-10-03T12:00:00Z",
    )
    seed_job(  # duplicate 标记行：completed + last_error='duplicate'（P1-T5）
        state="completed",
        last_error="duplicate",
        title="重复提交的文章",
        created_at="2026-10-04T10:00:00Z",
    )


def test_html_report_generates_single_file_with_badges_and_counts(
    root: Path, seed_job, connect
) -> None:
    _seed_full_library(seed_job)
    conn = connect()
    try:
        target = html_report(conn, root)
    finally:
        conn.close()

    # 文件生成于 exports/status.html；exports/ 不留临时残骸（原子写收尾干净）
    assert target == root / "exports" / STATUS_FILENAME
    assert target.is_file()
    assert sorted(p.name for p in target.parent.iterdir()) == [STATUS_FILENAME]

    content = _read_page(root)
    # 头部总计数
    assert "共 7 条任务" in content
    # 各状态统计卡计数正确（duplicate 标记行计入 completed，与文本版口径一致）
    assert _state_count(content, "completed") == 2
    assert _state_count(content, "needs_login") == 1
    assert _state_count(content, "awaiting_deep_read") == 1
    assert _state_count(content, "retryable_failure") == 1
    assert _state_count(content, "queued") == 1
    assert _state_count(content, "cancelled") == 1
    # 状态徽标文案（含任务卡指定的特别文案）
    for label in ("已完成", "需登录", "待深读授权", "可重试失败", "排队中", "已取消"):
        assert label in content, label
    # 覆盖度徽标与缺失清单、无 capture 的如实标注
    assert "全文已存" in content
    assert "仅元数据" in content
    assert "缺失: image_1、image_2" in content
    assert "尚无 capture" in content
    # 失败类别串（脱敏类别原样展示）
    assert "network_error" in content
    # duplicate 标记行不冒充真实进度（P1-T5 备忘）
    assert "重复提交标记" in content
    # 下一步文案复用 service 层
    assert "已入库，可 search/read" in content
    assert "无字幕视频等待深读授权（approve_deep_read）" in content
    # 重试说明（静态文字，不放假按钮）
    assert "重试为人工执行" in content
    assert "siftark capture &lt;url&gt;" in content


def test_html_report_created_at_desc_order(root: Path, seed_job, connect) -> None:
    seed_job(state="queued", title="旧任务", created_at="2026-10-01T00:00:00Z")
    seed_job(state="queued", title="新任务", created_at="2026-10-04T23:59:59Z")
    conn = connect()
    try:
        html_report(conn, root)
    finally:
        conn.close()
    content = _read_page(root)
    assert content.index("新任务") < content.index("旧任务")


def test_html_report_xss_title_is_escaped(root: Path, seed_job, connect) -> None:
    """Q14 防线：标题含 <script> 也只作字面文本，页面零脚本。"""
    seed_job(state="completed", title=XSS_TITLE, coverage_mode="full_text")
    conn = connect()
    try:
        html_report(conn, root)
    finally:
        conn.close()
    content = _read_page(root)
    assert "<script>alert" not in content
    assert "<script" not in content  # 生成的页面不含任何 <script>（无 JS 原则）
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in content  # 转义后的字面量在


def test_html_report_empty_library_still_generates(root: Path, connect) -> None:
    conn = connect()  # 空库（零任务）
    try:
        target = html_report(conn, root)
    finally:
        conn.close()
    assert target.is_file()
    content = _read_page(root)
    assert "共 0 条任务" in content
    assert "无任务" in content
    assert "<script" not in content


def test_html_report_regenerate_overwrites_old_file(root: Path, seed_job, connect) -> None:
    seed_job(state="queued", title="第一条")
    conn = connect()
    try:
        html_report(conn, root)
        assert "共 1 条任务" in _read_page(root)
        seed_job(state="cancelled", title="第二条")
        html_report(conn, root)
    finally:
        conn.close()
    content = _read_page(root)
    assert "共 2 条任务" in content
    assert "共 1 条任务" not in content
    # 覆盖而非追加：exports/ 里仍然只有一个文件
    exports = root / "exports"
    assert sorted(p.name for p in exports.iterdir()) == [STATUS_FILENAME]


def test_html_report_unknown_state_row_renders_honestly(root: Path, connect) -> None:
    """脏数据（未知 state）不炸整页报告：徽标回退「未知」，下一步如实标注。"""
    conn = connect()
    try:
        conn.execute(
            "INSERT INTO jobs (job_id, resource_id, capture_id, kind, state, permissions) "
            "VALUES ('j-unknown', NULL, NULL, 'capture', 'exploded_state', '{}')"
        )
        conn.commit()
        html_report(conn, root)
    finally:
        conn.close()
    content = _read_page(root)
    assert "未知" in content
    assert "数据异常" in content
