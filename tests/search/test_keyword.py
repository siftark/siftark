"""P3-2 关键词检索引擎测试：通道判定 / FTS / LIKE 回退 / 元数据通道 / 合并去重 / 限额 / 净化。

全部离线（tmp catalog，触发器同步 docs_fts）。设计依据 = 核验报告 §10
实验结论 + 任务卡 P3-2 测试要求（两字中文词、型号、版本号、正文独有术语
都能找回；Q06 验收的引擎层前置）。

语料（conftest.corpus）三资源：
- RES_ART（web 文章）：标题 + 4 段，目标词「微信视频号内容归档」
  「Caddy v2.11.3」「X-100」分散各段；
- RES_TS（bilibili 转写）：标题 + 3 段时间码，标签「视频号」「归档研究」；
- RES_META（weixin_channels，仅元数据）：标题/作者/标签，无 documents。
"""

from __future__ import annotations

import sqlite3

import pytest

from siftark.search.keyword import (
    LIKE_CHANNEL_SCORE,
    MAX_QUERY_CHARS,
    METADATA_CHANNEL_SCORE,
    _fts_match_expr,
    _pick_channel,
    explain_channel,
    search_keyword,
)

# ---------------------------------------------------------------------------
# 通道判定（程序化，不靠调用方——§10.1「微信」静默 0 行的教训）
# ---------------------------------------------------------------------------


def test_channel_decision_matrix():
    """通道判定矩阵：≥3 字 CJK → fts；短词 → like；混合按 CJK 数。"""
    assert _pick_channel("视频号归档研究") == "fts"  # 6 汉字
    assert _pick_channel("微信") == "like"  # 2 汉字：trigram 静默 0 行
    assert _pick_channel("归") == "like"  # 1 汉字
    assert _pick_channel("A5") == "like"  # 纯 ASCII 短型号
    assert _pick_channel("M3") == "like"
    assert _pick_channel("v2.11.3") == "fts"  # 0 汉字但 ≥3 字符（trigram 对 ASCII 子串可命中）
    assert _pick_channel("微信v2") == "like"  # 混合词按 CJK 字数判定（2 <3）
    assert _pick_channel("50%") == "fts"  # 3 字符（phrase 转义后安全）
    assert _pick_channel("  视频号归档  ") == "fts"  # 判定前 strip


def test_explain_channel_human_readable():
    """explain_channel 给人看的判定说明（CLI debug 用）。"""
    assert explain_channel("视频号归档研究").startswith("fts")
    assert 'MATCH 词形: "视频号归档研究"' in explain_channel("视频号归档研究")
    assert explain_channel("微信").startswith("like")
    assert "静默 0 行" in explain_channel("A5")
    # 多 token 混合查询：短 token 被程序化剔除并注明
    text = explain_channel("Caddy v2 教程")
    assert text.startswith("fts")
    assert "短 token 不进 MATCH" in text
    # 全是短 token 的 ≥3 字符查询 → 程序化降级 LIKE（杜绝空 MATCH 表达式）
    assert explain_channel("ab cd").startswith("fts→like 降级")
    # 空 / 仅标点
    assert explain_channel("   ").startswith("空")
    assert explain_channel("。。。！？").startswith("空")


def test_fts_short_cjk_never_reaches_match(corpus):
    """防御断言：<3 字 CJK 查询不会进 FTS——MATCH 分支 unreachable。

    §10.1 实验结论：trigram 对「微信」这类两字词 MATCH 静默 0 行；通道
    选择必须把它挡在 LIKE 通道（不依赖调用方记得）。
    """
    assert _pick_channel("微信") == "like"
    assert _fts_match_expr("微信") is None  # 即使误入 fts 分支也拆不出 MATCH 词形
    outcome = search_keyword(corpus.conn, "微信")
    assert outcome.mode in ("like", "mixed")  # 正文走 LIKE；元数据命中可并入 mixed
    assert outcome.hits
    assert all(hit.channel != "fts" for hit in outcome.hits)  # 无一条来自 FTS


# ---------------------------------------------------------------------------
# FTS 通道
# ---------------------------------------------------------------------------


def test_fts_three_char_cjk_hits_right_docs(corpus):
    """3+ 字中文词命中正确段；bm25 排序 + 位次归一分严格递减。"""
    outcome = search_keyword(corpus.conn, "视频号归档")
    assert outcome.mode == "fts"
    # 命中两个资源的标题行（正文中「视频号内容归档」不是连续子串）
    assert outcome.total == 2
    assert {hit.resource_id for hit in outcome.hits} == {corpus.art, corpus.ts}
    assert all(hit.doc_id is not None for hit in outcome.hits)
    assert all("视频号归档" in hit.snippet for hit in outcome.hits)
    # score = 1/(1+位次)：第 1 名 1.0、第 2 名 0.5（位次随 bm25 排序确定）
    assert [hit.score for hit in outcome.hits] == [1.0, 0.5]
    assert all(hit.channel == "fts" for hit in outcome.hits)


def test_fts_version_and_model_numbers(corpus):
    """版本号 / 型号（§10.2：关键词必须命中的类型）经 FTS 找回。"""
    version = search_keyword(corpus.conn, "v2.11.3")
    assert version.mode == "fts" and version.total == 1
    assert version.hits[0].resource_id == corpus.art
    assert "v2.11.3" in version.hits[0].snippet

    model = search_keyword(corpus.conn, "X-100")
    assert model.mode == "fts" and model.total == 1
    assert "X-100" in model.hits[0].snippet

    # ASCII 大小写不敏感（trigram 默认 case_sensitive=0）：Caddy 出现在两个资源
    lower = search_keyword(corpus.conn, "caddy")
    assert lower.mode == "fts" and lower.total == 2
    assert {hit.resource_id for hit in lower.hits} == {corpus.art, corpus.ts}


def test_fts_phrase_escaping_no_syntax_error(corpus):
    """含空格/引号/括号的查询不炸 MATCH 语法（phrase 双引号转义）。"""
    # 空白切分 + 括号剥边 → 两个 phrase 隐式 AND，正常命中
    outcome = search_keyword(corpus.conn, "Caddy (v2.11.3)")
    assert outcome.mode == "fts" and outcome.total == 1
    assert "v2.11.3" in outcome.hits[0].snippet

    # 多 token AND：只含其一 → 0 行（不是语法错误）
    assert search_keyword(corpus.conn, "Caddy 归档策略").total == 0
    assert search_keyword(corpus.conn, "Caddy trigram").total == 1

    # 内嵌双引号的查询：翻倍转义后语法合法（无命中但不抛异常）
    assert search_keyword(corpus.conn, '所谓"Caddy"配置').total == 0


def test_fts_snippet_window_capped(corpus):
    """FTS 命中片段 ≤200 且含命中词（D7 片段纪律）。"""
    filler = "无关铺垫内容。" * 40
    _seed_docs(corpus.conn, "01SNIPLONG0001", [filler + "超长正文中的唯一锚点术语集" + filler])
    outcome = search_keyword(corpus.conn, "唯一锚点术语集")
    assert outcome.total == 1
    snippet = outcome.hits[0].snippet
    assert len(snippet) <= 200
    assert "唯一锚点术语集" in snippet


def test_fts_snippet_locate_fallbacks(corpus):
    """片段定位兜底：整串找不到 → token 定位；token 也找不到（大小写差异）→ 段首。"""
    _seed_docs(
        corpus.conn,
        "01SNIPFALLBK01",
        ["这一段的开头不是命中词，中段才出现 Caddy 与 trigram 的组合。"],
    )
    # 多 token：整串含空格找不到，退到最长 token（trigram）定位
    both = search_keyword(corpus.conn, "Caddy trigram")
    hit = next(h for h in both.hits if h.resource_id == "01SNIPFALLBK01")
    assert "trigram" in hit.snippet
    # 大小写差异：FTS 命中但 Python find 找不到小写原词 → 窗口取段首
    lower = search_keyword(corpus.conn, "caddy")
    hit2 = next(h for h in lower.hits if h.resource_id == "01SNIPFALLBK01")
    assert hit2.snippet.startswith("这一段的开头")


# ---------------------------------------------------------------------------
# LIKE 回退通道
# ---------------------------------------------------------------------------


def test_like_two_char_cjk_hits(corpus):
    """两字中文词命中：LIKE 正文（含标题行）+ 元数据通道并入（mixed）。"""
    outcome = search_keyword(corpus.conn, "微信")
    assert outcome.mode == "mixed"
    body = [h for h in outcome.hits if h.channel == "like"]
    meta = [h for h in outcome.hits if h.channel == "metadata"]
    # 正文：RES_ART 标题行 + 段1；RES_TS 段1（其标题不含「微信」）
    assert len(body) == 3
    by_resource: dict[str, int] = {}
    for hit in body:
        by_resource[hit.resource_id] = by_resource.get(hit.resource_id, 0) + 1
    assert by_resource == {corpus.art: 2, corpus.ts: 1}
    # 元数据：RES_META 标题「（微信视频号专题）」命中（其无正文，不去重）
    assert len(meta) == 1 and meta[0].resource_id == corpus.meta
    assert outcome.total == 4
    assert all(hit.score == LIKE_CHANNEL_SCORE for hit in body)
    assert all(hit.doc_id is not None for hit in body)


def test_like_percent_and_underscore_escaped(corpus):
    """% 与 _ 不再当通配符（迁自 P1 的转义语义，2 字查询走 LIKE）。"""
    # 「9%」字面量不存在：转义后 0 命中（不转义会命中裸「9」→ 1 段）
    assert search_keyword(corpus.conn, "9%").total == 0
    # 「0%」字面量存在于「50%」中 → 精确命中该段
    pct = search_keyword(corpus.conn, "0%")
    assert pct.mode == "like" and pct.total == 1
    assert "50%" in pct.hits[0].snippet
    # 「a_」字面量不存在（「_ab_」只有 ab 相邻）：转义后 0 命中
    assert search_keyword(corpus.conn, "a_").total == 0
    # 「50%」总长 3 → FTS 通道：phrase 转义后同样安全命中（含 % 的 MATCH
    # 裸串会炸语法，此断言即防回归）
    fifty = search_keyword(corpus.conn, "50%")
    assert fifty.mode == "fts" and fifty.total == 1


def test_like_ascii_case_insensitive(corpus):
    """ASCII 短词 LIKE 大小写不敏感（SQLite LIKE 默认口径，仅 ASCII）。"""
    outcome = search_keyword(corpus.conn, "x1")
    assert outcome.mode == "like" and outcome.total == 1
    assert "X1" in outcome.hits[0].snippet
    assert search_keyword(corpus.conn, "X1").total == 1


# ---------------------------------------------------------------------------
# 元数据精确通道（标题/作者/标签）
# ---------------------------------------------------------------------------


def test_metadata_title_hit_no_span(corpus):
    """标题命中：doc_id=None、snippet=标题本身、score=0.6、不造 span。"""
    outcome = search_keyword(corpus.conn, "元数据登记")
    assert outcome.mode == "metadata" and outcome.total == 1
    hit = outcome.hits[0]
    assert hit.resource_id == corpus.meta
    assert hit.doc_id is None  # 标题命中不造 span
    assert hit.capture_id is None
    assert hit.snippet == "仅元数据登记的素材（微信视频号专题）"
    assert hit.score == METADATA_CHANNEL_SCORE
    assert hit.channel == "metadata"
    assert hit.coverage == "metadata_only"  # 最新 capture 的 coverage
    assert hit.platform == "weixin_channels"


def test_metadata_author_hit(corpus):
    """作者名命中：snippet=「作者：×」。"""
    outcome = search_keyword(corpus.conn, "王小螨")
    assert outcome.mode == "metadata" and outcome.total == 1
    hit = outcome.hits[0]
    assert hit.resource_id == corpus.meta
    assert hit.doc_id is None
    assert hit.snippet == "作者：王小螨"


def test_metadata_tag_hit(corpus):
    """标签命中：user_notes kind='tag' body LIKE；snippet=「标签：×」。"""
    outcome = search_keyword(corpus.conn, "素材清单")
    assert outcome.mode == "metadata" and outcome.total == 1
    hit = outcome.hits[0]
    assert hit.resource_id == corpus.meta
    assert hit.doc_id is None
    assert hit.snippet == "标签：素材清单"
    assert hit.title == "仅元数据登记的素材（微信视频号专题）"  # 资源列由 JOIN 带齐


def test_metadata_merged_with_body_and_dedup(corpus):
    """三通道合并：正文零命中的资源才计元数据行；FTS 优先、metadata 补尾。"""
    outcome = search_keyword(corpus.conn, "微信视频号")
    # 正文命中：RES_ART 标题行+段1、RES_TS 段1（TS 标题不含「微信」前缀）
    # 元数据：ART/TS 已有正文命中 → 去重不计；RES_META 标题命中 → 补尾 1 行
    assert outcome.mode == "mixed"
    assert outcome.total == 4
    assert len(outcome.hits) == 4
    body = [h for h in outcome.hits if h.channel == "fts"]
    meta = [h for h in outcome.hits if h.channel == "metadata"]
    assert len(body) == 3 and len(meta) == 1
    assert meta[0].resource_id == corpus.meta
    assert outcome.hits[-1].channel == "metadata"  # 补尾


def test_metadata_respects_filters(corpus):
    """filters 同样作用于元数据通道（platform/content_type 精确匹配）。"""
    outcome = search_keyword(corpus.conn, "微信视频号", filters={"platform": "weixin_channels"})
    assert outcome.total == 1
    assert outcome.hits[0].channel == "metadata"  # 只剩 RES_META 的元数据命中
    assert search_keyword(corpus.conn, "素材清单", filters={"platform": "web"}).total == 0


# ---------------------------------------------------------------------------
# 元数据精确通道：日期（published_at / captured_at——G3-1 Q-07 补丁）
# ---------------------------------------------------------------------------


def test_metadata_date_published_backfill_plain(corpus):
    """回填存储形态 published_at='2026-05-21'（纯日期，无时间）——Q-07 真实库
    场景：日期只进 front matter、documents 不含，靠 captures 列兜底命中。"""
    _seed_dated_resource(
        corpus.conn,
        "01DATEBPRES001",
        published_at="2026-05-21",
        captured_at="2026-05-21T12:00:00Z",  # 两列都命中 → 发布优先
        paragraphs=["中性正文段落，不含任何日期字样。"],
    )
    outcome = search_keyword(corpus.conn, "2026-05-21")
    assert outcome.mode == "metadata" and outcome.total == 1
    hit = outcome.hits[0]
    assert hit.resource_id == "01DATEBPRES001"
    assert hit.doc_id is None and hit.capture_id is None  # 日期命中不造 span
    assert hit.snippet == "发布于 2026-05-21"
    assert hit.score == METADATA_CHANNEL_SCORE
    assert hit.channel == "metadata"
    assert hit.coverage == "full_text"  # 最新 capture 的 coverage


def test_metadata_date_published_iso_prefix(corpus):
    """抓取管道存储形态 published_at=带时区 ISO——'2026-05-21' 按子串
    （即 ISO 前缀）命中。"""
    _seed_dated_resource(
        corpus.conn,
        "01DATEISORES1",
        published_at="2026-05-21T08:30:00+08:00",
    )
    outcome = search_keyword(corpus.conn, "2026-05-21")
    assert outcome.total == 1
    assert outcome.hits[0].resource_id == "01DATEISORES1"
    assert outcome.hits[0].snippet == "发布于 2026-05-21T08:30:00+08:00"


def test_metadata_date_captured_at_fallback(corpus):
    """published_at 为 NULL（未取到发布时间）→ captured_at 命中，snippet「归档于 ×」。"""
    _seed_dated_resource(
        corpus.conn,
        "01DATECAPRES1",
        captured_at="2026-05-21T12:00:00Z",
    )
    outcome = search_keyword(corpus.conn, "2026-05-21")
    assert outcome.total == 1
    assert outcome.hits[0].snippet == "归档于 2026-05-21T12:00:00Z"


def test_metadata_date_no_false_positive(corpus):
    """无日期资源不误命中：published_at=NULL 且 captured_at 不含查询子串 → 0 行
    （语料三资源同样 published_at=NULL、captured_at=2026-10-04，一并验证）。"""
    _seed_dated_resource(
        corpus.conn,
        "01DATENONRES1",
        published_at=None,
        captured_at="2026-10-04T00:00:00Z",
        paragraphs=["中性正文段落，同样不含日期。"],
    )
    outcome = search_keyword(corpus.conn, "2026-05-21")
    assert outcome.hits == () and outcome.total == 0


def test_metadata_date_only_latest_capture_counts(corpus):
    """只有资源**最新 capture** 的日期参与命中——旧 capture 的日期不算。"""
    conn = corpus.conn
    _seed_dated_resource(
        conn,
        "01DATEOLDRES1",
        published_at="2026-05-21",
        captured_at="2026-01-01T00:00:00Z",  # 旧 capture
    )
    conn.execute("BEGIN")
    conn.execute(
        "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at, "
        "access_state, coverage_mode, coverage_complete, missing, published_at, dir) "
        "VALUES ('01DATEOLDRES2', '01DATEOLDRES1', 'https://example.com/2', "
        "'2026-02-01T00:00:00Z', 'public', 'full_text', 1, '[]', '2026-06-01', "
        "'articles/d2.md')"
    )
    conn.commit()
    # 旧 capture 的 2026-05-21 不命中
    assert search_keyword(conn, "2026-05-21").total == 0
    # 最新 capture 的 2026-06-01 命中
    newer = search_keyword(conn, "2026-06-01")
    assert newer.total == 1
    assert newer.hits[0].resource_id == "01DATEOLDRES1"
    assert newer.hits[0].snippet == "发布于 2026-06-01"


def test_metadata_date_body_hit_takes_priority(corpus):
    """正文已含日期的资源：FTS 正文命中即可找回，不再补日期元数据行（doc 级去重）。"""
    _seed_dated_resource(
        corpus.conn,
        "01DATEBODYRES1",
        published_at="2026-05-21",
        paragraphs=["回顾段：该教程发布于 2026-05-21，双章节结构互不依赖。"],
    )
    outcome = search_keyword(corpus.conn, "2026-05-21")
    assert outcome.mode == "fts" and outcome.total == 1
    assert outcome.hits[0].doc_id is not None
    assert all(hit.channel != "metadata" for hit in outcome.hits)


# ---------------------------------------------------------------------------
# filters / 限额 / 查询净化
# ---------------------------------------------------------------------------


def test_filters_platform_content_type(corpus):
    """engine 层 filters：platform/content_type 过滤正文与标签通道。"""
    # 「归档研究」：RES_ART 标题行正文命中 + RES_TS 标签「归档研究」命中
    assert search_keyword(corpus.conn, "归档研究").mode == "mixed"
    assert search_keyword(corpus.conn, "归档研究", filters={"platform": "bilibili"}).total == 1
    assert search_keyword(corpus.conn, "归档研究", filters={"platform": "web"}).total == 1
    assert search_keyword(corpus.conn, "归档研究", filters={"content_type": "article"}).total == 1
    assert search_keyword(corpus.conn, "归档研究", filters={"platform": "douyin"}).total == 0


def test_unknown_filter_rejected(corpus):
    with pytest.raises(ValueError, match="platform/content_type"):
        search_keyword(corpus.conn, "关键词", filters={"author": "张三"})


def test_per_resource_cap(corpus):
    """每资源最多 3 段（第 4/5 段计入 total 但不展示）。"""
    _seed_docs(
        corpus.conn,
        "01CAPRES00001",
        [f"第 {i} 段都包含限量锚点词组本身" for i in range(1, 6)],
    )
    outcome = search_keyword(corpus.conn, "限量锚点词组")
    assert outcome.total == 5
    assert len(outcome.hits) == 3
    assert {hit.resource_id for hit in outcome.hits} == {"01CAPRES00001"}


def test_total_limit_50(corpus):
    """总量 50 封顶：54 个正文命中 → 展示 50、total=54。"""
    for i in range(18):
        _seed_docs(
            corpus.conn,
            f"01LIMRES{i:02d}A1",
            [f"资源 {i:02d} 第 {j} 段包含总量上限测试锚点" for j in range(1, 4)],
        )
    outcome = search_keyword(corpus.conn, "总量上限测试")
    assert outcome.total == 54
    assert len(outcome.hits) == 50
    per_resource: dict[str, int] = {}
    for hit in outcome.hits:
        per_resource[hit.resource_id] = per_resource.get(hit.resource_id, 0) + 1
    assert max(per_resource.values()) == 3


def test_query_sanitization(corpus):
    """strip / 空与仅标点 → 空 Outcome / 超长截断记录注记。"""
    blank = search_keyword(corpus.conn, "   ")
    assert blank.hits == () and blank.total == 0
    assert blank.note and "空" in blank.note

    punct = search_keyword(corpus.conn, "。。。！？")
    assert punct.hits == () and punct.total == 0

    long_query = "微" * (MAX_QUERY_CHARS + 16)
    truncated = search_keyword(corpus.conn, long_query)
    assert truncated.note and "截断" in truncated.note

    # strip 后正常查询
    assert search_keyword(corpus.conn, "  视频号归档  ").total == 2


def test_like_snippet_window_capped(corpus):
    """LIKE 通道片段纪律同样 ≤200 且含命中词。"""
    filler = "铺垫文字。" * 40
    _seed_docs(corpus.conn, "01SNIPRES0001", [filler + "窗位命中点" + filler])
    outcome = search_keyword(corpus.conn, "窗位")
    assert outcome.total == 1
    assert len(outcome.hits[0].snippet) <= 200
    assert "窗位" in outcome.hits[0].snippet


# ---------------------------------------------------------------------------
# 测试内共用造数（新增资源挂到独立 capture 下；与 conftest 语料互不干扰）
# ---------------------------------------------------------------------------


def _seed_docs(conn: sqlite3.Connection, resource_id: str, paragraphs: list[str]) -> None:
    """造单资源 + 多段 documents（FTS 触发器自动同步 docs_fts）。"""
    from siftark.jobs import new_ulid

    capture_id = f"{resource_id}CAP"
    conn.execute("BEGIN")
    conn.execute(
        "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type) "
        "VALUES (?, 'web', ?, NULL, 'article')",
        (resource_id, f"https://example.com/{resource_id}"),
    )
    conn.execute(
        "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at, "
        "access_state, coverage_mode, coverage_complete, missing, dir) "
        "VALUES (?, ?, ?, '2026-10-04T00:00:00Z', 'public', 'full_text', 1, '[]', 'articles/x.md')",
        (capture_id, resource_id, f"https://example.com/{resource_id}"),
    )
    for order, text in enumerate(paragraphs):
        conn.execute(
            "INSERT INTO documents (doc_id, capture_id, ord, text) VALUES (?, ?, ?, ?)",
            (new_ulid(), capture_id, order, text),
        )
    conn.commit()


def _seed_dated_resource(
    conn: sqlite3.Connection,
    resource_id: str,
    *,
    published_at: str | None = None,
    captured_at: str = "2026-10-04T00:00:00Z",
    coverage_mode: str = "full_text",
    paragraphs: list[str] | None = None,
) -> None:
    """造带日期 capture 的资源（日期两列形态自定，日期通道断言专用）。

    真实库两列日期存储形态混存（2026-10-04 只读核验）：回填写纯
    ``YYYY-MM-DD``（backfill.register._leading_date），抓取管道写带时区
    ISO（``2026-05-21T08:30:00+08:00`` 形）——测试两种都要覆盖。
    """
    capture_id = f"{resource_id}CAP"
    conn.execute("BEGIN")
    conn.execute(
        "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type) "
        "VALUES (?, 'web', ?, NULL, 'article')",
        (resource_id, f"https://example.com/{resource_id}"),
    )
    conn.execute(
        "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at, "
        "access_state, adapter, adapter_revision, coverage_mode, coverage_complete, "
        "missing, published_at, dir) "
        "VALUES (?, ?, ?, ?, 'public', 'backfill', 'g3-1', ?, 1, '[]', ?, 'articles/d.md')",
        (capture_id, resource_id, f"https://example.com/{resource_id}",
         captured_at, coverage_mode, published_at),
    )
    for order, text in enumerate(paragraphs or []):
        conn.execute(
            "INSERT INTO documents (doc_id, capture_id, ord, text) VALUES (?, ?, ?, ?)",
            (f"{resource_id}D{order}", capture_id, order, text),
        )
    conn.commit()
