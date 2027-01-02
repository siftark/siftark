"""中文关键词检索引擎（任务卡 P3-2）：trigram FTS（≥3 字）+ 短词 LIKE 回退 + 元数据精确通道。

设计依据（核验报告 §10 实验结论，chinese_fts_probe.json 可复现）：

- trigram 对 ≥3 字的**连续子串**查询可命中（「视频号」→ 1 行）；
- 两字中文词（「微信」/「归档」）MATCH 静默 0 行——因此通道选择必须
  **程序化判定**（:func:`_pick_channel`），不依赖调用方记得短词要走 LIKE；
- unicode61/porter 对无空格中文全文 0 命中——所以 FTS 只走 trigram
  （catalog v1 建表即 tokenize='trigram'，P3-1 触发器同步）；
- FTS5 MATCH 语法对 ``%`` ``(`` 等裸字符直接抛 syntax error——所有查询词
  一律按 phrase 双引号包裹（内部双引号翻倍转义），杜绝语法错误。

三条通道与合并规则：

1. **FTS 通道**（主）：CJK ≥3 字或非 CJK 部分 ≥3 字符的查询。MATCH 词形 =
   按空白切 token、剥掉首尾包裹类分隔符（括号/引号；% _ . - 等标识符内部
   字符保留）、滤掉 <3 字符的短 token（trigram 命不中且会因 AND 语义把
   结果清零——同样是程序化防御）、逐个 phrase 引号包裹后空格连接（FTS5
   隐式 AND）。排序 ``ORDER BY bm25(docs_fts)``（SQLite bm25 越小越好，
   实测为负值）。
2. **LIKE 通道**（回退）：两字/一字中文词、纯 ASCII 短词（型号「A5」「M3」）。
   documents.text 正文 LIKE（%/_/\\ 已转义，迁自 orchestrator 既有实现，
   语义等价）。ASCII 大小写不敏感（SQLite LIKE 默认口径，仅 ASCII）；
   中文无大小写问题。
3. **资源级元数据通道族**（R03-T09 起含个人元数据，全部资源级、命中不造
   span：doc_id=None）：

   - **来源元数据**（origins 归属 ``source``）：resources.title / author
     的 LIKE 命中 + 资源**最新 capture** 的 published_at / captured_at
     LIKE 命中（G3-1 Q-07：日期只进 front matter 不进 documents，靠
     captures 列兜底；回填纯日期与抓取带时区 ISO 子串 LIKE 两者通吃）；
   - **用户笔记**（归属 ``user_note``）：user_notes kind='note'、
     author='user'、status='active' 的 body LIKE 命中（capture 首存备注
     与 UI 手动备注同表同通道——R02「插入新行+旧行不动」追加语义下，
     每条 active 笔记行都参与默认检索，同资源多条命中取最新匹配行）；
     标签（kind='tag'）同属 ``user_note`` 归属（用户自己的整理语言）；
   - **个人命名**（归属 ``user_title``）：resource_user_state.title_override
     的 LIKE 命中（有效展示标题的覆盖半边；来源原始标题仍走来源元数据
     通道——V12 要求改名后原标题依旧可命中）。title_override 是
     last-write-wins 单值列（organize 契约），被覆盖的旧命名不可检索。

   命中 snippet：标题=标题本身（作者 → 「作者：×」、标签 → 「标签：×」、
   日期 → 「发布于 ×」/「归档于 ×」、笔记 → 「笔记：×」、个人命名 →
   「个人命名：×」）、score=0.6——仅元数据命中，不冒充正文证据。每条
   命中携带 ``origin``（契约 §2.2 来源类别：正文=documents.origin、
   来源元数据='source'、笔记/标签='user_note'、个人命名='user_title'）。

**origins 路由**（R03-T09 假门重构）：``scope.origins`` 显式时不再整体
停用资源级通道，按归属路由——含 ``source`` 才查标题/作者/日期；含
``user_note`` 才查笔记/标签；含 ``user_title`` 才查个人命名；混合=并集。
``scope=None``（legacy filters 路径）= 全通道。

合并去重：doc 级（FTS/LIKE 正文命中按 doc_id 天然唯一）；元数据族按
资源补尾且**只保留正文零命中的资源**（与 P1 时代 LIKE 检索的标题路语义
等价迁移：正文已命中的资源不重复计元数据行），每资源至多一条（优先级
user_note > user_title > 标题/作者 > 标签 > 日期——本卡目标「用自己的
语言能找回资料」，用户自己的话优先展示）。FTS/LIKE 优先排序、metadata
补尾。

score 口径（诚实标注，不冒充语义相似度）：

- FTS：``1/(1+rank)``，rank = 该命中在本轮 FTS 结果里的 0 基位次
  （第 1 名 1.0、第 2 名 0.5、……）。只表达 bm25 的**相对排序**，
  不是语义相似度——SQLite bm25 原始值越小越好且实测为负，位次归一
  免去 sign/量纲歧义；
- LIKE：固定 0.5（子串命中，无评分依据）；
- metadata：固定 0.6（仅元数据命中，无评分依据）。

三种分不混装：mode 字段注明本轮实际生效的通道组合。
"""

from __future__ import annotations

import sqlite3
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from siftark.catalog.evidence import (
    SOURCE_TITLE_SQL,
    TEXT_CAPTURE_SQL,
    safe_document_text,
)
from siftark.contracts import effective_content_origin
from siftark.search.scope import (
    _SELECTED_CAPTURE_JSON_SQL,
    _SELECTED_CAPTURE_SQL,
    SearchScope,
    resolve_selected_capture_filter,
    scope_where,
    selected_capture_ids,
)

__all__ = [
    "LIKE_CHANNEL_SCORE",
    "MAX_HITS_PER_RESOURCE",
    "MAX_QUERY_CHARS",
    "MAX_TOTAL_HITS",
    "METADATA_CHANNEL_SCORE",
    "SEARCH_FILTER_KEYS",
    "SNIPPET_MAX_CHARS",
    "KeywordHit",
    "KeywordOutcome",
    "explain_channel",
    "search_keyword",
]

#: 每资源最多命中段数 / 总命中上限 / 片段字符上限（D7：只返回片段；
#: 单一事实来源，service 层从这里取值再传回）
MAX_HITS_PER_RESOURCE = 3
MAX_TOTAL_HITS = 50
SNIPPET_MAX_CHARS = 200

#: 查询串长度上限：超长截断（防粘贴整段正文当查询词拖垮 LIKE 扫描）
MAX_QUERY_CHARS = 64

#: filters 白名单（§6 search_library；platform/content_type 精确匹配 resources 列）
SEARCH_FILTER_KEYS: frozenset[str] = frozenset({"platform", "content_type"})

#: LIKE / metadata 通道固定分（口径见模块 docstring）
LIKE_CHANNEL_SCORE = 0.5
METADATA_CHANNEL_SCORE = 0.6

#: CJK 统一表意区段（基本区 + 扩展 A + 兼容区），用于通道判定的汉字计数
_CJK_RANGES: tuple[tuple[int, int], ...] = (
    (0x3400, 0x4DBF),
    (0x4E00, 0x9FFF),
    (0xF900, 0xFAFF),
)

_LIKE_ESCAPE = "\\"
_SQL_ESCAPE = "ESCAPE '\\'"


@dataclass(frozen=True)
class KeywordHit:
    """一条关键词命中（引擎层结构；service 层映射为 SearchHit）。

    ``doc_id``/``capture_id`` 仅正文通道有值；资源级元数据族命中为 None
    （标题命中不造 span）。``channel`` 注明该命中来自哪条通道
    （'fts' | 'like' | 'metadata' | 'user_note' | 'user_title'），供 debug
    与测试断言。``origin`` 是契约 §2.2 来源类别（正文=documents.origin、
    来源元数据='source'、笔记/标签='user_note'、个人命名='user_title'）；
    ``locator`` 仅 user_note 通道有值（=note_id，QA 证据全文回读用）。
    """

    doc_id: str | None
    resource_id: str
    capture_id: str | None
    title: str | None
    platform: str | None
    content_type: str | None
    coverage: str | None
    snippet: str
    score: float
    channel: str
    origin: str = "source"
    locator: str | None = None
    kind: str | None = None


@dataclass(frozen=True)
class KeywordOutcome:
    """检索结果：hits（截断后展示）+ total（截断前命中总数）+ mode + 注记。

    ``mode``：'fts' / 'like'（纯正文通道）| 'metadata'（仅元数据命中）|
    'mixed'（正文 + 元数据）。空查询固定 'like'（无通道实际执行）。
    ``note``：净化旁注（超长截断 / 空查询）。
    """

    hits: tuple[KeywordHit, ...]
    total: int
    mode: str
    note: str | None = None


# ---------------------------------------------------------------------------
# 通道判定（程序化，不靠调用方——§10.1 两字词静默 0 行的教训）
# ---------------------------------------------------------------------------


def _cjk_count(text: str) -> int:
    """查询里的 CJK 汉字数（通道判定依据）。"""
    return sum(1 for ch in text if any(low <= ord(ch) <= high for low, high in _CJK_RANGES))


def _pick_channel(query: str) -> str:
    """通道判定：CJK ≥3 字或非 CJK 部分 ≥3 字符 → 'fts'；否则 'like'。

    - 「微信」（2 汉字）→ like（trigram 对 2 字 MATCH 静默 0 行）；
    - 「A5」「M3」（纯 ASCII 短型号）→ like（不足一个 trigram）；
    - 「视频号归档」（≥3 汉字）→ fts；
    - 「v2.11.3」（0 汉字但非 CJK 部分 ≥3 字符）→ fts（trigram 对 ASCII
      子串同样可命中）；
    - 混合词按 CJK 数判定：「微信v2」（2 汉字 + 2 ASCII）→ like。
    """
    cjk = _cjk_count(query)
    if cjk >= 3 or len(query) - cjk >= 3:
        return "fts"
    return "like"


#: token 首尾只剥「包裹类」分隔符；% _ . - + 等标识符内部字符保留
# （「50%」剥掉 % 会丢命中，「X-100」「v2.11.3」同理不能动中间字符）
_TOKEN_EDGE_DELIMS = "()[]{}<>«»「」『』【】《》“”‘’\"'`"


def _trim_token(token: str) -> str:
    """剥掉 token 首尾的包裹类分隔符（括号/引号），保留内部与 % _ . - 等字符。

    用户粘贴「Caddy (v2.11.3)」时，空白切分得到的 ``(v2.11.3)`` 若不剥
    边缘括号，phrase 会连括号一起当子串要求，白白丢失命中。phrase 引号
    本身已保证 MATCH 语法安全（% 裸串炸语法、加引号不炸），剥边纯粹为
    命中质量。
    """
    return token.strip(_TOKEN_EDGE_DELIMS)


def _match_tokens(query: str) -> list[str]:
    """查询 → 可进 MATCH 的 token 列表（空白切分 + 剥边缘标点 + 滤短词）。

    <3 字符的 token 一律不进 MATCH：trigram 对其静默 0 行，且 FTS5 隐式
    AND 会把整轮结果清零（「Caddy v2 教程」里的「v2」「教程」）。
    """
    tokens: list[str] = []
    for raw in query.split():
        token = _trim_token(raw)
        if len(token) >= 3:
            tokens.append(token)
    return tokens


def _fts_match_expr(query: str) -> str | None:
    """查询 → FTS5 MATCH 表达式；无 ≥3 字符 token 时返回 None（降级 LIKE）。

    每个 token 按 phrase 双引号包裹（内部 ``"`` 翻倍转义），空格连接 =
    FTS5 隐式 AND。**trigram 对 ≥3 字中文连续子串直接可用原文**，无需
    额外切词；含空格/英文/标点的混合词经此转义后不会触发 MATCH 语法错误。
    """
    tokens = _match_tokens(query)
    if not tokens:
        return None
    return " ".join('"' + token.replace('"', '""') + '"' for token in tokens)


def explain_channel(query: str) -> str:
    """给人看的通道判定说明（CLI debug 用；与 search_keyword 同一套规则）。"""
    stripped = (query or "").strip()
    if not _has_significant(stripped):
        return "空：查询为空或仅标点 → 空 Outcome"
    channel = _pick_channel(stripped)
    cjk = _cjk_count(stripped)
    if channel == "like":
        return (
            f"like：CJK {cjk} 字且总长 {len(stripped)} 字符 <3 → "
            "LIKE 子串回退（trigram 对短词静默 0 行）"
        )
    kept = _match_tokens(stripped)
    dropped = [t for t in stripped.split() if _trim_token(t) not in kept]
    expr = _fts_match_expr(stripped)
    if expr is None:
        return (
            f"fts→like 降级：CJK {cjk} 字，但拆分后无 ≥3 字符 token"
            f"（短 token: {dropped}）→ LIKE 子串回退"
        )
    note = f"；短 token 不进 MATCH: {dropped}" if dropped else ""
    return (
        f"fts：CJK {cjk} 字 ≥3（或非 CJK 部分 ≥3 字符）→ trigram FTS 主通道；"
        f"MATCH 词形: {expr}{note}"
    )


# ---------------------------------------------------------------------------
# 片段与 LIKE 转义（迁自 orchestrator，语义等价）
# ---------------------------------------------------------------------------


def _escape_like(text: str) -> str:
    """转义 LIKE 通配符（% _ \\），配合 ``ESCAPE '\\'`` 使用。"""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _snippet_locate(text: str, candidates: Sequence[str]) -> int:
    """命中定位：candidates 里第一个在 text 中出现的词（大小写不敏感，找不到取段首 0）。

    FTS 通道先试整串原词（instr 语义），再按 token 长度降序试（trigram
    分词差异兜底）；LIKE 通道 candidates 只含整串原词。
    """
    low_text = text.lower()
    for needle in candidates:
        pos = low_text.find(needle.lower())
        if pos >= 0:
            return pos
    return 0


_SANITIZE_FN = None


def _sanitize_text(text: str) -> str:
    global _SANITIZE_FN
    if _SANITIZE_FN is None:
        # Lazy import avoids package __init__ cycle: export.__init__ -> service -> search.keyword.
        from siftark.export.public_text import sanitize_urls_in_text

        _SANITIZE_FN = sanitize_urls_in_text
    return _SANITIZE_FN(text)


def _clean_opt_title(value: str | None) -> str | None:
    if not isinstance(value, str) or not value:
        return value
    return _sanitize_text(value)


def _snippet_from_clean(cleaned: str, candidates: Sequence[str]) -> str:
    """命中位置前后共 ≤ SNIPPET_MAX_CHARS 字符的窗口（对已脱敏文本切片后再二次脱敏）。"""
    pos = _snippet_locate(cleaned, candidates)
    start = max(0, pos - 60)
    end = min(len(cleaned), pos + 140)
    window = cleaned[start:end][:SNIPPET_MAX_CHARS]
    return _sanitize_text(window)[:SNIPPET_MAX_CHARS]


def _snippet(text: str, candidates: Sequence[str]) -> str:
    """命中位置前后共 ≤ SNIPPET_MAX_CHARS 字符的窗口（D7 片段纪律；截断前先脱敏 URL）。"""
    return _snippet_from_clean(_sanitize_text(text), candidates)


def _has_significant(query: str) -> bool:
    """查询是否含有效字符（字母/数字/汉字/Emoji 符号；纯标点与空白不算）。"""
    return any(ch.isalnum() or unicodedata.category(ch) == "So" for ch in query)


def _short_tokens(query: str) -> list[str]:
    """提取被 FTS trigram 跳过的 <3 字符有效 token（如 '微信'、'AI'、'v2'）。"""
    shorts: list[str] = []
    for raw in query.split():
        token = _trim_token(raw)
        if token and len(token) < 3 and _has_significant(token) and token not in shorts:
            shorts.append(token)
    return shorts


def _ci_contains(haystack: str, needle: str) -> bool:
    """大小写不敏感的包含判断（对齐 SQLite LIKE 的 ASCII 不敏感口径）。"""
    return needle.lower() in haystack.lower()


def _ci_contains_all(haystack: str, needles: Sequence[str]) -> bool:
    """大小写不敏感的多词全包含判断（AND 语义）。"""
    low = haystack.lower()
    return all(n.lower() in low for n in needles)


def _query_tokens(query: str) -> list[str]:
    """按空白拆出全部有效 token（去边缘包裹符、保序去重）。"""
    tokens: list[str] = []
    for raw in query.split():
        token = _trim_token(raw)
        if token and _has_significant(token) and token not in tokens:
            tokens.append(token)
    return tokens


def _and_like_clause(column: str, tokens: Sequence[str]) -> tuple[str, list[str]]:
    """构造 ``col LIKE ? ESCAPE '\\' AND ...`` 固定占位符片段与绑定参数。"""
    clause = " AND ".join(f"{column} LIKE ? {_SQL_ESCAPE}" for _ in tokens)
    params = [f"%{_escape_like(tok)}%" for tok in tokens]
    return clause, params


_QUOTE_CHARS = frozenset('"\'“”‘’「」『』《》')


def _is_cjk_char(ch: str) -> bool:
    code = ord(ch)
    return any(low <= code <= high for low, high in _CJK_RANGES)


def _cjk_only_run(token: str) -> bool:
    return bool(token) and all(_is_cjk_char(ch) for ch in token)


def _unspaced_cjk_non_overlapping(token: str) -> list[str]:
    """把 ≥5 字无空格 CJK 词切为 2 字非重叠段（奇数长度末段取末 2 字）。"""
    segs: list[str] = []
    n = len(token)
    i = 0
    while i + 2 <= n:
        seg = token[i : i + 2]
        if seg not in segs:
            segs.append(seg)
        i += 2
    if n % 2 == 1:
        tail = token[-2:]
        if tail not in segs:
            segs.append(tail)
    return segs


def _unspaced_cjk_bigrams(token: str) -> list[str]:
    return [token[i : i + 2] for i in range(len(token) - 1)]


def _cjk_phrase_matches(text: str, cjk_tokens: Sequence[str], other_tokens: Sequence[str]) -> int:
    """校验候选文本是否满足无空格 CJK 短语回退条件，返回命中 bigram 数（0=不匹配）。"""
    low = text.lower()
    if any(tok.lower() not in low for tok in other_tokens):
        return 0
    score = 0
    for tok in cjk_tokens:
        unique_chars = set(tok)
        if not all(ch in text for ch in unique_chars):
            return 0
        bigrams = _unspaced_cjk_bigrams(tok)
        matched = sum(1 for bg in bigrams if bg in text)
        min_needed = (len(bigrams) + 1) // 2  # ceil((L - 1) / 2)
        if matched < min_needed:
            return 0
        score += matched
    return score


def _filter_sql(filters: Mapping[str, str]) -> tuple[str, list[str]]:
    """filters → SQL 片段与参数（platform/content_type 精确匹配 resources 列）。

    引用别名固定为 ``r``（resources），三条通道的查询里 resources 都以
    ``r`` 为别名。
    """
    parts: list[str] = []
    params: list[str] = []
    for key in sorted(filters):
        parts.append(f"r.{key} = ?")
        params.append(filters[key])
    return (f"AND {' '.join(parts)}" if parts else "", params)


def _validate_filters(filters: Mapping[str, str] | None) -> dict[str, str]:
    """filters 白名单校验（错误文案与 P1 时代 service.search 逐字一致）。"""
    clean: dict[str, str] = dict(filters) if filters else {}
    unknown = set(clean) - SEARCH_FILTER_KEYS
    if unknown:
        msg = (
            f"不支持的 filter 键: {', '.join(sorted(unknown))}；"
            "Phase 1 只支持 platform/content_type"
        )
        raise ValueError(msg)
    return clean


# ---------------------------------------------------------------------------
# 三条通道的 SQL（{{extra_where}} 由 _filter_sql 填充）
# ---------------------------------------------------------------------------

#: R02-T06 当前版本范围：正文通道默认只检每资源**最新有 span 的 capture**
#: （=契约 §1.3 tier-1「当前可读版本」；include_history=True 时不加）。
#: 一次构建当前 capture 集合，避免每个候选段落重复全表扫描。
#: TRIM 仍只剥空格，日期与 capture_id 的并列顺序保持原判据。
_CURRENT_VERSION_SQL = _SELECTED_CAPTURE_SQL
_CURRENT_VERSION_LEGACY_SQL = (
    " AND d.capture_id IN (SELECT capture_id FROM ("
    " SELECT c2.capture_id, ROW_NUMBER() OVER (PARTITION BY c2.resource_id"
    " ORDER BY c2.captured_at DESC, c2.capture_id DESC) AS selected_rank"
    " FROM captures c2 WHERE c2.coverage_mode IS NOT 'image_content'"
    " AND c2.capture_id IN ("
    " SELECT d2.capture_id FROM documents d2 WHERE TRIM(d2.text) <> '')"
    ") WHERE selected_rank = 1)"
)


def _derived_sets_ready(conn: sqlite3.Connection) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'derived_sets'"
        ).fetchone()
        is not None
    )


def _origin_select_sql(conn: sqlite3.Connection) -> str:
    """正文通道 SELECT 的 v5 块列（固定字面量二选一）。

    documents.origin/meta/kind/derivation_id 是 v5 新列——v5 库全部返回，
    供跨块 split 脱敏与 origin 归一使用；v1-v4 旧库回退为 NULL。
    """
    cols = {
        str(r["name"])
        for r in conn.execute(
            "SELECT name FROM pragma_table_info('documents') "
            "WHERE name IN ('origin', 'meta', 'kind', 'derivation_id')"
        ).fetchall()
    }
    if cols == {"origin", "meta", "kind", "derivation_id"}:
        return "d.origin, d.meta, d.kind, d.derivation_id"
    if "origin" in cols:
        return "d.origin, NULL AS meta, NULL AS kind, NULL AS derivation_id"
    return "NULL AS origin, NULL AS meta, NULL AS kind, NULL AS derivation_id"


_FTS_BODY_SQL = f"""
SELECT d.doc_id, d.capture_id, d.text, d.ord, {{origin_select}},
       r.resource_id, {SOURCE_TITLE_SQL} AS title, r.platform, r.content_type,
       c.coverage_mode,
       bm25(docs_fts) AS rank
FROM docs_fts
JOIN documents d ON d.rowid = docs_fts.rowid
JOIN captures c ON c.capture_id = d.capture_id
JOIN resources r ON r.resource_id = c.resource_id
WHERE docs_fts MATCH ?
  {{extra_where}}
ORDER BY rank, r.resource_id, d.ord IS NULL, d.ord, d.doc_id
"""

_LIKE_BODY_SQL = f"""
SELECT d.doc_id, d.capture_id, d.text, d.ord, {{origin_select}},
       r.resource_id, {SOURCE_TITLE_SQL} AS title, r.platform, r.content_type,
       c.coverage_mode
FROM documents d
JOIN captures c ON c.capture_id = d.capture_id
JOIN resources r ON r.resource_id = c.resource_id
WHERE ({{like_where}}) {{extra_where}}
ORDER BY r.resource_id, d.ord IS NULL, d.ord, d.doc_id
"""

_METADATA_SQL = f"""
SELECT r.resource_id, {SOURCE_TITLE_SQL} AS title, r.author, r.platform, r.content_type,
       (SELECT c.coverage_mode FROM captures c WHERE c.resource_id = r.resource_id
        ORDER BY c.captured_at DESC, c.capture_id DESC LIMIT 1) AS coverage_mode
FROM resources r
WHERE (({{title_where}}) OR ({{author_where}}))
  {{extra_where}}
ORDER BY r.resource_id
"""

_TAG_SQL = """
SELECT n.resource_id, n.body,
       r.title, r.platform, r.content_type,
       (SELECT c.coverage_mode FROM captures c WHERE c.resource_id = r.resource_id
        ORDER BY c.captured_at DESC, c.capture_id DESC LIMIT 1) AS coverage_mode
FROM user_notes n
JOIN resources r ON r.resource_id = n.resource_id
WHERE n.kind = 'tag' {tag_status_where} AND ({tag_where})
  {extra_where}
ORDER BY n.resource_id, n.note_id
"""

#: 日期通道：只看资源**最新 capture**（与 coverage_mode 子查询同一「最新」
#: 判据：captured_at DESC, capture_id DESC）的两列日期——旧 capture 的日期不参与
_DATE_SQL = f"""
SELECT r.resource_id, {SOURCE_TITLE_SQL} AS title, r.platform, r.content_type,
       c.coverage_mode, c.published_at, c.captured_at
FROM resources r
JOIN captures c ON c.capture_id = (
  SELECT c2.capture_id FROM captures c2
  WHERE c2.resource_id = r.resource_id
  ORDER BY c2.captured_at DESC, c2.capture_id DESC
  LIMIT 1
)
WHERE (c.published_at LIKE ? {_SQL_ESCAPE} OR c.captured_at LIKE ? {_SQL_ESCAPE})
  {{extra_where}}
ORDER BY r.resource_id
"""


def _user_meta_schema_ready(conn: sqlite3.Connection) -> tuple[bool, bool]:
    """个人元数据通道的 schema 前置探测（legacy 路径的旧库兼容，R03-T09）。

    返回 ``(note_ready, title_ready)``：

    - ``note_ready``：user_notes 已有 v5 协作列（author/status）——笔记
      通道的过滤依赖这两列；
    - ``title_ready``：resource_user_state 表存在（v4）——个人命名通道
      的数据面。

    未迁移旧库（v1-v3）经 legacy filters 路径检索时**跳过**对应个人通道
    （旧库本无该数据面，跳过即无信息可丢），来源元数据/标签/日期通道
    照常——与 v1 时代行为一致。scope 路径在更早的 scope_where 就引用
    v4/v5 表（T08 已声明旧库不在 scope 支持面），不在此处理。
    """
    note_cols = conn.execute(
        "SELECT COUNT(*) AS n FROM pragma_table_info('user_notes')"
        " WHERE name IN ('author', 'status')"
    ).fetchone()
    note_ready = note_cols is not None and int(note_cols["n"]) == 2
    title_ready = (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'resource_user_state'"
        ).fetchone()
        is not None
    )
    return note_ready, title_ready


#: 用户笔记通道（R03-T09，origins 归属 user_note）：kind='note' 的 active
#: 用户行（capture 首存备注与 UI 手动备注同表）。R02 冻结语义「插入新行+
#: 旧行不动」下没有 superseded 类——全部 active 行参与默认检索（V12 反例
#: 的 capture_note 是较早行，仍须可搜）；同资源多条命中取**最新匹配行**
#: （created_at/note_id 降序，与 notes.latest_note 同判据）。agent 建议行
#: （author='agent'/status≠'active'）永不进检索（契约 §2.2 agent_suggestion
#: 默认不进检索）
_NOTE_SQL = """
SELECT n.note_id, n.resource_id, n.body,
       r.title, r.platform, r.content_type,
       (SELECT c.coverage_mode FROM captures c WHERE c.resource_id = r.resource_id
        ORDER BY c.captured_at DESC, c.capture_id DESC LIMIT 1) AS coverage_mode
FROM user_notes n
JOIN resources r ON r.resource_id = n.resource_id
WHERE n.kind = 'note' AND n.author = 'user' AND n.status = 'active'
  AND ({note_where})
  {extra_where}
ORDER BY n.resource_id, n.created_at DESC, n.note_id DESC
"""

#: 个人命名通道（R03-T09，origins 归属 user_title）：title_override 单值列
#: （last-write-wins——被覆盖的旧命名无处可查，不进任何通道）；仅覆盖值
#: 参与本通道，来源原始标题仍走 _METADATA_SQL（V12：改名后原标题可命中）
_TITLE_OVERRIDE_SQL = """
SELECT us.resource_id, us.title_override,
       r.title, r.platform, r.content_type,
       (SELECT c.coverage_mode FROM captures c WHERE c.resource_id = r.resource_id
        ORDER BY c.captured_at DESC, c.capture_id DESC LIMIT 1) AS coverage_mode
FROM resource_user_state us
JOIN resources r ON r.resource_id = us.resource_id
WHERE ({title_override_where})
  {extra_where}
ORDER BY us.resource_id
"""


def _body_rows(
    conn: sqlite3.Connection,
    *,
    engine: str,
    match_expr: str,
    like_tokens: Sequence[str],
    short_tokens: Sequence[str] = (),
    extra_where: str,
    extra_params: list[str],
) -> list[sqlite3.Row]:
    """正文通道行（FTS 或 LIKE；engine='fts' 时 match_expr 必非空——防御断言）。"""
    origin_select = _origin_select_sql(conn)
    extra_where += TEXT_CAPTURE_SQL
    if engine == "fts":
        assert match_expr, "FTS 分支对 <3 字符查询 unreachable（通道选择已挡住）"
        short_params: list[str] = []
        for tok in short_tokens:
            extra_where += f" AND d.text LIKE ? {_SQL_ESCAPE}"
            short_params.append(f"%{_escape_like(tok)}%")
        return conn.execute(
            _FTS_BODY_SQL.format(extra_where=extra_where, origin_select=origin_select),
            (match_expr, *extra_params, *short_params),
        ).fetchall()
    like_where, like_params = _and_like_clause("d.text", like_tokens)
    return conn.execute(
        _LIKE_BODY_SQL.format(
            like_where=like_where,
            extra_where=extra_where,
            origin_select=origin_select,
        ),
        (*like_params, *extra_params),
    ).fetchall()


def _unspaced_cjk_fallback_rows(
    conn: sqlite3.Connection,
    stripped: str,
    *,
    extra_where: str,
    extra_params: list[str],
) -> tuple[list[sqlite3.Row], list[str]]:
    """无空格长 CJK 查询（len ≥ 5，无引号锚定）在 FTS 零命中时的 2-gram 拆分回退。"""
    if any(ch in _QUOTE_CHARS for ch in stripped):
        return [], []
    tokens = _query_tokens(stripped)
    long_cjk = [tok for tok in tokens if _cjk_only_run(tok) and len(tok) >= 5]
    if not long_cjk:
        return [], []
    other_tokens = [tok for tok in tokens if tok not in long_cjk]
    # 1) 非重叠 2-gram AND（如「纸燕本地搜索」→ ['纸燕', '本地', '搜索']）
    and_parts: list[str] = list(other_tokens)
    for tok in long_cjk:
        for seg in _unspaced_cjk_non_overlapping(tok):
            if seg not in and_parts:
                and_parts.append(seg)
    rows = _body_rows(
        conn,
        engine="like",
        match_expr="",
        like_tokens=and_parts,
        extra_where=extra_where,
        extra_params=extra_params,
    )
    if rows:
        return rows, and_parts

    # 2) 词界跨 2-gram 兜底（如「纸燕知识库检索」含 3 字词「知识库」）：
    # SQL 先用每段首尾 2 字 AND 收窄候选，再用字符全覆盖 + 半数以上 bigram 命中过滤。
    edge_parts: list[str] = list(other_tokens)
    for tok in long_cjk:
        for edge in (tok[:2], tok[-2:]):
            if edge not in edge_parts:
                edge_parts.append(edge)
    candidates = _body_rows(
        conn,
        engine="like",
        match_expr="",
        like_tokens=edge_parts,
        extra_where=extra_where,
        extra_params=extra_params,
    )
    scored: list[tuple[int, sqlite3.Row]] = []
    for row in candidates:
        overlap = _cjk_phrase_matches(str(row["text"] or ""), long_cjk, other_tokens)
        if overlap > 0:
            scored.append((overlap, row))
    if not scored:
        return [], []
    scored.sort(
        key=lambda item: (
            -item[0],
            str(item[1]["resource_id"]),
            item[1]["ord"] is None,
            item[1]["ord"] if item[1]["ord"] is not None else 0,
            str(item[1]["doc_id"]),
        )
    )
    bigrams = [bg for t in long_cjk for bg in _unspaced_cjk_bigrams(t)]
    snippet_terms = list(dict.fromkeys([*other_tokens, *bigrams]))
    return [row for _, row in scored], snippet_terms


@dataclass(frozen=True)
class _KeywordCandidate:
    """Internal lightweight search candidate before title/snippet hydration."""

    doc_id: str | None
    resource_id: str
    capture_id: str | None
    raw_title: str | None
    platform: str | None
    content_type: str | None
    coverage: str | None
    score: float
    channel: str
    origin: str
    kind: str
    locator: str | None = None
    row: sqlite3.Row | None = None
    raw_value: str | None = None
    candidates: tuple[str, ...] = ()


@dataclass(frozen=True)
class _KeywordCandidateOutcome:
    hits: tuple[_KeywordCandidate, ...]
    total: int
    mode: str
    note: str | None = None
    selected_json: str | None = None
    selected_ids: frozenset[str] | None = None


def _metadata_candidate(row: sqlite3.Row, match_tokens: Sequence[str]) -> _KeywordCandidate | None:
    """标题/作者命中行 → 轻量候选（标题优先；都不含原词返回 None）。"""
    if row["title"] is not None and _ci_contains_all(row["title"], match_tokens):
        kind, raw_value = "title", row["title"]
    elif row["author"] is not None and _ci_contains_all(row["author"], match_tokens):
        kind, raw_value = "author", row["author"]
    else:
        return None
    return _KeywordCandidate(
        doc_id=None,
        resource_id=row["resource_id"],
        capture_id=None,
        raw_title=row["title"],
        platform=row["platform"],
        content_type=row["content_type"],
        coverage=row["coverage_mode"],
        score=METADATA_CHANNEL_SCORE,
        channel="metadata",
        origin="source",
        kind=kind,
        raw_value=raw_value,
    )


def _tag_candidate(row: sqlite3.Row) -> _KeywordCandidate:
    """标签命中行 → 轻量候选（资源列由 JOIN 带齐）。"""
    return _KeywordCandidate(
        doc_id=None,
        resource_id=row["resource_id"],
        capture_id=None,
        raw_title=row["title"],
        platform=row["platform"],
        content_type=row["content_type"],
        coverage=row["coverage_mode"],
        score=METADATA_CHANNEL_SCORE,
        channel="metadata",
        origin="user_note",
        kind="tag",
        raw_value=row["body"],
    )


def _note_candidate(row: sqlite3.Row) -> _KeywordCandidate:
    """用户笔记命中行 → 轻量候选（locator=note_id 供 QA 全文回读）。"""
    return _KeywordCandidate(
        doc_id=None,
        resource_id=row["resource_id"],
        capture_id=None,
        raw_title=row["title"],
        platform=row["platform"],
        content_type=row["content_type"],
        coverage=row["coverage_mode"],
        score=METADATA_CHANNEL_SCORE,
        channel="user_note",
        origin="user_note",
        kind="note",
        locator=row["note_id"],
        raw_value=row["body"],
    )


def _user_title_candidate(row: sqlite3.Row) -> _KeywordCandidate:
    """个人命名命中行 → 轻量候选（title_override 单值列，locator=None）。"""
    return _KeywordCandidate(
        doc_id=None,
        resource_id=row["resource_id"],
        capture_id=None,
        raw_title=row["title"],
        platform=row["platform"],
        content_type=row["content_type"],
        coverage=row["coverage_mode"],
        score=METADATA_CHANNEL_SCORE,
        channel="user_title",
        origin="user_title",
        kind="user_title",
        raw_value=row["title_override"],
    )


def _date_candidate(row: sqlite3.Row, query: str) -> _KeywordCandidate | None:
    """最新 capture 日期命中行 → 轻量候选（发布优先于归档）。"""
    if row["published_at"] is not None and _ci_contains(row["published_at"], query):
        kind, raw_value = "published_at", row["published_at"]
    elif row["captured_at"] is not None and _ci_contains(row["captured_at"], query):
        kind, raw_value = "captured_at", row["captured_at"]
    else:
        return None
    return _KeywordCandidate(
        doc_id=None,
        resource_id=row["resource_id"],
        capture_id=None,
        raw_title=row["title"],
        platform=row["platform"],
        content_type=row["content_type"],
        coverage=row["coverage_mode"],
        score=METADATA_CHANNEL_SCORE,
        channel="metadata",
        origin="source",
        kind=kind,
        raw_value=raw_value,
    )


def _hydrate_keyword_candidate(
    conn: sqlite3.Connection, candidate: _KeywordCandidate
) -> KeywordHit:
    """Hydrate and redact a single selected keyword candidate."""
    doc_kind: str | None = None
    if candidate.kind == "body":
        assert candidate.row is not None
        snippet = _snippet_from_clean(safe_document_text(conn, candidate.row), candidate.candidates)
        try:
            raw_kind = candidate.row["kind"]
        except (KeyError, IndexError):
            raw_kind = None
        doc_kind = str(raw_kind) if raw_kind else "paragraph"
    elif candidate.kind == "note":
        snippet = _sanitize_text(
            f"笔记：{_sanitize_text(candidate.raw_value or '')}"[:SNIPPET_MAX_CHARS]
        )[:SNIPPET_MAX_CHARS]
    elif candidate.kind == "user_title":
        snippet = _sanitize_text(
            f"个人命名：{_sanitize_text(candidate.raw_value or '')}"[:SNIPPET_MAX_CHARS]
        )[:SNIPPET_MAX_CHARS]
    elif candidate.kind == "title":
        snippet = _sanitize_text(
            _sanitize_text(candidate.raw_value or "")[:SNIPPET_MAX_CHARS]
        )[:SNIPPET_MAX_CHARS]
    elif candidate.kind == "author":
        snippet = _sanitize_text(
            f"作者：{_sanitize_text(candidate.raw_value or '')}"[:SNIPPET_MAX_CHARS]
        )[:SNIPPET_MAX_CHARS]
    elif candidate.kind == "tag":
        snippet = _sanitize_text(
            f"标签：{_sanitize_text(candidate.raw_value or '')}"[:SNIPPET_MAX_CHARS]
        )[:SNIPPET_MAX_CHARS]
    elif candidate.kind == "published_at":
        snippet = f"发布于 {candidate.raw_value}"[:SNIPPET_MAX_CHARS]
    elif candidate.kind == "captured_at":
        snippet = f"归档于 {candidate.raw_value}"[:SNIPPET_MAX_CHARS]
    else:
        msg = f"未知候选类型: {candidate.kind!r}"
        raise ValueError(msg)
    return KeywordHit(
        doc_id=candidate.doc_id,
        resource_id=candidate.resource_id,
        capture_id=candidate.capture_id,
        title=_clean_opt_title(candidate.raw_title),
        platform=candidate.platform,
        content_type=candidate.content_type,
        coverage=candidate.coverage,
        snippet=snippet,
        score=candidate.score,
        channel=candidate.channel,
        origin=candidate.origin,
        locator=candidate.locator,
        kind=doc_kind,
    )


def _search_keyword_candidates(
    conn: sqlite3.Connection,
    query: str,
    *,
    limit_per_resource: int = MAX_HITS_PER_RESOURCE,
    total_limit: int | None = MAX_TOTAL_HITS,
    filters: Mapping[str, str] | None = None,
    include_history: bool = False,
    scope: SearchScope | None = None,
    selected_json: str | None = None,
) -> _KeywordCandidateOutcome:
    """Two-phase phase 1: rank, dedup, and slice keyword candidates without redaction."""
    if scope is not None:
        if filters:
            msg = "scope 与 filters 不能同时提供（platform/content_type 请并入 scope）"
            raise ValueError(msg)
        if include_history:
            msg = "scope 与 include_history 不能同时提供（历史范围用 scope.history 表达）"
            raise ValueError(msg)
        docs_where, res_where, scope_params = scope_where(scope)
        extra_where = ""
        extra_params: list[str] = []
    else:
        clean_filters = _validate_filters(filters)
        extra_where, extra_params = _filter_sql(clean_filters)
        docs_where = extra_where
        res_where = extra_where
        scope_params = extra_params

    stripped = (query or "").strip()
    notes: list[str] = []
    if len(stripped) > MAX_QUERY_CHARS:
        notes.append(f"查询超长截断：{len(stripped)} → {MAX_QUERY_CHARS} 字符")
        stripped = stripped[:MAX_QUERY_CHARS]
    if not _has_significant(stripped):
        notes.append("查询为空或仅标点")
        return _KeywordCandidateOutcome(
            (), 0, "like", note="；".join(notes) or None, selected_json=selected_json
        )

    selected_ids: frozenset[str] | None = None
    if scope is not None:
        if _SELECTED_CAPTURE_SQL in docs_where:
            if selected_json is None:
                selected_json, selected_ids = selected_capture_ids(
                    conn, include_derived_sets=True
                )
            docs_where, docs_params, selected_json = resolve_selected_capture_filter(
                conn,
                docs_where,
                scope_params,
                selected_json=selected_json,
                include_derived_sets=True,
            )
        else:
            docs_params = list(scope_params)
    elif include_history:
        docs_params = list(extra_params)
    else:
        if selected_json is None:
            selected_json, selected_ids = selected_capture_ids(
                conn, include_derived_sets=_derived_sets_ready(conn)
            )
        docs_where = extra_where + _SELECTED_CAPTURE_JSON_SQL
        docs_params = [*extra_params, selected_json]

    # 通道判定 + 程序化降级：fts 通道但拆不出 ≥3 字符 token（如「ab cd」
    # 「架构 设计」总长 ≥3 却全是短 token）→ 整体降级 LIKE，杜绝空 MATCH 表达式
    channel = _pick_channel(stripped)
    match_expr = _fts_match_expr(stripped) if channel == "fts" else None
    engine = "fts" if match_expr is not None else "like"
    short_tokens = _short_tokens(stripped) if engine == "fts" else []
    split_tokens = _query_tokens(stripped)
    # 多词查询（如「架构 设计」）按 token 做 AND-LIKE；单词保持原串（保留 % / _ 边界兼容）
    like_tokens: list[str] = split_tokens if len(split_tokens) >= 2 else [stripped]

    candidates_tuple = tuple(
        dict.fromkeys(
            [stripped]
            + sorted([*_match_tokens(stripped), *short_tokens, *like_tokens], key=len, reverse=True)
        )
    )
    like_pattern = f"%{_escape_like(stripped)}%"

    rows = _body_rows(
        conn,
        engine=engine,
        match_expr=match_expr or "",
        like_tokens=like_tokens,
        short_tokens=short_tokens,
        extra_where=docs_where,
        extra_params=docs_params,
    )
    if engine == "fts" and not rows:
        fb_rows, fb_terms = _unspaced_cjk_fallback_rows(
            conn,
            stripped,
            extra_where=docs_where,
            extra_params=docs_params,
        )
        if fb_rows:
            rows = fb_rows
            engine = "like"
            candidates_tuple = tuple(
                dict.fromkeys(
                    [stripped, *sorted(fb_terms, key=len, reverse=True), *candidates_tuple]
                )
            )

    hits: list[_KeywordCandidate] = []
    per_resource: dict[str, int] = {}
    total = len(rows)
    for position, row in enumerate(rows):
        rid: str = row["resource_id"]
        if per_resource.get(rid, 0) >= limit_per_resource or (
            total_limit is not None and len(hits) >= total_limit
        ):
            continue
        per_resource[rid] = per_resource.get(rid, 0) + 1
        # FTS：score = 1/(1+rank)，rank 为本轮 0 基位次（口径见模块 docstring）
        score = 1.0 / (1.0 + position) if engine == "fts" else LIKE_CHANNEL_SCORE
        hits.append(
            _KeywordCandidate(
                doc_id=row["doc_id"],
                resource_id=rid,
                capture_id=row["capture_id"],
                raw_title=row["title"],
                platform=row["platform"],
                content_type=row["content_type"],
                coverage=row["coverage_mode"],
                score=score,
                channel=engine,
                origin=effective_content_origin(row["origin"]),
                kind="body",
                row=row,
                candidates=candidates_tuple,
            )
        )

    # 资源级元数据通道族（R03-T09：来源元数据 + 用户笔记 + 个人命名）。
    # 只保留正文零命中的资源（doc 级去重，语义等价迁移自 P1 标题路），
    # 每资源至多一条（优先级 user_note > user_title > 标题/作者 > 标签 > 日期，
    # 先到先占）。scope 下资源级维度走 resources 级片段（软移除/专题/标签/
    # 读状态等在此生效）；origins 显式时**按通道路由**（含 source→标题/作者/
    # 日期、含 user_note→笔记/标签、含 user_title→个人命名；legacy filters
    # 路径 scope=None=全通道）——T08 假门的「整体停用」已废止
    routing = scope.origins if scope is not None else None
    wants_source = routing is None or "source" in routing
    wants_note = routing is None or "user_note" in routing
    wants_title = routing is None or "user_title" in routing
    # legacy 路径的旧库兼容：schema 未就位的个人通道跳过（v5 库恒就位；
    # 详见 _user_meta_schema_ready）。scope 路径的库必为 v5（T08 前提），
    # 探测开销为两条常数查询，保守起见两条路径统一探测
    note_schema_ready, title_schema_ready = _user_meta_schema_ready(conn)

    body_resources = {row["resource_id"] for row in rows}
    meta_by_resource: dict[str, _KeywordCandidate] = {}

    def _claim(rid: str) -> bool:
        """该资源是否已被正文命中或元数据族占位（先到先占，每资源一条）。"""
        return rid in body_resources or rid in meta_by_resource

    meta_tokens = like_tokens
    if wants_note and note_schema_ready:
        note_where, note_params = _and_like_clause("n.body", meta_tokens)
        for row in conn.execute(
            _NOTE_SQL.format(note_where=note_where, extra_where=res_where),
            (*note_params, *scope_params),
        ).fetchall():
            rid = row["resource_id"]
            if _claim(rid):
                continue
            meta_by_resource[rid] = _note_candidate(row)
    if wants_title and title_schema_ready:
        ut_where, ut_params = _and_like_clause("us.title_override", meta_tokens)
        for row in conn.execute(
            _TITLE_OVERRIDE_SQL.format(title_override_where=ut_where, extra_where=res_where),
            (*ut_params, *scope_params),
        ).fetchall():
            rid = row["resource_id"]
            if _claim(rid):
                continue
            meta_by_resource[rid] = _user_title_candidate(row)
    if wants_source:
        title_where, title_params = _and_like_clause("r.title", meta_tokens)
        author_where, author_params = _and_like_clause("r.author", meta_tokens)
        for row in conn.execute(
            _METADATA_SQL.format(
                title_where=title_where,
                author_where=author_where,
                extra_where=res_where,
            ),
            (*title_params, *author_params, *scope_params),
        ).fetchall():
            rid = row["resource_id"]
            if _claim(rid):
                continue
            cand = _metadata_candidate(row, meta_tokens)
            if cand is not None:
                meta_by_resource[rid] = cand
    if wants_note:
        tag_status_where = (
            "AND n.author = 'user' AND n.status = 'active'" if note_schema_ready else ""
        )
        tag_where, tag_params = _and_like_clause("n.body", meta_tokens)
        for row in conn.execute(
            _TAG_SQL.format(
                extra_where=res_where,
                tag_status_where=tag_status_where,
                tag_where=tag_where,
            ),
            (*tag_params, *scope_params),
        ).fetchall():
            rid = row["resource_id"]
            if _claim(rid):
                continue
            meta_by_resource[rid] = _tag_candidate(row)
    if wants_source and any(ch.isdigit() for ch in stripped):
        for row in conn.execute(
            _DATE_SQL.format(extra_where=res_where),
            (like_pattern, like_pattern, *scope_params),
        ).fetchall():
            rid = row["resource_id"]
            if _claim(rid):
                continue
            cand = _date_candidate(row, stripped)
            if cand is not None:
                meta_by_resource[rid] = cand

    total += len(meta_by_resource)
    for rid in sorted(meta_by_resource):  # metadata 补尾（确定性排序）
        if total_limit is not None and len(hits) >= total_limit:
            break
        hits.append(meta_by_resource[rid])

    if meta_by_resource and body_resources:
        mode = "mixed"
    elif meta_by_resource:
        mode = "metadata"
    else:
        mode = engine
    return _KeywordCandidateOutcome(
        tuple(hits),
        total,
        mode,
        note="；".join(notes) or None,
        selected_json=selected_json,
        selected_ids=selected_ids,
    )


def search_keyword(
    conn: sqlite3.Connection,
    query: str,
    *,
    limit_per_resource: int = MAX_HITS_PER_RESOURCE,
    total_limit: int | None = MAX_TOTAL_HITS,
    filters: Mapping[str, str] | None = None,
    include_history: bool = False,
    scope: SearchScope | None = None,
) -> KeywordOutcome:
    """关键词检索主入口（三条通道 + 程序化判定 + 合并去重）。

    :param conn: catalog 连接（row_factory=sqlite3.Row；外键 pragma 不作要求）
    :param query: 用户查询串（strip / 空与仅标点 → 空 Outcome / >64 字符截断）
    :param limit_per_resource: 每资源最多命中段数（默认 3）
    :param total_limit: 总命中上限（默认 50）；**None = 不截断**（分页统一
        出口 retrieval.search_scoped 用 None 翻页前取全量——禁止隐性 50
        命中上限，V19）
    :param filters: {platform, content_type} 精确过滤；未知键 ValueError
        （文案与 P1 时代 service.search 一致）
    :param include_history: True 时正文通道含全部 capture（历史检索显式
        打开；R02-T06 契约 §1.5）。默认 False=只检当前可读版本。
    :param scope: R03-T08 统一范围（软移除/当前集合/专题/标签/读状态/
        平台/内容类型/来源）——**候选生成之前**作用于全部通道（含资源级
        元数据族过滤）；origins 显式时资源级通道按归属路由（R03-T09：
        source→标题/作者/日期、user_note→笔记/标签、user_title→个人命名）。
        与 filters/include_history 互斥（同时给出 ValueError；旧入参请经
        scope_from_legacy 迁移）。
    :return: :class:`KeywordOutcome`（hits 已截断；total = 截断前命中总数）
    """
    outcome = _search_keyword_candidates(
        conn,
        query,
        limit_per_resource=limit_per_resource,
        total_limit=total_limit,
        filters=filters,
        include_history=include_history,
        scope=scope,
    )
    hits = tuple(_hydrate_keyword_candidate(conn, cand) for cand in outcome.hits)
    return KeywordOutcome(hits, outcome.total, outcome.mode, note=outcome.note)
