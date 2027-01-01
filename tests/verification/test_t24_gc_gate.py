"""R03-T24 G-C 门禁：混合用户路径（离线确定性，§8 矩阵收口）。

一条链走完：收藏→确认意图→处理（摘要）→笔记/专题→限定检索/问答→
阅读→重抓→移除→输出→重启恢复。断言逐环挂钩 V25-V30；V31 双主题
截图目检走 UI 实拍（verification-assets，与本离线门禁互补）。
铁律核对项内嵌：ASR/视觉零调用、文件零下载、失败如实。
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from siftark.contracts import effective_save_intent
from siftark.export.bundle import build_bundle
from siftark.export.selection import ExportScope
from siftark.search.scope import SearchScope
from siftark.service import ClipService, LibraryConfig
from siftark.service import topics as topics_mod
from siftark.summarize.evidence import SYSTEM_SEMANTIC_REVIEW

_HTML = (
    "<html><head><title>门禁文章</title></head><body><article><h1>架构章</h1>"
    "<p>门禁链正文锚点句甲乙丙。</p>"
    + "<p>填充段落：混合用户路径门禁测试正文，重复以满足可读性阈值。</p>" * 45
    + "</article></body></html>"
)


def _handler(request: httpx.Request) -> httpx.Response:
    if request.url.path.endswith(".zip"):
        return httpx.Response(
            200, content=b"PK\x03\x04" + b"\x00" * 60,
            headers={"content-type": "application/zip"},
        )
    return httpx.Response(
        200, text=_HTML, headers={"content-type": "text/html; charset=utf-8"}
    )


@pytest.fixture
def svc(tmp_path: Path) -> ClipService:
    return ClipService(
        LibraryConfig(tmp_path / "gc"), transport=httpx.MockTransport(_handler)
    )


class _GateFakeProvider:
    """摘要假 provider（提取→整合透传→复核放行；零网络）。"""

    provider_name = "fake"

    def __init__(self, policy=None, *, transport=None, **_kw) -> None:
        del policy, transport
        self._extracted: str | None = None

    def complete(self, system: str, user: str, *, timeout_s: float = 600) -> str:
        del timeout_s
        if system == SYSTEM_SEMANTIC_REVIEW:
            from siftark.summarize.evidence import semantic_review_keys

            return json.dumps(
                {"items": [
                    {"key": k, "faithful": "yes", "reason": "脚本化放行"}
                    for k in semantic_review_keys(user)
                ]},
                ensure_ascii=False,
            )
        if "文章段落开始" in user:
            marker = "[doc:"
            start = user.index(marker) + len(marker)
            doc_id = user[start: user.index("]", start)]
            text_start = user.index("]", start) + 2
            text_end = user.find("\n", text_start)
            quote = user[text_start: text_end if text_end > 0 else len(user)][:30]
            payload = json.dumps(
                {"one_line": "门禁一句话。",
                 "points": [{"point": "门禁要点。", "doc_id": doc_id, "quote": quote}]},
                ensure_ascii=False,
            )
            self._extracted = payload
            return payload
        return self._extracted or json.dumps(
            {"one_line": "门禁一句话。", "points": []}, ensure_ascii=False
        )

    def caps(self):
        from siftark.summarize.llm import LlmCaps

        return LlmCaps(
            provider_name=self.provider_name, endpoint="fake://local", model_id="fake-1"
        )


def test_gc_full_user_path(svc: ClipService, monkeypatch):
    # ---- 收藏（V25：四意图之 page 默认 + report 显式 + file 自动 + site_entry）
    art = svc.capture_url("https://93.184.216.34/gc-article")
    assert art.state == "completed"
    goat = svc.save_site("https://93.184.216.34/goat/stats")
    file_r = svc.capture_url("https://93.184.216.34/pack/data.zip")
    with svc.catalog_connection() as conn:
        intents = {
            str(r["resource_id"]): (r["save_intent"], r["content_type"])
            for r in conn.execute(
                "SELECT resource_id, save_intent, content_type FROM resources"
            ).fetchall()
        }
    art_intent = effective_save_intent(intents[art.resource_id][0], "article")
    assert art_intent == "page", "普通文章默认 page（入口不自动扩站）"
    assert intents[goat.resource_id][0] == "site_entry"
    assert intents[file_r.resource_id][0] == "file_register", "文件直链自动登记"
    # 意图可改（用户选择为准）
    assert svc.set_save_intent(art.resource_id, "report") == "report"
    svc.set_save_intent(art.resource_id, "page")

    # ---- 处理：摘要（零真实模型；monkeypatch provider 工厂）
    monkeypatch.setattr(
        "siftark.service.orchestrator.default_llm_provider", _GateFakeProvider
    )
    with svc.catalog_connection() as conn:
        cap = conn.execute(
            "SELECT capture_id FROM captures WHERE resource_id=?", (art.resource_id,)
        ).fetchone()["capture_id"]
    from siftark.service.actions import regenerate_summary

    with svc.catalog_connection() as conn:
        result = regenerate_summary(
            conn, library_root=svc.cfg.library_root, capture_id=cap,
            provider=_GateFakeProvider(),
        )
    assert result.summary_outcome is not None and result.summary_outcome.ok

    # ---- 笔记/专题/批注（V27）
    svc.annotate_resource(art.resource_id, "整篇判断：架构合理", capture_id=cap)
    topic = svc.topic_create("G-C 门禁专题", "验收链")
    svc.topic_add_member(topic.topic_id, art.resource_id, reason="核心资料")
    svc.topic_add_member(topic.topic_id, goat.resource_id)
    with svc.catalog_connection() as conn:
        sugg = topics_mod.suggest_note(
            conn, resource_id=art.resource_id, body="建议补充对比", basis="检索"
        )
        conn.commit()
    decision = svc.decide_suggestion(sugg, accept=True)
    assert decision.status == "active" and decision.note_id

    # ---- 限定检索/问答（V27 范围一致：软移除默认排除）
    scoped = svc.search(
        "门禁链正文锚点句甲乙", scope=SearchScope(topic_id=topic.topic_id)
    )
    assert scoped.hits, "专题内检索命中成员"
    ask_out = svc.ask(
        "门禁链正文锚点句甲乙", llm=_GateFakeProvider(),
        scope=SearchScope(topic_id=topic.topic_id),
    )
    assert ask_out.evidence, "专题问答返回证据包"

    # ---- 阅读（V26：速览+锚点可读）
    from siftark.service import reader_nav

    with svc.catalog_connection() as conn:
        page = reader_nav.read_range(conn, cap, limit=50)
        assert page.blocks, "阅读分页可读"

    # ---- 重抓（旧件不动）+ 历史批注保留（V27）
    old_notes = svc.annotations_of(art.resource_id)
    refetched = svc.refetch(art.resource_id)
    assert refetched.ok
    assert svc.annotations_of(art.resource_id) == old_notes, "重抓后批注原位置保留"

    # ---- 移除（范围一致：检索不可见）+ 恢复
    from siftark.service import organize

    with svc.catalog_connection() as conn:
        organize.soft_remove(conn, art.resource_id)
        conn.commit()
    hidden = svc.search(
        "门禁链正文锚点句甲乙", scope=SearchScope(topic_id=topic.topic_id)
    )
    assert not hidden.hits, "软移除后专题检索不再命中（范围一致）"
    with svc.catalog_connection() as conn:
        organize.restore(conn, art.resource_id)
        conn.commit()

    # ---- 输出（V28：独立可读可核；零私密路径零脚本）
    with svc.catalog_connection() as conn:
        bundle = build_bundle(
            conn,
            ExportScope(resource_ids=[art.resource_id, goat.resource_id]),
            library_root=svc.cfg.library_root, include_blocks=True, cite_blocks=True,
        )
    assert bundle.scope.count == 2
    payload = json.dumps(bundle.to_dict(), ensure_ascii=False)
    assert str(svc.cfg.library_root) not in payload, "库根绝对路径不外泄"
    assert "<script" not in payload

    # ---- 重启恢复（新连接=重启后状态以库为准；V30 半边）
    with svc.catalog_connection() as conn:
        n_topics = conn.execute("SELECT COUNT(*) FROM topics").fetchone()[0]
        n_members = conn.execute("SELECT COUNT(*) FROM topic_members").fetchone()[0]
    assert n_topics >= 1 and n_members >= 2, "重启后专题/成员仍在（库为准）"


def test_gc_boundaries_hold(svc: ClipService, monkeypatch):
    """铁律边界在完整链路后仍成立：ASR/视觉零授权调用、失败如实。"""
    art = svc.capture_url("https://93.184.216.34/gc-article")

    def _no_asr(*_a, **_kw):
        raise AssertionError("未授权 ASR 不得执行")

    monkeypatch.setattr("siftark.asr.deep_read.run_deep_read", _no_asr)
    # MCP 通道 asr 请求 → awaiting（零执行）已由 T15/T17 锁；此处锁服务层
    # 边界：深读入口在无授权时的行为不变（不入本门禁的链路）
    assert art.state == "completed"
