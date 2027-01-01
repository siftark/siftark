"""视频体验数据模块（R03-T22）：来源构成 / 时间码精度 / 补件状态 / 视觉抽样 / 播放定位。

目标（执行包 R03-T22）：「已有路线的能力、补件和定位精度清楚」。本模块是
**纯数据/展示模型层**——五个只读入口（UI 接线归主控 C2，本模块不写库、
不开事务、不执行任何 ASR/视觉/抓取）：

- :func:`content_sources`：按 documents.origin 统计 capture **当前集合**的
  来源构成（字幕/ASR/OCR 各多少、has_* 布尔、dominant 主导来源）；
- :func:`timecode_profile`：时间码精度画像（对有时间码的块读
  ``meta.timecode_precision``，聚合 exact/approximate/unknown/missing +
  一句话结论）。**措辞铁律：大段切分的 coarse 粒度绝不能展示成真实句级
  时间码——approximate 必须明示「近似」（测试锁定）**；
- :func:`makeup_status`：补件状态——综合 jobs（capture/asr/vision 的
  state/last_error）、captures.missing 与最新 capture 的来源构成，输出
  原因码 + 可行动建议 + 本地补件可用性。建议是**描述串，不含动作执行**；
- :func:`vision_summary`：视觉抽样概览（帧数 ≤60 不变量、覆盖时段、partial
  OCR、重转写安全性注记——消费 indexing.write_blocks 的 origins 作用域
  既有语义「重转写不清 OCR」，本模块只读展示，不重跑任何管道）；
- :func:`playback_check`：播放定位核查（已登记媒体 artifacts kind、时长
  =documents ``max(end_ms)``（复用 video.duration_ms）、续看位置（复用
  video.watch_position）、跳转可用性=该 capture 当前集合存在时间码块）。
  Range 流支持归 webui/mediaapi 既有实现，本模块不管。

纪律（简报冻结）：

- **零授权、零副作用**：provider/网络/子进程调用为 0（测试探针锁定）；
  全部函数只读库或纯计算；
- SQL 单行字面量 + 参数绑定（Mimosa 闸门）；「当前集合」过滤沿
  derivations.CURRENT_DOCS_CONDITION_TEXT **逐字内联**（read_api/reader_nav
  同款纪律）；异常消息脱敏（id 只展示前 8 位）；
- 序列化纪律：dataclass 直出零 HTML（渲染转义归 webui）；
- 失败如实：未映射的失败类别标 ``unknown`` 不编造；无据可判的字段
  （逐帧 OCR 成败、无 OCR 行时的覆盖范围）返回 None 不虚构；
- 旧 capture：capture_id 显式传历史版本时按该 capture 如实工作，
  绝不隐式回退最新（与 reader_nav 的历史定位纪律一致）。
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass

from siftark.contracts import effective_content_origin
from siftark.contracts.records import document_metadata
from siftark.identity.types import PLATFORMS
from siftark.service.video import (
    WatchPosition,
    format_timecode,
)
from siftark.service.video import (
    duration_ms as video_duration_ms,
)
from siftark.service.video import (
    watch_position as video_watch_position,
)

__all__ = [
    "ContentSources",
    "MakeupReason",
    "MakeupStatus",
    "PlaybackCheck",
    "TimecodeProfile",
    "VisionSummary",
    "content_sources",
    "makeup_status",
    "playback_check",
    "timecode_profile",
    "vision_summary",
]

#: 错误消息里 id 的展示前缀长度（脱敏：前 8 位 + 省略号，不泄正文）
_ID_PREFIX_LEN = 8

#: 来源构成固定展示键（契约 §2.2 内容来源封闭集的视频相关子集）。
#: user_title/agent_suggestion 等其余 origin 若有出现按观察值追加（不丢事实）。
_SOURCE_DISPLAY_ORIGINS: tuple[str, ...] = (
    "manual_subtitle",
    "ai_subtitle",
    "asr",
    "ocr",
    "source",
    "user_note",
)

#: 时间码精度聚合桶：exact/approximate/unknown 为契约 §1.1 的
#: meta.timecode_precision 三值；missing = 有时间码但 meta 无该键
#: （读取口径同 reader_nav._timecode_precision：非字符串值视为缺失）。
_PRECISION_BUCKETS: tuple[str, ...] = ("exact", "approximate", "unknown", "missing")

#: 契约 §1.1 的 timecode_precision 合法值；词表外字符串如实归 unknown
#: （精度不可信，绝不猜成 exact）
_PRECISION_CANONICAL = frozenset({"exact", "approximate", "unknown"})

#: 补件原因码 → 可行动建议（描述串；**不含动作执行**——执行归主控接线）
_SUGGESTION_TEXT: dict[str, str] = {
    "no_subtitle": "本地补件：导入已下载的视频文件走转写（import-video），"
    "或 approve asr 后执行深读",
    "needs_file": "本地补件：导入已下载的视频文件走转写（import-video）",
    "rate_limited": "稍后重试（平台限流，等窗口过后重新获取）",
    "media_missing": "重新获取媒体（重抓资源或导入本地已下载文件）",
    "needs_login": "补充平台登录凭证（「登录与凭证」页刷新）后重试",
    "ytdlp_missing": (
        "未找到 yt-dlp 工具：请安装 yt-dlp（如 brew install yt-dlp）或检查运行环境后重试"
    ),
    "unknown": "查看任务状态了解失败类别并按提示处理（该类别无补件映射）",
}

#: jobs.states.ERROR_CATEGORIES（orchestrator 类别词表）→ 补件原因码。
#: 词表外的失败类别（network_error/asr_failed/internal_error…）如实映射
#: ``unknown``（detail 携带类别名），不编造成可补件状态。
_CATEGORY_TO_CODE: dict[str, str] = {
    "needs_file": "needs_file",
    "rate_limited": "rate_limited",
    "needs_login": "needs_login",
    "auth_expired": "needs_login",
    "ytdlp_missing": "ytdlp_missing",
}

# ---------------------------------------------------------------------------
# SQL（全部单行字面量 + 参数绑定；当前集合条件与 derivations.
# CURRENT_DOCS_CONDITION_TEXT 逐字一致——内联纪律，不跨模块引用拼接）
# ---------------------------------------------------------------------------

_SQL_RESOURCE = "SELECT platform, content_type FROM resources WHERE resource_id=?"

_SQL_CAPTURE_EXISTS = "SELECT 1 FROM captures WHERE capture_id=?"

_SQL_CAPTURE_META = "SELECT capture_id, resource_id, coverage_mode, captured_at, missing FROM captures WHERE capture_id=?"  # noqa: E501

_SQL_CAPTURE_OF_RESOURCE = "SELECT capture_id, resource_id, coverage_mode, captured_at, missing FROM captures WHERE capture_id=? AND resource_id=?"  # noqa: E501

_SQL_LATEST_CAPTURE_ROW = "SELECT capture_id, coverage_mode, captured_at, missing FROM captures WHERE resource_id=? ORDER BY captured_at DESC, capture_id DESC LIMIT 1"  # noqa: E501

_SQL_CURRENT_ORIGINS = "SELECT origin, COUNT(*) AS n FROM documents WHERE capture_id=? AND (documents.derivation_id IS NULL OR documents.derivation_id IN (SELECT derivation_id FROM derived_sets WHERE kind='extraction' AND is_current=1)) GROUP BY origin"  # noqa: E501

_SQL_TRANSCRIPT_EVIDENCE = "SELECT 1 FROM artifacts WHERE capture_id=? AND kind IN ('subtitle_raw','transcript_raw','transcript_readable') LIMIT 1"  # noqa: E501

_SQL_CURRENT_TIMEMETA = "SELECT meta FROM documents WHERE capture_id=? AND start_ms IS NOT NULL AND (documents.derivation_id IS NULL OR documents.derivation_id IN (SELECT derivation_id FROM derived_sets WHERE kind='extraction' AND is_current=1))"  # noqa: E501

_SQL_CURRENT_HAS_TIMECODE = "SELECT 1 FROM documents WHERE capture_id=? AND start_ms IS NOT NULL AND (documents.derivation_id IS NULL OR documents.derivation_id IN (SELECT derivation_id FROM derived_sets WHERE kind='extraction' AND is_current=1)) LIMIT 1"  # noqa: E501

_SQL_MAKEUP_JOBS_SCOPED = "SELECT kind, state, last_error FROM jobs WHERE resource_id=? AND kind IN ('capture','asr','vision') AND (capture_id=? OR (capture_id IS NULL AND created_at>=? AND NOT EXISTS (SELECT 1 FROM captures c2 WHERE c2.resource_id=jobs.resource_id AND c2.captured_at>jobs.created_at))) ORDER BY updated_at DESC, job_id"  # noqa: E501

_SQL_MAKEUP_JOBS_UNSCOPED = "SELECT kind, state, last_error FROM jobs WHERE resource_id=? AND kind IN ('capture','asr','vision') ORDER BY updated_at DESC, job_id"  # noqa: E501

_SQL_VISION_JOBS_SCOPED = "SELECT state FROM jobs WHERE resource_id=? AND kind='vision' AND (capture_id=? OR (capture_id IS NULL AND created_at>=? AND NOT EXISTS (SELECT 1 FROM captures c2 WHERE c2.resource_id=jobs.resource_id AND c2.captured_at>jobs.created_at))) ORDER BY created_at, job_id"  # noqa: E501

_SQL_VISION_JOBS_ALL = "SELECT state FROM jobs WHERE resource_id=? AND kind='vision' ORDER BY created_at, job_id"  # noqa: E501

_SQL_FRAMES_CAPTURE_N = "SELECT COUNT(*) AS n FROM artifacts WHERE kind='frame' AND capture_id=?"  # noqa: E501

_SQL_FRAMES_OTHER_N = "SELECT COUNT(*) AS n FROM artifacts WHERE kind='frame' AND capture_id!=? AND capture_id IN (SELECT capture_id FROM captures WHERE resource_id=?)"  # noqa: E501

_SQL_OCR_STATS_CAPTURE = "SELECT COUNT(*) AS n, MIN(start_ms) AS lo, MAX(start_ms) AS hi FROM documents WHERE origin='ocr' AND capture_id=?"  # noqa: E501

_SQL_FRAMES_N = "SELECT COUNT(*) AS n FROM artifacts WHERE kind='frame' AND capture_id IN (SELECT capture_id FROM captures WHERE resource_id=?)"  # noqa: E501

_SQL_OCR_STATS = "SELECT COUNT(*) AS n, MIN(start_ms) AS lo, MAX(start_ms) AS hi FROM documents WHERE origin='ocr' AND capture_id IN (SELECT capture_id FROM captures WHERE resource_id=?)"  # noqa: E501

#: 与 video.PLAYABLE_KINDS（audio|video）锁步：已结算可播放媒体 kind；
#: video_cache（导入停靠态）不计——R02-T11 语义：深读结算后才可播
_SQL_MEDIA_KINDS = "SELECT kind, COUNT(*) AS n FROM artifacts WHERE capture_id=? AND kind IN ('audio','video') GROUP BY kind"  # noqa: E501


# ---------------------------------------------------------------------------
# 返回类型
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ContentSources:
    """一个 capture 当前集合的来源构成（契约 §2.2 八值 origin 的视频侧画像）。

    - ``counts``：origin → 块数。固定含 :data:`_SOURCE_DISPLAY_ORIGINS`
      六键（缺省 0），观察到的其余 origin（user_title/agent_suggestion/
      历史脏值）按键序追加——不丢事实；NULL origin 按 source 归一。
    - ``has_subtitle``/``has_asr``/``has_ocr``：字幕（manual/ai）、本地
      转写、视觉 OCR 是否存在；
    - ``dominant``：块数占比最大的 origin（计数平局按展示键序、再按名称
      序取确定性胜者；空集合 → None）。
    """

    capture_id: str
    total_blocks: int
    counts: dict[str, int]
    has_subtitle: bool
    has_asr: bool
    has_ocr: bool
    dominant: str | None


@dataclass(frozen=True, slots=True)
class TimecodeProfile:
    """一个 capture 当前集合的时间码精度画像（契约 §1.1）。

    - ``total_timecoded``：当前集合中有时间码（start_ms 非空）的块数；
    - ``counts``：固定四键 ``exact/approximate/unknown/missing``——
      meta 声明的精度三值 + 「有时间码但 meta 无该键」的 missing 计数；
    - ``label``：一句话结论——全部 exact→「精确…」；混 approximate→
      **必须含「近似」字样**（措辞铁律：大段切分的 coarse 粒度绝不能
      展示成真实句级时间码）；无时间码块 → None（不虚构结论）。
    """

    capture_id: str
    total_timecoded: int
    counts: dict[str, int]
    label: str | None


@dataclass(frozen=True, slots=True)
class MakeupReason:
    """一条补件原因（code 封闭集 + 脱敏 detail）。

    ``code`` ∈ {no_subtitle, needs_file, rate_limited, media_missing,
    needs_login, unknown}——unknown 是**如实**兜底：失败类别在
    orchestrator 词表中无补件映射时标注，不编造成可补件状态。
    ``detail`` 只含状态名/类别词/origin 名/计数，零正文零凭证。
    """

    code: str
    detail: str


@dataclass(frozen=True)
class MakeupStatus:
    """一个资源的补件状态（jobs + captures.missing + 来源构成的综合）。

    - ``reasons``：按信息源聚合去重（同码只留首条）；顺序 = 任务态 →
      missing 标记 → 来源构成；
    - ``suggestions``：与 reasons 顺序对应的可行动建议**描述串**
      （不含动作执行——UI 入口归主控）；
    - ``can_makeup_locally``：文件导入路线可用=资源平台在 identity
      PLATFORMS 内（import-video 按同一 URL 身份幂等挂到本资源；
      orchestrator 既有判定）。无 reasons 时该位无消费意义，如实返回
      平台判定结果。
    """

    resource_id: str
    platform: str
    content_type: str
    latest_capture_id: str | None
    reasons: tuple[MakeupReason, ...]
    suggestions: tuple[str, ...]
    can_makeup_locally: bool


@dataclass(frozen=True, slots=True)
class VisionSummary:
    """一个资源的视觉抽样概览（只读展示；不重跑任何管道）。

    - ``frames``：artifacts(kind='frame') 计数（该资源全部 capture 累计
      ——盘上帧字节都是真实证据）；``frames_note``：帧数超管道硬上限
      （vision.sample.HARD_MAX_FRAMES=60）时的数据异常如实注记；
    - ``coverage``：OCR 行时间码 min–max 的覆盖时段串（标注「抽样」口径，
      绝不称逐帧；无 OCR 行 → None 不虚构）；
    - ``partial``：frame 数 > OCR 行数 → True（有帧无 OCR 文本行——帧上
      无可见文字或该帧 OCR 失败，库内无逐帧成败记录不编造原因）；
      无帧可比 → None；
    - ``retranscribe_safe``：恒 True + ``retranscribe_note``——
      indexing.write_blocks 的 origins 作用域保证重转写
      （origins={'asr'}）不清 OCR 行（T07 既有语义，本模块只消费）。
    """

    resource_id: str
    frames: int
    frames_note: str | None
    coverage: str | None
    partial: bool | None
    partial_note: str | None
    retranscribe_safe: bool
    retranscribe_note: str
    job_states: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class PlaybackCheck:
    """一个 capture 的播放定位核查（Range 流支持归 mediaapi，此处只查库）。

    - ``has_media``/``media_kinds``/``media_artifacts_n``：该 capture 已
      登记的**已结算**可播放媒体（kind ∈ audio|video，与
      video.PLAYABLE_KINDS 锁步；video_cache 停靠态不计）；
    - ``duration_ms``：documents ``max(end_ms)``（复用 video.duration_ms
      ——无时间码块 → None=无有效时长）；
    - ``watch_position``：capture_progress 的 media 轨道（复用
      video.watch_position；从未保存 → None）；
    - ``seek_supported``：当前集合存在时间码块 → True（时间跳转可用）。
    """

    resource_id: str
    capture_id: str
    has_media: bool
    media_kinds: tuple[str, ...]
    media_artifacts_n: int
    duration_ms: int | None
    watch_position: WatchPosition | None
    seek_supported: bool


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------


def _id_prefix(value: str) -> str:
    """错误消息用的 id 展示前缀（前 8 位 + …；脱敏，不携带正文）。"""
    return f"{value[:_ID_PREFIX_LEN]}…"


def _parse_missing(raw: str | None) -> tuple[str, ...]:
    """captures.missing JSON 数组 → 元组，只保留字符串标记。"""
    if not raw:
        return ()
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return ()
    if not isinstance(data, list):
        return ()
    return tuple(item for item in data if isinstance(item, str))


def _hard_max_frames() -> int:
    """视觉管道的帧数硬上限（锁步引用 vision.sample，避免常量漂移）。

    局部导入保持本数据模块的 import 面轻（vision.sample 传递引入 provider
    链，纯展示不需要在模块装载期拉起）。"""
    from siftark.vision.sample import HARD_MAX_FRAMES  # 局部导入：保持数据模块 import 面轻

    return HARD_MAX_FRAMES


def _legacy_null_origin_target(conn: sqlite3.Connection, capture_id: str) -> str | None:
    """Conservatively map legacy ``origin IS NULL`` rows only with same-capture proof.

    Requires ``coverage_mode`` in ``('platform_subtitle', 'local_transcript')``
    AND verifiable same-capture evidence (transcript/subtitle artifact or
    timecoded blocks). Generic/browser scrapes stay ``source``.
    """
    cap = conn.execute(_SQL_CAPTURE_META, (capture_id,)).fetchone()
    if cap is None:
        return None
    mode = cap["coverage_mode"]
    if mode not in ("platform_subtitle", "local_transcript"):
        return None
    has_artifact = conn.execute(_SQL_TRANSCRIPT_EVIDENCE, (capture_id,)).fetchone() is not None
    has_timecode = conn.execute(_SQL_CURRENT_HAS_TIMECODE, (capture_id,)).fetchone() is not None
    if not (has_artifact or has_timecode):
        return None
    return "ai_subtitle" if mode == "platform_subtitle" else "asr"


def _current_origin_counts(conn: sqlite3.Connection, capture_id: str) -> dict[str, int]:
    """当前集合 origin → 块数（只含观察到的 origin；旧视频字幕/转写 NULL 保守归一）。"""
    observed: dict[str, int] = {}
    legacy_target: str | None = None
    legacy_checked = False
    for row in conn.execute(_SQL_CURRENT_ORIGINS, (capture_id,)).fetchall():
        raw_origin = row["origin"]
        if raw_origin is None:
            if not legacy_checked:
                legacy_target = _legacy_null_origin_target(conn, capture_id)
                legacy_checked = True
            origin = legacy_target or effective_content_origin(None)
        else:
            origin = effective_content_origin(raw_origin)
        observed[origin] = observed.get(origin, 0) + int(row["n"])
    return observed


def _display_counts(observed: dict[str, int]) -> dict[str, int]:
    """观察计数 → 展示计数：固定六键缺省 0，其余观察键按键序追加。"""
    counts = {origin: observed.get(origin, 0) for origin in _SOURCE_DISPLAY_ORIGINS}
    for origin in sorted(set(observed) - set(_SOURCE_DISPLAY_ORIGINS)):
        counts[origin] = observed[origin]
    return counts


def _dominant_origin(observed: dict[str, int]) -> str | None:
    """占比最大 origin（确定性：计数降序 → 展示键序 → 名称序；空 → None）。"""
    if not any(observed.values()):
        return None

    def rank(item: tuple[str, int]) -> tuple[int, int, str]:
        origin, n = item
        try:
            order = _SOURCE_DISPLAY_ORIGINS.index(origin)
        except ValueError:
            order = len(_SOURCE_DISPLAY_ORIGINS)
        return (-n, order, origin)

    return min(observed.items(), key=rank)[0]


def _profile_label(counts: dict[str, int], total: int) -> str | None:
    """时间码精度的一句话结论（措辞铁律：approximate 必须明示「近似」）。"""
    if total == 0:
        return None
    if counts["approximate"] > 0:
        return "含近似定位（分句近似，非逐句真实时间码）"
    if counts["exact"] == total:
        return "精确（全部块为真实时间码）"
    unmarked = counts["unknown"] + counts["missing"]
    return f"时间码精度不一（精确 {counts['exact']} 块、无精度标记 {unmarked} 块）"


# ---------------------------------------------------------------------------
# 1. 来源构成
# ---------------------------------------------------------------------------


def content_sources(conn: sqlite3.Connection, capture_id: str) -> ContentSources:
    """该 capture **当前集合**的来源构成（契约 §2.2 origin 统计）。

    只统计当前集合（CURRENT_DOCS_CONDITION_TEXT 逐字内联——重抓/重转写
    后的旧集合行不出现）；unknown capture → LookupError（id 前缀脱敏）。

    :raises LookupError: capture_id 不存在
    """
    if conn.execute(_SQL_CAPTURE_EXISTS, (capture_id,)).fetchone() is None:
        msg = f"capture 不存在: {_id_prefix(capture_id)}"
        raise LookupError(msg)
    observed = _current_origin_counts(conn, capture_id)
    counts = _display_counts(observed)
    total = sum(observed.values())
    return ContentSources(
        capture_id=capture_id,
        total_blocks=total,
        counts=counts,
        has_subtitle=(counts["manual_subtitle"] + counts["ai_subtitle"]) > 0,
        has_asr=counts["asr"] > 0,
        has_ocr=counts["ocr"] > 0,
        dominant=_dominant_origin(observed),
    )


# ---------------------------------------------------------------------------
# 2. 时间码精度画像
# ---------------------------------------------------------------------------


def timecode_profile(conn: sqlite3.Connection, capture_id: str) -> TimecodeProfile:
    """该 capture 当前集合的时间码精度画像（契约 §1.1）。

    对**有时间码**（start_ms 非空）的当前集合块读
    ``meta.timecode_precision``，聚合 ``exact/approximate/unknown/missing``
    （missing=有时间码但 meta 无该键；词表外字符串如实归 unknown）。
    无时间码块的 capture → ``total_timecoded=0``、``label=None``（不是
    异常）。unknown capture → LookupError（id 前缀脱敏）。

    :raises LookupError: capture_id 不存在
    """
    if conn.execute(_SQL_CAPTURE_EXISTS, (capture_id,)).fetchone() is None:
        msg = f"capture 不存在: {_id_prefix(capture_id)}"
        raise LookupError(msg)
    counts = {bucket: 0 for bucket in _PRECISION_BUCKETS}
    total = 0
    for row in conn.execute(_SQL_CURRENT_TIMEMETA, (capture_id,)).fetchall():
        total += 1
        value = document_metadata(row["meta"]).get("timecode_precision")
        if isinstance(value, str) and value in _PRECISION_CANONICAL:
            counts[value] += 1
        elif isinstance(value, str):
            counts["unknown"] += 1  # 词表外值：精度不可信，不猜 exact
        else:
            counts["missing"] += 1
    return TimecodeProfile(
        capture_id=capture_id,
        total_timecoded=total,
        counts=counts,
        label=_profile_label(counts, total),
    )


# ---------------------------------------------------------------------------
# 3. 补件状态
# ---------------------------------------------------------------------------


def makeup_status(
    conn: sqlite3.Connection,
    resource_id: str,
    *,
    capture_id: str | None = None,
) -> MakeupStatus:
    """该资源的补件状态（jobs + captures.missing + 来源构成综合，只读）。

    原因码（封闭集）：``no_subtitle``（无字幕/转写内容——平台无字幕停
    授权门、missing 标 transcript、或视频资源当前集合无字幕/ASR/OCR 行）、
    ``needs_file``（job 落 needs_file / 类别 needs_file）、``rate_limited``、
    ``media_missing``（capture missing 标 media_file）、``needs_login``
    （job 落 needs_login / 类别 needs_login|auth_expired）、``ytdlp_missing``、
    ``unknown``（词表外失败类别的如实兜底，detail 携带类别名）。同码去重只留首条。

    来源构成只对 ``content_type='video'`` 的资源评 no_subtitle（文章无
    字幕概念，不虚构原因）；评估对象=目标 capture（默认最新）的当前集合，
    jobs 按目标 capture 作用域过滤避免历史旧版本失败误报到已完成版本。

    :raises LookupError: resource_id 或显式 capture_id 不存在（id 前缀脱敏）
    """
    resource = conn.execute(_SQL_RESOURCE, (resource_id,)).fetchone()
    if resource is None:
        msg = f"资源不存在: {_id_prefix(resource_id)}"
        raise LookupError(msg)
    platform = resource["platform"]
    content_type = resource["content_type"]
    if capture_id is not None:
        latest = conn.execute(_SQL_CAPTURE_OF_RESOURCE, (capture_id, resource_id)).fetchone()
        if latest is None:
            msg = f"capture 不存在或不属于该资源: {_id_prefix(capture_id)}"
            raise LookupError(msg)
    else:
        latest = conn.execute(_SQL_LATEST_CAPTURE_ROW, (resource_id,)).fetchone()

    reasons: list[MakeupReason] = []
    seen: set[str] = set()

    def add(code: str, detail: str) -> None:
        if code not in seen:
            seen.add(code)
            reasons.append(MakeupReason(code=code, detail=detail))

    # a) 任务态（capture/asr/vision；按目标 capture 作用域过滤，避免历史旧失败误报）
    job_rows = (
        conn.execute(
            _SQL_MAKEUP_JOBS_SCOPED,
            (resource_id, latest["capture_id"], latest["captured_at"]),
        ).fetchall()
        if latest is not None
        else conn.execute(_SQL_MAKEUP_JOBS_UNSCOPED, (resource_id,)).fetchall()
    )
    for job in job_rows:
        kind, state, last_error = job["kind"], job["state"], job["last_error"]
        if state == "awaiting_deep_read":
            add(
                "no_subtitle",
                f"job(kind={kind}) 停靠 awaiting_deep_read：平台无字幕，等待深读授权",
            )
        elif state == "needs_file":
            add("needs_file", f"job(kind={kind}) 落 needs_file：等待用户提供媒体文件")
        elif state == "needs_login":
            add("needs_login", f"job(kind={kind}) 落 needs_login：内容在登录墙后")
        if last_error and last_error != "duplicate":
            code = _CATEGORY_TO_CODE.get(last_error, "unknown")
            add(code, f"job(kind={kind}) 失败类别 {last_error}")

    # b) 最新 capture 的 missing 标记（media_file/transcript；asr_missing_span:
    #    /vision_ocr_failed: 区间质量标记不构成补件门槛，不产出原因）
    if latest is not None:
        marks = _parse_missing(latest["missing"])
        if "media_file" in marks:
            add("media_missing", "capture missing 标记 media_file（媒体文件缺失）")
        if "transcript" in marks:
            add("no_subtitle", "capture missing 标记 transcript（转写缺失）")

        # c) 来源构成（仅视频资源）：最新 capture 当前集合无字幕/ASR/OCR 行
        if content_type == "video":
            observed = _current_origin_counts(conn, latest["capture_id"])
            has_derived = any(
                observed.get(origin, 0) > 0
                for origin in ("manual_subtitle", "ai_subtitle", "asr", "ocr")
            )
            if not has_derived:
                if not any(observed.values()):
                    add("no_subtitle", "视频资源当前集合无内容块（无字幕/转写/OCR）")
                else:
                    present = "、".join(
                        origin for origin in _SOURCE_DISPLAY_ORIGINS if observed.get(origin)
                    )
                    add("no_subtitle", f"视频资源当前集合仅 {present} 块（无字幕/转写/OCR）")

    suggestions = tuple(
        _SUGGESTION_TEXT[reason.code] for reason in reasons if reason.code in _SUGGESTION_TEXT
    )
    return MakeupStatus(
        resource_id=resource_id,
        platform=platform,
        content_type=content_type,
        latest_capture_id=None if latest is None else latest["capture_id"],
        reasons=tuple(reasons),
        suggestions=suggestions,
        can_makeup_locally=platform in PLATFORMS,
    )


# ---------------------------------------------------------------------------
# 4. 视觉抽样概览
# ---------------------------------------------------------------------------


def vision_summary(
    conn: sqlite3.Connection,
    resource_id: str,
    *,
    capture_id: str | None = None,
) -> VisionSummary | None:
    """该资源（按目标 capture，默认最新 capture）的视觉抽样概览；无视觉痕迹 → None。

    - ``frames``：目标 capture 的 artifacts(kind='frame') 计数；其它版本的帧
      单独在注记中说明，不混淆到当前版本；
    - ``coverage``：目标 capture OCR 行（origin='ocr'）start_ms 的 min–max；
    - ``partial``：frame 数 > OCR 行数 → True；无帧 → None。

    :raises LookupError: resource_id 或显式 capture_id 不存在（id 前缀脱敏）
    """
    if conn.execute(_SQL_RESOURCE, (resource_id,)).fetchone() is None:
        msg = f"资源不存在: {_id_prefix(resource_id)}"
        raise LookupError(msg)
    if capture_id is not None:
        target = conn.execute(_SQL_CAPTURE_OF_RESOURCE, (capture_id, resource_id)).fetchone()
        if target is None:
            msg = f"capture 不存在或不属于该资源: {_id_prefix(capture_id)}"
            raise LookupError(msg)
    else:
        target = conn.execute(_SQL_LATEST_CAPTURE_ROW, (resource_id,)).fetchone()

    if target is not None:
        target_cid = target["capture_id"]
        job_states = tuple(
            row["state"]
            for row in conn.execute(
                _SQL_VISION_JOBS_SCOPED,
                (resource_id, target_cid, target["captured_at"]),
            ).fetchall()
        )
        frames = int(conn.execute(_SQL_FRAMES_CAPTURE_N, (target_cid,)).fetchone()["n"])
        other_frames = int(
            conn.execute(_SQL_FRAMES_OTHER_N, (target_cid, resource_id)).fetchone()["n"]
        )
        ocr = conn.execute(_SQL_OCR_STATS_CAPTURE, (target_cid,)).fetchone()
    else:
        job_states = tuple(
            row["state"] for row in conn.execute(_SQL_VISION_JOBS_ALL, (resource_id,)).fetchall()
        )
        frames = int(conn.execute(_SQL_FRAMES_N, (resource_id,)).fetchone()["n"])
        other_frames = 0
        ocr = conn.execute(_SQL_OCR_STATS, (resource_id,)).fetchone()
    ocr_n = int(ocr["n"])
    if not job_states and frames == 0 and ocr_n == 0 and other_frames == 0:
        return None

    cap = _hard_max_frames()
    notes: list[str] = []
    if frames > cap:
        notes.append(
            f"帧数 {frames} 超过抽样硬上限 {cap}"
            f"（数据异常：管道单轮上限 {cap}，请核对 artifacts 登记）"
        )
    if other_frames > 0:
        notes.append(f"其他历史版本另有 {other_frames} 帧抽样记录")
    frames_note = "；".join(notes) if notes else None

    coverage: str | None = None
    lo, hi = ocr["lo"], ocr["hi"]
    if ocr_n > 0 and lo is not None and hi is not None and int(lo) >= 0 and int(hi) >= int(lo):
        coverage = (
            f"{format_timecode(int(lo))} 至 {format_timecode(int(hi))}（抽样帧覆盖，非逐帧）"
        )

    partial: bool | None = None
    partial_note: str | None = None
    if frames > 0:
        partial = ocr_n < frames
        if partial:
            gap = frames - ocr_n
            partial_note = (
                f"{gap} 帧无 OCR 文本行（帧上无可见文字或该帧 OCR 失败——"
                "库内无逐帧成败记录，不编造原因）"
            )

    return VisionSummary(
        resource_id=resource_id,
        frames=frames,
        frames_note=frames_note,
        coverage=coverage,
        partial=partial,
        partial_note=partial_note,
        retranscribe_safe=True,
        retranscribe_note=(
            "重转写安全：write_blocks 的 origins 作用域保证 origins={'asr'} "
            "重转写不清除 OCR 行（indexing 既有语义，本模块只读展示）"
        ),
        job_states=job_states,
    )


# ---------------------------------------------------------------------------
# 5. 播放定位核查
# ---------------------------------------------------------------------------


def playback_check(
    conn: sqlite3.Connection, resource_id: str, *, capture_id: str | None = None
) -> PlaybackCheck:
    """该资源（默认最新 capture；显式 capture_id 时按该历史版本如实工作，
    绝不隐式回退最新）的播放定位核查。

    - 媒体：该 capture 已登记 kind∈{audio,video} 的 artifacts（已结算可
      播放口径；video_cache 停靠态不计——R02-T11）；
    - 时长/续看：复用 :func:`siftark.service.video.duration_ms` 与
      :func:`siftark.service.video.watch_position`（契约口径=documents
      ``max(end_ms)``；进度损坏 ValueError 原样上抛，fail-closed 不猜）；
    - 跳转：该 capture 当前集合存在时间码块 → ``seek_supported=True``。

    :raises LookupError: 资源不存在；capture_id 给定但不存在/不属于该
        资源；capture_id=None 且该资源尚无 capture
    """
    if conn.execute(_SQL_RESOURCE, (resource_id,)).fetchone() is None:
        msg = f"资源不存在: {_id_prefix(resource_id)}"
        raise LookupError(msg)
    if capture_id is None:
        latest = conn.execute(_SQL_LATEST_CAPTURE_ROW, (resource_id,)).fetchone()
        if latest is None:
            msg = f"资源 {_id_prefix(resource_id)} 尚无 capture（无可核查的播放定位）"
            raise LookupError(msg)
        capture_id = latest["capture_id"]
    elif conn.execute(_SQL_CAPTURE_OF_RESOURCE, (capture_id, resource_id)).fetchone() is None:
        msg = f"capture 不存在或不属于该资源: {_id_prefix(capture_id)}"
        raise LookupError(msg)

    media_rows = conn.execute(_SQL_MEDIA_KINDS, (capture_id,)).fetchall()
    media_kinds = tuple(sorted(str(row["kind"]) for row in media_rows))
    media_n = sum(int(row["n"]) for row in media_rows)
    has_timecode = conn.execute(_SQL_CURRENT_HAS_TIMECODE, (capture_id,)).fetchone() is not None
    return PlaybackCheck(
        resource_id=resource_id,
        capture_id=capture_id,
        has_media=media_n > 0,
        media_kinds=media_kinds,
        media_artifacts_n=media_n,
        duration_ms=video_duration_ms(conn, capture_id),
        watch_position=video_watch_position(conn, capture_id),
        seek_supported=has_timecode,
    )
