"""R03-T05/T06 渲染回退接线（主控）：HTTP 空壳 + 注入 FakeRenderer →
视图登记路径端到端（V06 管道级：视图块入 documents、未取得视图进质量
missing_detail、manifest method=controlled_render）。零网络零真实浏览器。
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from siftark.adapters.web.pipeline import capture_web_page
from siftark.catalog import init_db
from siftark.jobs import JobQueue, JobState
from siftark.policy import Policy, PolicyEngine
from siftark.policy.default import DEFAULT_POLICY_DICT

GOAT_DIR = Path(__file__).resolve().parent.parent / "fixtures" / "r3" and None
SHELL_HTML = "<html><head><title>动态页</title></head><body><div id=root></div></body></html>"
PAGE_URL = "https://render.example.test/report"


@pytest.fixture
def lib(tmp_path):
    conn = init_db(tmp_path / "catalog.sqlite")
    queue = JobQueue(conn, PolicyEngine(Policy.from_dict(DEFAULT_POLICY_DICT)))
    from siftark.jobs.ulid import new_ulid

    rid = new_ulid()
    conn.execute(
        "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type) VALUES (?, 'web', ?, NULL, 'unknown')",  # noqa: E501
        (rid, PAGE_URL),
    )
    conn.commit()
    job_id = queue.new_job(rid)  # queued 即合法入口态
    yield conn, queue, job_id, tmp_path, rid
    conn.close()


class _StaticRenderer:
    """最小 Renderer：一个取得视图（含表格）+ 一个未取得视图。"""

    name = "fake-static"

    def enforcement(self):  # noqa: ANN201 — 与 Renderer 协议 duck 兼容
        from siftark.render.result import RendererEnforcement

        return RendererEnforcement(
            navigation=True, redirect=False, subresource=False,
            popup=False, download=True,
        )

    def render(self, url: str, session) -> None:  # noqa: ANN001
        para = "这是受控渲染取得的视图正文段落，用于说明动态页面的内容获取。" * 12
        dom = (
            "<html><head><title>渲染报告</title></head><body><article>"
            "<h1>渲染视图标题</h1>"
            f"<p>{para}</p>"
            "<table><tr><th>指标</th></tr><tr><td>RENDER_TABLE_X1</td></tr></table>"
            "</article></body></html>"
        )
        session.emit_view(view_id="initial", discovered_via="default", dom=dom)
        session.mark_missing(
            view_id="compare", discovered_via="tab_button",
            reason="renderer_cannot_activate_view",
            next_action="手动导入或更强渲染器",
        )


def test_shell_with_renderer_lands_rendered_capture(lib):
    conn, queue, job_id, root, rid = lib

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, text=SHELL_HTML, headers={"Content-Type": "text/html; charset=utf-8"}
        )

    outcome = capture_web_page(
        conn, queue, job_id,
        library_root=root,
        policy=Policy.from_dict(DEFAULT_POLICY_DICT),
        transport=httpx.MockTransport(handler),
        renderer=_StaticRenderer(),
    )
    assert outcome.state is JobState.COMPLETED
    assert outcome.capture_id

    # documents：渲染视图的结构块（标题+表格行），origin=source，带视图标注
    rows = conn.execute(
        "SELECT kind, origin, text, meta FROM documents WHERE capture_id=? ORDER BY ord",  # noqa: E501
        (outcome.capture_id,),
    ).fetchall()
    texts = [r["text"] for r in rows]
    assert any("渲染视图标题" in t for t in texts)
    assert any("RENDER_TABLE_X1" in t for t in texts)
    assert all(r["origin"] == "source" for r in rows)
    assert all("rendered_view:initial" in (r["meta"] or "") for r in rows)

    # manifest：受控渲染方法 + 视图清单 + enforcement 如实
    manifest = json.loads(
        (root / "objects" / rid / "manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["provenance"]["method"] == "controlled_render"
    assert manifest["provenance"]["render"]["status"] == "partial"  # 有未取得视图
    view_ids = {v["view_id"]: v["obtained"] for v in manifest["provenance"]["render"]["views"]}
    assert view_ids == {"initial": True, "compare": False}

    # 质量：视图清单联动——未取得视图进 missing_detail，complete=0
    quality = conn.execute(
        "SELECT extract, index_status, missing_detail FROM capture_quality WHERE capture_id=?",  # noqa: E501
        (outcome.capture_id,),
    ).fetchone()
    missing = json.loads(quality["missing_detail"])
    assert any("compare" in m["aspect"] for m in missing)
    cap = conn.execute(
        "SELECT coverage_complete FROM captures WHERE capture_id=?",
        (outcome.capture_id,),
    ).fetchone()
    assert cap["coverage_complete"] == 0  # 视图未取得 → 不完整（如实）


def test_shell_without_renderer_stays_needs_client(lib):
    conn, queue, job_id, root, _rid = lib

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, text=SHELL_HTML, headers={"Content-Type": "text/html; charset=utf-8"}
        )

    outcome = capture_web_page(
        conn, queue, job_id,
        library_root=root,
        policy=Policy.from_dict(DEFAULT_POLICY_DICT),
        transport=httpx.MockTransport(handler),
    )
    # 默认零渲染：离线纪律——空壳如实 needs_client（零假正文）
    assert outcome.state is JobState.NEEDS_CLIENT
    assert outcome.error_category == "needs_client"
