"""ClipService 单测：capture_url / get_status / approve / search / read_span。

全部离线：MockTransport + 假 DNS 解析 + tmp_path 假库根。
P1-T5 备忘是重点：duplicate 标记行的 completed 不是真实进度，
状态输出必须以活跃 job 为准。
"""

from __future__ import annotations

import json
import sqlite3

import httpx
import pytest

from siftark.identity import IdentityError
from siftark.jobs import JobState
from siftark.policy import PolicyLoadError
from siftark.service import ClipService, UnknownResource, next_action_text

#: 正常文章页 URL（canonical 形态 = resources.native_id；与 conftest 一致）
ARTICLE_URL = "https://blog.example.com/posts/local-first-library"
CAPTCHA_URL = "https://captcha.example.com/verify"
#: YouTube URL（R02-S01 起路由到 yt-dlp 适配器；service 级离线路由测试
#: 见 tests/adapters/youtube/test_routing.py，本文件只留分支正确性快测）
YOUTUBE_URL = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
SHORT_URL = "https://bit.ly/abc123XYZ"


def _refuse_offline(request: httpx.Request) -> httpx.Response:
    """短链展开请求一律 ConnectError（离线模拟「短链展开失败：network_error」）。"""
    raise httpx.ConnectError("offline short link expansion")


# ---------------------------------------------------------------------------
# capture_url · web 全链
# ---------------------------------------------------------------------------


def test_capture_url_web_full_chain_completed(service, make_transport, cfg):
    service.transport = make_transport()
    result = service.capture_url(ARTICLE_URL, note="测试备注")

    assert not result.duplicate
    assert result.state == "completed"
    assert result.next_action == "已入库，可 search/read"
    # 资料包真实落盘（manifest 存在且通过 catalog 登记）
    conn = sqlite3.connect(cfg.catalog_path)
    try:
        row = conn.execute(
            "SELECT coverage_mode, dir FROM captures WHERE resource_id=?",
            (result.resource_id,),
        ).fetchone()
        assert row is not None
        assert row[0] == "full_text"
        # §3.1 布局：manifest 在资源目录，capture 目录放 source 文件
        assert (cfg.objects_root / result.resource_id / "manifest.json").is_file()
        assert (cfg.library_root / row[1] / "source.html").is_file()
        assert (cfg.library_root / row[1] / "source-text.md").is_file()
    finally:
        conn.close()
    # 状态查询一致
    status = service.get_status(resource_id=result.resource_id)
    assert status.state == "completed"
    assert status.coverage == "full_text"
    assert status.missing == [] or isinstance(status.missing, list)


def test_capture_url_submitted_url_is_user_original(service, make_transport, cfg):
    """submitted_url 语义：带追踪参数的原串原样进 captures（§3.6 四档）。"""
    service.transport = make_transport()
    dirty = f"{ARTICLE_URL}?utm_source=chat&utm_medium=link"
    result = service.capture_url(dirty)
    conn = sqlite3.connect(cfg.catalog_path)
    try:
        row = conn.execute(
            "SELECT submitted_url FROM captures WHERE resource_id=?",
            (result.resource_id,),
        ).fetchone()
        assert row[0] == dirty  # 原串原样，不做清洗
    finally:
        conn.close()


def test_capture_url_duplicate_returns_active_job_state(service, make_transport, cfg):
    """P1-T5 备忘（成功路径）：二次提交 duplicate=true，返回活跃 job 的状态。"""
    service.transport = make_transport()
    first = service.capture_url(ARTICLE_URL)
    second = service.capture_url(ARTICLE_URL)

    assert second.duplicate is True
    assert second.resource_id == first.resource_id
    assert second.job_id == first.job_id  # 活跃 job（真实进度源），不是新 duplicate 行
    assert second.state == "completed"
    # 底层事实（R02-T10 后）：capture + duplicate 标记 + 2 条阶段 job（queued）
    conn = sqlite3.connect(cfg.catalog_path)
    try:
        rows = conn.execute(
            "SELECT state, last_error, kind FROM jobs WHERE resource_id=?",
            (first.resource_id,),
        ).fetchall()
        dup = [r for r in rows if r[1] == "duplicate"]
        assert len(dup) == 1 and dup[0][0] == "completed"
        stages = [r for r in rows if r[2] in ("summarize", "index")]
        assert len(stages) == 2 and all(r[0] == "queued" for r in stages)
    finally:
        conn.close()


def test_capture_url_duplicate_when_active_job_failed(service, make_transport, load_fixture):
    """P1-T5 备忘核心：活跃 job 是 retryable_failure 时，重复提交绝不能
    借 duplicate 标记行的 completed 冒充成功（铁律 6）。"""
    service.transport = make_transport(load_fixture("captcha.html"), page_url=CAPTCHA_URL)
    first = service.capture_url(CAPTCHA_URL)
    assert first.state == "retryable_failure"
    assert first.next_action == "自动重试已排队或需人工检查：captcha_detected"

    second = service.capture_url(CAPTCHA_URL)
    assert second.duplicate is True
    assert second.state == "retryable_failure"  # 真实进度，不是 completed
    assert second.job_id == first.job_id


def test_capture_url_captcha_lands_retryable_failure(service, make_transport, load_fixture):
    service.transport = make_transport(load_fixture("captcha.html"), page_url=CAPTCHA_URL)
    result = service.capture_url(CAPTCHA_URL)
    assert result.state == "retryable_failure"
    status = service.get_status(resource_id=result.resource_id)
    assert status.last_error_category == "captcha_detected"
    assert "captcha_detected" in status.next_action


def test_capture_url_short_link_needs_client(service):
    """P04 后短链走真实展开器：注入离线 transport 令展开失败（ConnectError
    → network_error）→ 登记 + needs_client + 「短链展开失败：<类别>」。"""
    service.transport = httpx.MockTransport(_refuse_offline)
    result = service.capture_url(f"看看这个 {SHORT_URL} 很不错", note="分享文案")
    assert result.state == "needs_client"
    assert "短链展开失败：network_error" in result.next_action
    assert "需要客户端/渲染环境" in result.next_action
    # 幂等：再提交同短链 → duplicate，返回活跃 job 的 needs_client
    again = service.capture_url(SHORT_URL)
    assert again.duplicate is True
    assert again.state == "needs_client"
    assert again.job_id == result.job_id


def test_capture_url_youtube_routes_to_adapter(service):
    """R02-S01 起 YouTube 直链路由到 yt-dlp 适配器：注入离线 fake runner
    （零子进程零网络），不再落「Phase 2 未就绪」needs_client 分支。
    全链路由/文案测试在 tests/adapters/youtube/test_routing.py。"""

    class _NoSubsRunner:
        def dump_single_json(self, url):
            return {
                "id": "dQw4w9WgXcQ",
                "title": "无字幕样本",
                "subtitles": {},
                "automatic_captions": {},
            }

        def version(self):
            return "2026.07.04"

    service.youtube_runner = _NoSubsRunner()
    result = service.capture_url(YOUTUBE_URL)
    assert result.state == "awaiting_deep_read"  # 无字幕 → 深读授权门
    assert "Phase 2" not in result.next_action
    status = service.get_status(resource_id=result.resource_id)
    assert status.state == "awaiting_deep_read"


def test_capture_url_unparseable_identity_raises(service):
    """解析不出身份的 URL：如实抛 IdentityError（宁拒不猜，不落假资源）。"""
    with pytest.raises(IdentityError):
        service.capture_url("https://www.youtube.com/watch")  # 缺 v= 参数


def test_service_construction_fail_closed_on_corrupt_policy(cfg):
    cfg.policy_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.policy_path.write_text("{ not json", encoding="utf-8")
    with pytest.raises(PolicyLoadError):
        ClipService(cfg)


# ---------------------------------------------------------------------------
# get_status
# ---------------------------------------------------------------------------


def test_get_status_by_resource_and_by_job(service, make_transport):
    service.transport = make_transport()
    result = service.capture_url(ARTICLE_URL)
    by_resource = service.get_status(resource_id=result.resource_id)
    by_job = service.get_status(job_id=result.job_id)
    assert by_resource.state == by_job.state == "completed"
    assert by_resource.job_id == result.job_id
    assert by_resource.next_action == "已入库，可 search/read"


def test_get_status_duplicate_job_id_resolves_active_job(service, make_transport):
    """P1-T5 备忘：拿 duplicate 标记行的 job_id 查状态 → 返回活跃 job 的状态。"""
    service.transport = make_transport()
    first = service.capture_url(ARTICLE_URL)
    service.capture_url(ARTICLE_URL)  # 产生 duplicate 行
    conn = sqlite3.connect(service.cfg.catalog_path)
    try:
        dup_job_id = conn.execute(
            "SELECT job_id FROM jobs WHERE resource_id=? AND last_error='duplicate'",
            (first.resource_id,),
        ).fetchone()[0]
    finally:
        conn.close()
    status = service.get_status(job_id=dup_job_id)
    assert status.job_id == first.job_id  # 活跃 job，不是 duplicate 行
    assert status.state == "completed"


def test_get_status_requires_exactly_one_key(service, make_transport):
    service.transport = make_transport()
    result = service.capture_url(ARTICLE_URL)
    with pytest.raises(ValueError, match="二选一"):
        service.get_status()
    with pytest.raises(ValueError, match="二选一"):
        service.get_status(resource_id=result.resource_id, job_id=result.job_id)


def test_get_status_unknown_keys(service):
    with pytest.raises(UnknownResource):
        service.get_status(resource_id="01NOPE")
    with pytest.raises(LookupError):
        service.get_status(job_id="01NOPE")


# ---------------------------------------------------------------------------
# approve
# ---------------------------------------------------------------------------


def test_approve_valid_scopes_records_snapshot(service, make_transport):
    service.transport = make_transport()
    result = service.capture_url(ARTICLE_URL)

    approved = service.approve(result.resource_id, ["asr"])
    assert approved.permissions_snapshot == {
        "asr": True,
        "vision": False,
        "cloud_processing": False,
    }
    assert "不触发转写" in approved.next_action
    # R02-T11：keep_media 持久化进快照（不再是旁注）
    assert "keep_media=False 已记录" in approved.note
    # jobs.permissions 真实落库（活跃 job 行）
    conn = sqlite3.connect(service.cfg.catalog_path)
    try:
        row = conn.execute(
            "SELECT permissions FROM jobs WHERE job_id=?", (approved.job_id,)
        ).fetchone()
        assert json.loads(row[0])["asr"] is True
    finally:
        conn.close()


def test_approve_both_scopes_and_keep_media_note(service, make_transport):
    service.transport = make_transport()
    result = service.capture_url(ARTICLE_URL)
    approved = service.approve(result.resource_id, ["asr", "vision"], keep_media=True)
    assert approved.permissions_snapshot["asr"] is True
    assert approved.permissions_snapshot["vision"] is True
    assert approved.keep_media is True
    # R02-T11：快照持久化（deep_read 执行期按此保留媒体）
    assert "keep_media 已持久化进权限快照" in approved.note
    import json as _json
    import sqlite3 as _s3

    conn = _s3.connect(service.cfg.catalog_path)
    try:
        perms = conn.execute(
            "SELECT permissions FROM jobs WHERE job_id=?",
            (approved.job_id,),
        ).fetchone()[0]
        assert _json.loads(perms).get("keep_media") == {
            "keep_audio": True,
            "keep_video": True,
        }
    finally:
        conn.close()


def test_approve_rejects_unknown_scope(service, make_transport):
    service.transport = make_transport()
    result = service.capture_url(ARTICLE_URL)
    with pytest.raises(ValueError, match="asr/vision"):
        service.approve(result.resource_id, ["asr", "nuclear"])
    with pytest.raises(ValueError, match="asr/vision"):
        service.approve(result.resource_id, [])


def test_approve_unknown_resource(service):
    with pytest.raises(UnknownResource):
        service.approve("01NOPE", ["asr"])


# ---------------------------------------------------------------------------
# search（LIKE 回退）
# ---------------------------------------------------------------------------


def test_search_hits_body_unique_word_and_title_word(service, seed):
    doc_ids = seed(
        resource_id="01SEEDRES0001",
        capture_id="01SEEDCAP0001",
        title="量子棉被的材料学综述",
        paragraphs=[
            "第一段完全无关的内容，讲天气与咖啡。",
            "第二段出现正文独有词「絮状超导纤维」，这是标题里没有的术语。",
            "第三段又是无关内容。",
        ],
    )
    assert len(doc_ids) == 4  # 标题 1 + 段落 3

    by_body = service.search("絮状超导纤维")
    assert by_body.total == 1
    assert len(by_body.hits) == 1
    assert by_body.mode == "fts"  # P3-2：5 字 CJK 走 trigram FTS 主通道
    hit = by_body.hits[0]
    assert hit.doc_id == doc_ids[2]
    assert "絮状超导纤维" in hit.snippet
    # P3-2 起 score 有值：FTS = 1/(1+bm25 位次) ∈ (0,1]（口径见 search.keyword）
    assert hit.score is not None and 0 < hit.score <= 1
    assert hit.coverage == "metadata_only"

    by_title = service.search("量子棉被")
    assert by_title.total >= 1
    assert any("量子棉被" in (h.title or "") or "量子棉被" in h.snippet for h in by_title.hits)


def test_search_snippet_capped_at_200(service, seed):
    filler = "铺垫文字内容。" * 30  # 远超 200 字符
    needle = "唯一命中锚点词"
    seed(
        resource_id="01SEEDLONG0001",
        capture_id="01SEEDLONGCAP1",
        title=None,
        paragraphs=[filler + needle + filler],
    )
    outcome = service.search(needle)
    assert len(outcome.hits) == 1
    snippet = outcome.hits[0].snippet
    assert len(snippet) <= 200
    assert needle in snippet


def test_search_percent_query_does_not_explode(service, seed):
    seed(
        resource_id="01SEEDPCT00001",
        capture_id="01SEEDPCTCAP01",
        title="折扣力度五折",
        paragraphs=["满 50% 减免的优惠说明", "纯下划线_ab_也该被转义"],
    )
    outcome = service.search("50%")
    assert outcome.total == 1
    assert len(outcome.hits) == 1
    assert "50%" in outcome.hits[0].snippet
    # % 不再当通配符：不命中任何行的查询返回空而非全表
    empty = service.search("99%")
    assert empty.total == 0 and empty.hits == ()
    # _ 也不再当单字符通配符
    underscore = service.search("xaX")  # 命中 "_ab_" 需要 _ 当通配符才会发生
    assert underscore.total == 0


def test_search_per_resource_cap_and_total(service, seed):
    paragraphs = [f"资源甲第 {i} 段都包含关键词蓝鲸" for i in range(1, 6)]
    seed(
        resource_id="01SEEDCAPA0001",
        capture_id="01SEEDCAPACAP1",
        title="资源甲",  # 标题不含关键词（标题行不命中）
        paragraphs=paragraphs,
    )
    seed(
        resource_id="01SEEDCAPB0001",
        capture_id="01SEEDCAPBCAP1",
        title="资源乙也有蓝鲸",  # 标题行（ord=0 文档）本身命中
        paragraphs=["资源乙唯一一段包含蓝鲸"],
    )
    outcome = service.search("蓝鲸")
    # R03-T08 统一出口 total 口径：每资源≤3 封顶后可翻页集合（资源甲 5 段→3 + 资源乙 2 = 5）
    assert outcome.total == 5
    # 展示：资源甲封顶 3 段 + 资源乙 2 段 = 5
    assert len(outcome.hits) == 5
    per_resource: dict[str, int] = {}
    for hit in outcome.hits:
        per_resource[hit.resource_id] = per_resource.get(hit.resource_id, 0) + 1
    assert per_resource == {"01SEEDCAPA0001": 3, "01SEEDCAPB0001": 2}


def test_search_filters_platform_and_content_type(service, seed):
    seed(
        resource_id="01SEEDFLTA0001",
        capture_id="01SEEDFLTACAP1",
        platform="web",
        content_type="article",
        title="过滤测试文章",
        paragraphs=["包含过滤关键词的内容"],
    )
    seed(
        resource_id="01SEEDFLTB0001",
        capture_id="01SEEDFLTBCAP1",
        platform="bilibili",
        content_type="video",
        title="过滤测试视频",
        paragraphs=["包含过滤关键词的弹幕"],
    )
    assert len(service.search("过滤关键词", {"platform": "web"}).hits) == 1
    assert service.search("过滤关键词", {"platform": "web"}).hits[0].title == "过滤测试文章"
    assert len(service.search("过滤关键词", {"content_type": "video"}).hits) == 1
    assert service.search("过滤关键词", {"platform": "douyin"}).total == 0
    with pytest.raises(ValueError, match="platform/content_type"):
        service.search("关键词", {"author": "张三"})


def test_search_empty_query_rejected(service):
    with pytest.raises(ValueError, match="不能为空"):
        service.search("   ")


# ---------------------------------------------------------------------------
# read_span
# ---------------------------------------------------------------------------


def test_read_span_roundtrip(service, seed):
    doc_ids = seed(
        resource_id="01SEEDSPAN0001",
        capture_id="01SEEDSPANCAP1",
        title="span 读取测试",
        paragraphs=["这是第一段。", "这是第二段，包含独立时间戳语义。"],
    )
    span = service.read_span(doc_ids[2])
    assert span is not None
    assert span.text == "这是第二段，包含独立时间戳语义。"
    assert span.resource_id == "01SEEDSPAN0001"
    assert span.capture_id == "01SEEDSPANCAP1"
    assert span.ord == 2
    assert span.start_ms is None  # 文章段落无时间轴
    assert span.provenance["adapter"] == "backfill"
    assert span.provenance["adapter_revision"] == "p1-t8"


def test_read_span_missing_returns_none(service):
    assert service.read_span("01NOSUCHDOC") is None


# ---------------------------------------------------------------------------
# next_action 文案映射（铁律 6：三类失败分得清）
# ---------------------------------------------------------------------------


def test_next_action_text_distinguishes_failure_kinds():
    assert next_action_text(JobState.NEEDS_LOGIN) == (
        "需要登录态：该内容在登录墙后，等待用户用 ego-browser 路线或提供授权"
    )
    assert next_action_text("needs_client").startswith("需要客户端/渲染环境")
    assert next_action_text(JobState.UNAVAILABLE, "upstream_gone") == (
        "当前不可取得：upstream_gone"
    )
    assert next_action_text(JobState.RETRYABLE_FAILURE, "rate_limited") == (
        "自动重试已排队或需人工检查：rate_limited"
    )
    assert next_action_text(JobState.AWAITING_DEEP_READ) == (
        "无字幕视频等待深读授权（approve_deep_read）"
    )
    assert next_action_text(JobState.QUEUED) == "处理中"
    assert next_action_text(JobState.PROCESSING) == "处理中"
    assert next_action_text(JobState.CANCELLED) == "已取消"
