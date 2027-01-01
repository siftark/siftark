"""任务文本报告（任务卡 P1-T9）：CLI ``report`` 子命令的落地。

每 job 一行（job_id 短 / resource 短 / 状态 / 错误类别 / 下一步），尾部按
state 聚合计数。duplicate 标记行单独标注，不冒充真实进度（P1-T5 备忘）。
HTML 版状态报告页是 P1-T11 的职责，不在本模块。
"""

from __future__ import annotations

import sqlite3

from siftark.jobs import JobState
from siftark.jobs.guidance import DUPLICATE_NOTE, next_action_text
from siftark.jobs.states import is_duplicate_marker
from siftark.service.config import LibraryConfig

__all__ = ["text_report"]


def _short(uid: str) -> str:
    """ULID 短显示（前 8 位 + …）。"""
    return f"{uid[:8]}…"


def text_report(cfg: LibraryConfig) -> str:
    """生成库内全部任务的状态汇总文本（只读 catalog，不写任何东西）。"""
    from siftark.catalog import connect as catalog_connect

    if not cfg.catalog_path.exists():
        # catalog 不存在（未 init 过的库根）：空报告而非报错——report 是只读视图
        return (
            "纸燕（Siftark） · 任务报告（共 0 条）\n"
            "统计: 无任务（库根尚未初始化，先运行 siftark init）"
        )
    conn: sqlite3.Connection = catalog_connect(cfg.catalog_path)
    try:
        rows: list[sqlite3.Row] = conn.execute(
            "SELECT job_id, resource_id, state, last_error FROM jobs "
            "ORDER BY created_at, job_id"
        ).fetchall()
    finally:
        conn.close()

    lines = [f"纸燕（Siftark） · 任务报告（共 {len(rows)} 条）"]
    counts: dict[str, int] = {}
    for row in rows:
        state = JobState(row["state"])
        counts[state.value] = counts.get(state.value, 0) + 1
        is_duplicate = is_duplicate_marker(state, row["last_error"])
        resource_part = _short(row["resource_id"]) if row["resource_id"] else "-"
        if is_duplicate:
            desc = DUPLICATE_NOTE
        else:
            category = None if row["last_error"] == "duplicate" else row["last_error"]
            desc = next_action_text(state, category)
            prefix = f"错误类别: {category}  " if category else ""
            desc = f"{prefix}下一步: {desc}"
        lines.append(f"  {_short(row['job_id'])}  {resource_part}  {state.value:<20} {desc}")
    if counts:
        summary = "  ".join(f"{name}={count}" for name, count in sorted(counts.items()))
        lines.append(f"统计: {summary}")
    else:
        lines.append("统计: 无任务")
    return "\n".join(lines)
