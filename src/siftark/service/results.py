"""Stable result objects shared across library operations and entry points."""

from __future__ import annotations

from dataclasses import dataclass

from siftark.service.reader_nav import SpanDetail
from siftark.summarize.artifacts import SummarizeOutcome


class UnknownResource(LookupError):
    """resource_id 在 catalog 中不存在。"""


class UnknownJob(LookupError):
    """job_id 在 catalog 中不存在。"""


@dataclass(frozen=True)
class SiteSaveResult:
    """save_site 的返回（R02-T14）。reused=True = 同身份资源已存在（幂等，
    capture_id 为 None——不建第二个 capture）；说明/标签已并入既有资源。"""

    resource_id: str
    capture_id: str | None
    reused: bool


@dataclass(frozen=True)
class CaptureUrlResult:
    """capture_url 的返回（§6 契约字段 + P1-T5 备忘要求的 duplicate 标记）。

    ``note`` 为可选旁注（P2-WX-3 起有值：如内容哈希兜底身份的如实注明）；
    其余构造点不填即 None。
    """

    job_id: str
    resource_id: str
    state: str
    next_action: str
    duplicate: bool
    note: str | None = None
    acquisition_ready: bool | None = None


@dataclass(frozen=True)
class StatusResult:
    """get_status 的返回；job_id 字段是活跃 job（真实进度源）的 id。

    R03（契约 §4.1）超集扩展（带默认值，旧构造点零破坏）：
    ``stages``：summarize/index 阶段 job 的 {job_id, state}；``quality``：
    capture_quality 四层状态展示（无行=None=未评估，消费方显示 unknown）。
    """

    resource_id: str
    job_id: str
    state: str
    coverage: str | None
    missing: list[str] | None
    last_error_category: str | None
    next_action: str
    stages: dict[str, dict[str, str]] | None = None
    quality: dict[str, str] | None = None


@dataclass(frozen=True)
class ApproveResult:
    """approve 的返回：权限快照 + Phase 1 旁注（不触发转写 / media 政策 P2）。

    R03-T15 人类确认流（契约 §4.1 语义变更）：MCP 通道无可信人类批准记录
    时返回 ``status="awaiting_human_confirmation"`` + ``request_id``——
    权限快照**保持现状未合并**（快照字段=当时实际状态）；用户经 CLI/UI
    批准后同参数再调用 → ``status="approved"`` 合并快照返回既有字段。
    """

    job_id: str
    permissions_snapshot: dict[str, bool]
    keep_media: bool
    next_action: str
    note: str
    status: str = "approved"
    request_id: str | None = None


@dataclass(frozen=True)
class SearchHit:
    """一条检索命中：只含片段，绝不含全文（D7）。

    ``doc_id``：正文通道命中（FTS/LIKE）指向真实 documents span；元数据
    通道命中（标题/作者/标签）为 None——**标题命中不造 span**（P3-2）。
    ``score``：FTS = 1/(1+bm25 位次) ∈ (0,1]；LIKE 固定 0.5；metadata 固定
    0.6（口径见 search.keyword 模块 docstring，只表达通道相对排序，不冒充
    语义相似度）。
    ``origin``/``channel``/``locator``（R03-T09）：来源类别（契约 §2.2——
    正文=documents.origin、来源元数据='source'、笔记/标签='user_note'、
    个人命名='user_title'）/命中通道/user_note 命中的 note_id（QA 证据
    回读用）。
    """

    resource_id: str
    title: str | None
    doc_id: str | None
    capture_id: str | None
    snippet: str
    score: float | None
    coverage: str | None
    origin: str = "source"
    channel: str | None = None
    locator: str | None = None


@dataclass(frozen=True)
class SearchOutcome:
    """search 的返回：hits（本页列表）+ total（分页前命中总数）。

    P3-2 起 ``mode`` 注明本轮实际生效的通道组合（'fts'|'like'|'metadata'|
    'mixed'，向后兼容：旧构造点不填为 None）。R03-T08 增分页字段：
    ``next_cursor``（还有下一页时给出）；``consistency``='shifted' 表示
    续页时底层数据已变化（以 offset 续读不报错，调用方应提示）。
    """

    hits: tuple[SearchHit, ...]
    total: int
    mode: str | None = None
    next_cursor: str | None = None
    consistency: str | None = None


#: read_span 返回类型的兼容别名（R03-T11 起 read_span 走 reader_nav.span_detail，
#: SpanDetail 为旧 SpanResult 的字段超集：新增 section/anchor/origin/kind/meta/
#: end_ms/timecode_precision/current/revision/version_note，provenance 增
#: submitted_url/captured_at；既有消费端全部按键取值，别名只为 import 兼容）。
SpanResult = SpanDetail


@dataclass(frozen=True)
class SummarizeResult:
    """summarize 的返回（P2-S1）：管道 Outcome + 面向用户的下一步文案。

    失败也是诚实结果（铁律 6）：citation_failed 时 Outcome 带失败明细，
    不包装成成功。
    """

    resource_id: str
    outcome: SummarizeOutcome
    next_action: str


class ImportFileError(Exception):
    """P2-G2：人工导入文件不合法（缺文件/空文件/超限/格式不支持）。

    str(exc) 只含脱敏类别，不含文件内容。
    """

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"manual import rejected: {reason}")
