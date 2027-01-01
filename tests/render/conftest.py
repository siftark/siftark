"""tests/render 公共夹具：全部离线——零网络、零真实浏览器、零真实库根。

- 网络闸门注入假 DNS 解析（任何 host → 公网 TEST-NET-3），fixture 域名
  不触发真实 DNS；
- GOAT 冻结 fixtures（tests/fixtures/r03/goat/）按 manifest 组装
  FakeRenderer：manifest.dom_note 的既定形态——dom-initial.html 单 DOM
  含全部 9 表，views/*.json 给各视图可见元数据，不为其他视图另造 DOM；
- 时间预算测试用 FakeClock（单调时钟可推进）。

触发器映射（fixture 既定形态）：views/initial.json 的 buttons 前三位与
manifest content_views 一一对应（GOAT 三内容页入口按钮），按位置配对。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from siftark.policy import NetworkGuard, Policy
from siftark.policy.default import DEFAULT_POLICY_DICT
from siftark.render import FakeRenderer, TableView, ViewSpec

#: 假 DNS 解析结果：TEST-NET-3（公网保留段，绝不命中内网清单）
_PUBLIC_ADDR = ["93.184.216.34"]

#: GOAT 冻结 fixtures 根
GOAT_DIR = Path(__file__).parent.parent / "fixtures" / "r03" / "goat"

#: tests/render 自己的 fixture（计算器等）
LOCAL_FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def policy() -> Policy:
    """默认政策（§3.4 默认 policy.json 形态）。"""
    return Policy.from_dict(DEFAULT_POLICY_DICT)


@pytest.fixture
def public_guard(policy: Policy) -> NetworkGuard:
    """DNS 解析恒返回公网地址的闸门：fixture 域名全部放行，零真实 DNS。"""
    return NetworkGuard(policy, resolver=lambda host: _PUBLIC_ADDR)


class FakeClock:
    """可推进的单调时钟（时间预算测试；t 只增不减）。"""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def fake_clock() -> FakeClock:
    return FakeClock()


@dataclass
class GoatFixtures:
    """GOAT 冻结 fixtures 的装载形态。"""

    manifest: dict
    base_html: str
    url: str
    content_views: list[str]
    buttons: list[str]

    def renderer(self, **kwargs) -> FakeRenderer:
        """按 manifest 组装三视图 FakeRenderer（kwargs 透传覆盖）。"""
        specs: list[ViewSpec] = []
        for idx, view_id in enumerate(self.content_views):
            view = json.loads((GOAT_DIR / f"views/{view_id}.json").read_text(encoding="utf-8"))
            visible = [(i, t) for i, t in enumerate(view["tables"]) if t["visible"]]
            specs.append(
                ViewSpec(
                    view_id,
                    trigger=None if idx == 0 else self.buttons[idx],
                    table_positions={i for i, _ in visible},
                    visible_tables=tuple(
                        TableView(id=t["id"], rows=t["rows"]) for _, t in visible
                    ),
                    text=view["bodyText"],
                )
            )
        return FakeRenderer(
            base_html=self.base_html, views=specs, total_tables=9, **kwargs
        )


@pytest.fixture
def goat() -> GoatFixtures:
    manifest = json.loads((GOAT_DIR / "manifest.json").read_text(encoding="utf-8"))
    initial = json.loads((GOAT_DIR / "views/initial.json").read_text(encoding="utf-8"))
    return GoatFixtures(
        manifest=manifest,
        base_html=(GOAT_DIR / "dom-initial.html").read_text(encoding="utf-8"),
        url=manifest["page"]["url"],
        content_views=list(manifest["page"]["content_views"]),
        buttons=[b["text"] for b in initial["buttons"]],
    )


@dataclass
class ScriptedRenderer:
    """脚本化渲染器：按序执行 session 操作（攻击矩阵/预算/旁路测试用）。

    script 每项 = (方法名, 参数元组)；方法返回值记入 events 供断言。
    """

    script: list[tuple[str, tuple]] = field(default_factory=list)
    events: list = field(default_factory=list)
    name: str = "scripted"

    def enforcement(self):  # noqa: ANN001 —— 与 Renderer 协议duck兼容即可
        from siftark.render import RendererEnforcement

        return RendererEnforcement.full()

    def render(self, url, session) -> None:  # noqa: ANN001
        for method, args in self.script:
            self.events.append(getattr(session, method)(*args))


@pytest.fixture
def scripted():
    """ScriptedRenderer 工厂（测试内定义脚本）。"""

    def _make(script: list[tuple[str, tuple]]) -> ScriptedRenderer:
        return ScriptedRenderer(script=script)

    return _make
