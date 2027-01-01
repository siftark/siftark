"""分层质量检查器（R03-T06，契约 §1.3/§7）——评估并落 capture_quality。

评估输入来自管道各阶段的事实（不自己抓取/解析网络内容）：

- ``fetch_state``：采集 job 的旁路/终态（ok/partial/failed/unknown——
  needs_login/needs_client 归 partial 并给人工 next_action）；
- ``extract_result``：T04 ``ExtractResult``（blocks/dropped/recovered）；
  None=提取未发生（metadata_only/file 登记等）→ extract=unknown；
- ``document_count``：当前集合实际 documents 行数（T07 write_blocks 统计或
  直接 COUNT）；与 blocks 数不一致即索引遗漏（missing_detail 逐条）；
- ``view_manifest``：渲染视图清单（T05；None=非渲染路径）；
- ``empty_table_hints``：源 HTML 中「有表头无数据行」的表（JS 动态填充的
  典型形态，V05 反例核心）；用 :func:`scan_empty_tables` 从源 HTML 扫描。

判定（契约 §1.3）：``coverage_complete=1`` 当且仅当 extract=ok 且
index_status=ok 且 missing_detail 为空；信息不足用 partial/unknown，未知
覆盖度 confidence=unknown，禁止编造百分比。**调用方 commit**（与
attach_note 同契约）。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field

from lxml import html as lxml_html

from siftark.contracts.records import X_TEXT_NOTICE, X_TEXT_ONLY
from siftark.extract.result import ExtractResult
from siftark.service.quality import get_quality, upsert_quality

__all__ = [
    "QualityInput",
    "QualityVerdict",
    "evaluate_capture_quality",
    "scan_empty_tables",
]

#: 视图清单条目的最小形态（T05 RenderResult 视图项的子集）
ViewEntry = dict


@dataclass(frozen=True)
class QualityInput:
    """质量评估的输入事实（全部由管道提供，检查器不自行获取）。"""

    capture_id: str
    fetch_state: str = "unknown"  # ok|partial|failed|unknown
    extract_result: ExtractResult | None = None
    document_count: int | None = None  # 当前集合行数；None=未统计（→unknown）
    view_manifest: list[ViewEntry] | None = None
    empty_table_hints: list[dict] = field(default_factory=list)
    baseline_missing: list[str] = field(default_factory=list)
    method: str = "quality-v1"


@dataclass(frozen=True)
class QualityVerdict:
    """评估结论（已落库的 report + 重算的 coverage_complete 与更新理由）。"""

    coverage_complete: bool
    report_fetch: str
    report_extract: str
    report_index: str
    report_summary: str
    missing_aspects: list[str]


def scan_empty_tables(html_text: str) -> list[dict]:
    """扫描源 HTML 中「无数据行」的表格（JS 动态填充的典型形态，V05）。

    只看 DOM 结构（th/tr 计数），不做网络/脚本执行。命中两类：完全无行
    的空壳表、仅表头行的表。返回 [{id, header_cells, rows}]——rows=总
    tr 数（含表头行；空壳表为 0）。
    """
    try:
        root = lxml_html.fromstring(html_text)
    except Exception:
        return []  # 坏 HTML：本扫描只是提示源，不构成失败事实
    hints: list[dict] = []
    for table in root.xpath("//table"):
        trs = table.xpath(".//tr")
        has_header = bool(table.xpath(".//th"))
        data_rows = len(trs) - (1 if has_header else 0)
        if data_rows <= 0:
            hints.append(
                {
                    "id": table.get("id") or "",
                    "header_cells": len(table.xpath(".//th")),
                    "rows": len(trs),
                }
            )
    return hints


def _missing(
    aspect: str, reason: str, next_action: str
) -> dict:
    return {"aspect": aspect, "reason": reason, "next_action": next_action}


def _summary_status(conn: sqlite3.Connection, capture_id: str) -> tuple[str, list[dict]]:
    """读 summarize/index 阶段 job 状态 → (index_status, summary_status)。

    job 缺失=阶段未登记（unknown）；queued=partial（待执行，附启动办法）；
    completed=ok；失败态=failed。单条 SQL 逐态统计，避免把 job 语义硬编码
    成新枚举（契约 §1.3 的 index_status/summary_status 与 JobState 分层）。
    """
    sql = "SELECT kind, state, last_error FROM jobs WHERE capture_id=? AND kind IN ('summarize', 'index') ORDER BY created_at, job_id"  # noqa: E501
    states: dict[str, str] = {}
    for row in conn.execute(sql, (capture_id,)).fetchall():
        # 同 kind 多行取最新（显式 created_at, job_id 排序，后写覆盖——
        # T12 审查 LOW：无 ORDER BY 时最新行依赖未定义行序）
        states[row["kind"]] = row["state"]
    return states.get("index", "unknown"), states.get("summarize", "unknown")


def evaluate_capture_quality(
    conn: sqlite3.Connection, source: QualityInput
) -> QualityVerdict:
    """评估并落库（capture_quality + captures.coverage_complete 重算）。

    旧 capture 未重评估：本函数只对新评估事实写行；从不修改旧
    capture 的 captured_at，也不回写历史 coverage_complete 之外的旧值
    （重评估同一 capture 是显式动作，upsert 语义）。
    """
    missing: list[dict] = []

    # ---- fetch 层 ----
    fetch = source.fetch_state
    # 获取层基线缺失（R02 语义延续：图片失败/正文截断等 → complete=0；
    # 条目本身已脱敏——如 body_truncated:<bytes>）
    for entry in source.baseline_missing:
        if entry == X_TEXT_ONLY:
            missing.append(_missing(entry, X_TEXT_NOTICE, "打开原帖查看上下文。"))
            continue
        missing.append(
            _missing(entry, "获取层记录的缺失（图片/截断等）", "重抓或补件后重评估")
        )

    # ---- extract 层 ----
    result = source.extract_result
    if result is None:
        extract = "unknown"
        sections: list[dict] | None = None
    else:
        blocks = result.blocks
        if blocks:
            extract = "ok"
        else:
            extract = "partial"
            missing.append(
                _missing(
                    "正文提取", "readability 未取得可读正文（空块）",
                    "检查源页面是否 JS 渲染；渲染补取或手动导入",
                )
            )
        if result.dropped_blocks:
            extract = "partial"
            missing.append(
                _missing(
                    "块数预算",
                    f"超过 20000 块上限，截断 {result.dropped_blocks} 块",
                    "如需全文可分段保存或提高预算（显式配置）",
                )
            )
        sections = [
            {"section": " / ".join(b.section) or "(无章节)", "obtained": True,
             "first_block": b.anchor or f"b-{b.ord:06d}", "kind": b.kind}
            for b in blocks
            if b.kind == "heading"
        ]

    # 动态表提示（V05 核心反例）：HTTP 源有表头无数据行 → partial + 逐表点名
    for hint in source.empty_table_hints:
        extract = "partial"
        tid = hint.get("id") or "(无 id)"
        missing.append(
            _missing(
                f"动态表格 {tid}",
                f"源 HTML 仅表头（{hint.get('header_cells')} 列、{hint.get('rows')} 行），"
                "数据行疑由脚本填充",
                "渲染补取（受控浏览器取得该视图）后重评估",
            )
        )

    # 渲染视图清单（T05）：发现未取得的视图如实记录
    if source.view_manifest is not None:
        for view in source.view_manifest:
            if not view.get("obtained", False):
                missing.append(
                    _missing(
                        f"视图 {view.get('view_id', '?')}",
                        str(view.get("reason", "未取得")),
                        str(view.get("next_action", "渲染补取该视图")),
                    )
                )

    # ---- index 层 ----
    if result is None or source.document_count is None:
        index_status = "unknown"
    else:
        index_status = "ok"
        written = source.document_count
        expected = len(result.blocks)
        if written != expected:
            index_status = "partial"
            missing.append(
                _missing(
                    "索引覆盖",
                    f"结构块 {expected} 个但当前集合 documents {written} 行",
                    "重跑索引阶段（write_blocks 统计与块数对账）",
                )
            )
    # 阶段 job 状态只驱动 summary_status 展示（契约 §1.3：向量与 FTS 的
    # 分层在 stages 展示，不进 coverage_complete——「正文成功而摘要失败、
    # 关键词可搜而向量排队分别显示」；index_status 语义=检索单元就绪度）。
    _job_index, job_summary = _summary_status(conn, source.capture_id)
    summary_map = {
        "unknown": "unknown", "queued": "pending", "completed": "ok",
        "needs_login": "partial", "needs_client": "partial", "needs_file": "partial",
        "partial": "partial", "retryable_failure": "failed", "unavailable": "failed",
        "cancelled": "unknown",
    }
    summary_status = summary_map.get(job_summary, "unknown")

    # ---- 汇总落库 ----
    confidence = "scoped"
    if extract == "unknown" or index_status == "unknown":
        confidence = "unknown"
    complete = (
        extract == "ok"
        and index_status == "ok"
        and not missing
        and fetch == "ok"
    )
    upsert_quality(
        conn,
        source.capture_id,
        fetch=fetch,
        extract=extract,
        index_status=index_status,
        summary_status=summary_status,
        sections_found=sections,
        missing_detail=missing,
        method=source.method,
        confidence=confidence,
    )
    sql_update = "UPDATE captures SET coverage_complete=? WHERE capture_id=?"  # noqa: E501
    conn.execute(sql_update, (1 if complete else 0, source.capture_id))
    return QualityVerdict(
        coverage_complete=complete,
        report_fetch=fetch,
        report_extract=extract,
        report_index=index_status,
        report_summary=summary_status,
        missing_aspects=[m["aspect"] for m in missing],
    )


def read_quality(conn: sqlite3.Connection, capture_id: str) -> dict | None:
    """读端便利函数：质量报告 → 展示 dict（无行=未评估→None，UI 显示 unknown）。

    键名与契约 §1.3/§4.2 对齐（``index_status``/``summary_status``——与
    ``get_quality`` dataclass 及 read_capture_details 的 asdict 形态同键，
    R03-T17 审查 P1-1：两个 MCP 工具不得各用一套键名）。
    """
    report = get_quality(conn, capture_id)
    if report is None:
        return None
    return {
        "fetch": report.fetch,
        "extract": report.extract,
        "index_status": report.index_status,
        "summary_status": report.summary_status,
        "confidence": report.confidence,
        "missing": report.missing_detail,
        "checked_at": report.checked_at,
        "method": report.method,
    }
