"""HTML 状态报告页（任务卡 P1-T11）：无框架单文件 ``exports/status.html``。

生成规则（任务卡逐条对应）：

- **单文件离线可打开**：全部样式内嵌 ``<style>``，无 JS、无外链、无图片、
  无字体请求——断网双击即看；
- **结构**：头部各状态计数卡 → 任务表（时间/资源短 ID/标题/平台/状态徽标/
  覆盖度徽标/失败类别/下一步动作）→ 重试说明（静态文字，不放假按钮）；
- **XSS 防线（Q14）**：所有动态文本（标题/平台/错误类别/缺失清单/时间戳）
  一律经 :func:`html.escape`，标题含 ``<script>`` 也只会被当字面文本显示；
- **原子写**：``exports/`` 不存在则建；先写同目录临时文件再 ``os.replace``，
  读者永远不会看到半截页面；
- **P1-T5 备忘**：duplicate 标记行（completed + last_error='duplicate'）
  不冒充真实进度，下一步列显示「重复提交标记」说明。

下一步文案来自 :mod:`siftark.jobs.guidance`，徽标文案见
:mod:`siftark.reporting.badges`。
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
from collections import Counter
from datetime import UTC, datetime
from html import escape as escape_html
from pathlib import Path

from siftark.catalog.evidence import SOURCE_TITLE_SQL
from siftark.contracts.records import capture_missing_labels
from siftark.jobs import JobState
from siftark.jobs.guidance import report_job_guidance
from siftark.reporting.badges import Badge, coverage_badge, state_badge

__all__ = ["STATUS_FILENAME", "html_report"]

#: 生成文件名（库根 exports/ 下）
STATUS_FILENAME = "status.html"

#: 任务表查询：全部 jobs 按 created_at 倒序（并列时 job_id 保证稳定序），
#: LEFT JOIN resources 取标题/平台，最新 capture（与 get_status 同序：
#: captured_at DESC, capture_id）取 coverage/missing。
_SQL = f"""
SELECT j.job_id, j.resource_id, j.state, j.last_error, j.created_at,
       ({SOURCE_TITLE_SQL}) AS title, r.platform AS platform,
       (SELECT c.coverage_mode FROM captures c
         WHERE c.resource_id = j.resource_id
         ORDER BY c.captured_at DESC, c.capture_id DESC LIMIT 1) AS coverage_mode,
       (SELECT c.missing FROM captures c
         WHERE c.resource_id = j.resource_id
         ORDER BY c.captured_at DESC, c.capture_id DESC LIMIT 1) AS missing
FROM jobs j
LEFT JOIN resources r ON r.resource_id = j.resource_id
ORDER BY j.created_at DESC, j.job_id
"""

#: 内嵌样式（纯 CSS，色类与 badges.BADGE_CSS_CLASSES 一一对应）
_PAGE_CSS = """
body { font-family: -apple-system, 'PingFang SC', 'Microsoft YaHei', sans-serif;
  margin: 2rem auto; max-width: 68rem; padding: 0 1rem; color: #1f2937; background: #f9fafb; }
h1 { font-size: 1.4rem; margin-bottom: 0.25rem; }
h2 { font-size: 1.05rem; margin: 1.5rem 0 0.5rem; }
.meta { color: #6b7280; font-size: 0.85rem; margin-top: 0; }
.stats { display: flex; flex-wrap: wrap; gap: 0.5rem; margin: 1rem 0; }
.statcard { background: #fff; border: 1px solid #e5e7eb; border-radius: 8px;
  padding: 0.5rem 0.75rem; display: flex; align-items: center; gap: 0.5rem; }
.statcard .count { font-weight: 700; font-size: 1.1rem; }
.statcard .key { color: #6b7280; font-size: 0.75rem; }
table { border-collapse: collapse; width: 100%; background: #fff; font-size: 0.85rem; }
th, td { border: 1px solid #e5e7eb; padding: 0.4rem 0.6rem; text-align: left;
  vertical-align: top; }
th { background: #f3f4f6; white-space: nowrap; }
.badge { display: inline-block; padding: 0.1rem 0.55rem; border-radius: 999px;
  font-size: 0.75rem; white-space: nowrap; }
.badge.gray { background: #e5e7eb; color: #374151; }
.badge.blue { background: #dbeafe; color: #1e40af; }
.badge.green { background: #d1fae5; color: #065f46; }
.badge.amber { background: #fef3c7; color: #92400e; }
.badge.red { background: #fee2e2; color: #991b1b; }
.muted { color: #6b7280; font-size: 0.75rem; }
.mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 0.78rem; }
.empty { background: #fff; border: 1px dashed #d1d5db; border-radius: 8px;
  padding: 1.5rem; text-align: center; color: #6b7280; }
.retry-note { margin-top: 1.5rem; background: #fffbeb; border: 1px solid #fde68a;
  border-radius: 8px; padding: 0.75rem 1rem; font-size: 0.85rem; }
"""

#: 重试说明（静态文字，任务卡原文；<url> 已按 HTML 字面量转义）
_RETRY_NOTE = (
    "重试为人工执行：siftark capture &lt;url&gt; 或 approve_deep_read 后由服务继续"
    "（本页不提供按钮）。本页为纯静态离线文件：无脚本、无外链、无图片。"
)


# ---------------------------------------------------------------------------
# 渲染小工具
# ---------------------------------------------------------------------------


def _esc(value: object | None) -> str:
    """动态文本统一出口：None → 空串，其余 str() 后 html.escape（Q14 防线）。"""
    return escape_html("" if value is None else str(value))


def _badge_html(badge: Badge) -> str:
    return f'<span class="badge {_esc(badge.css_class)}">{_esc(badge.label)}</span>'


def _short(uid: str | None) -> str:
    """ULID 短显示（前 8 位 + …）；与 service.report._short 同口径。"""
    return f"{uid[:8]}…" if uid else "—"


def _fmt_time(ts: str | None) -> str:
    """ISO 时间戳的人读形态（2026-10-04T08:00:00Z → 2026-10-04 08:00:00）。"""
    return _esc(ts[:19].replace("T", " ")) if ts else "—"


# ---------------------------------------------------------------------------
# 页面组装
# ---------------------------------------------------------------------------


def _stat_cards(counts: Counter[str]) -> str:
    """各状态计数卡：按状态机定义序，只显示计数 > 0 的状态；未知状态殿后。"""
    known = [state.value for state in JobState]
    ordered = known + sorted(set(counts) - set(known))
    cards = [
        (
            f'<div class="statcard" data-state="{_esc(state)}">'
            f"{_badge_html(state_badge(state))}"
            f'<span class="count">{counts[state]}</span>'
            f'<span class="key">{_esc(state)}</span></div>'
        )
        for state in ordered
        if counts.get(state)
    ]
    return "".join(cards)


def _coverage_cell(coverage_mode: str | None, missing_raw: str | None) -> str:
    """覆盖度单元格：徽标 + 非空 missing 的灰字清单；无 capture 如实标注。"""
    if coverage_mode is None:
        return '<span class="muted">尚无 capture</span>'
    parts = [_badge_html(coverage_badge(coverage_mode))]
    missing = capture_missing_labels(missing_raw)
    if missing:
        parts.append(f'<div class="muted">缺失: {_esc("、".join(missing))}</div>')
    return "".join(parts)


def _job_row(row: sqlite3.Row) -> str:
    """一行任务：全部动态值经 _esc；duplicate 行按 P1-T5 备忘特殊标注。"""
    state: str = row["state"]
    last_error: str | None = row["last_error"]
    category, action = report_job_guidance(state, last_error)
    return (
        f'<tr data-job="{_esc(row["job_id"])}">'
        f'<td class="mono">{_fmt_time(row["created_at"])}</td>'
        f'<td class="mono">{_esc(_short(row["resource_id"]))}</td>'
        f'<td>{_esc(row["title"] or "（无标题）")}</td>'
        f'<td>{_esc(row["platform"] or "—")}</td>'
        f"<td>{_badge_html(state_badge(state))}</td>"
        f'<td>{_coverage_cell(row["coverage_mode"], row["missing"])}</td>'
        f'<td class="mono">{_esc(category or "—")}</td>'
        f"<td>{_esc(action)}</td>"
        "</tr>"
    )


def _render_page(rows: list[sqlite3.Row], generated_at: str) -> str:
    counts: Counter[str] = Counter(row["state"] for row in rows)
    if rows:
        body_rows = "".join(_job_row(row) for row in rows)
        listing = (
            "<table><thead><tr>"
            "<th>时间</th><th>资源</th><th>标题</th><th>平台</th><th>状态</th>"
            "<th>覆盖度</th><th>失败类别</th><th>下一步</th>"
            f"</tr></thead><tbody>{body_rows}</tbody></table>"
        )
    else:
        listing = '<p class="empty">无任务（尚未提交任何采集，或库为空）</p>'
    return (
        "<!DOCTYPE html>\n"
        '<html lang="zh-CN">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        "<title>纸燕（Siftark） · 状态报告</title>\n"
        f"<style>{_PAGE_CSS}</style>\n"
        "</head>\n<body>\n"
        "<h1>纸燕（Siftark） · 状态报告</h1>\n"
        f'<p class="meta">共 {len(rows)} 条任务 · 生成时间 {generated_at}（UTC）</p>\n'
        f'<section class="stats">{_stat_cards(counts)}</section>\n'
        f"<h2>任务列表</h2>\n{listing}\n"
        f'<p class="retry-note">{_RETRY_NOTE}</p>\n'
        "</body>\n</html>\n"
    )


def _atomic_write(target: Path, content: str) -> None:
    """tmp + os.replace 原子写：父目录缺失则建，失败清理临时文件不留残骸。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=target.parent, prefix=f".{target.name}.", suffix=".tmp"
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def html_report(conn: sqlite3.Connection, library_root: Path) -> Path:
    """生成单文件 HTML 状态报告页到 ``library_root/exports/status.html``。

    只读 catalog（查询全部 jobs），唯一写入是 exports/ 下的目标文件；
    连接由调用方管理（ClipService.html_report 薄接线 / 测试直连）。
    """
    rows: list[sqlite3.Row] = conn.execute(_SQL).fetchall()
    generated_at = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
    page = _render_page(rows, generated_at)
    target = library_root / "exports" / STATUS_FILENAME
    _atomic_write(target, page)
    return target
