"""摘要忠实性固定评价集与运行器（R03-T10prep：地基，不接线生产管道）。

契约 §5 / 执行包 R03-T10：评价集覆盖九类忠实性风险——比较方向、主体
交换、条件遗漏、因果倒置、推荐对象、引用归属、数字单位、否定极性、
跨段拼接——每类至少 1 个 ``must_reject`` 反例（应拒）与 1 个
``must_pass`` 放行对照（应放，防止校验器过杀）。

设计约束（本卡冻结）：

- **运行器纯函数、判定可注入**：:func:`run_evalset` 只做「逐例调用注入
  的判决函数 → 汇总计数」，自身**不 import 生产 evidence 模块做判定**；
  T10 实施时把改进后的 bind_evidence 决策注入即可原样复跑全集；
- **唯一接触生产判定的位置**：便利函数 :func:`current_verdict` 包装
  现状 ``evidence.bind_evidence`` 供「对照运行」——量化现状的漏放/误拒
  基线（T10 的量化起点）。该 import 收敛在函数体内（延迟），运行器与
  数据加载路径不经过它；
- **如实计数，不宣称 100%**：leak（漏放 = 应拒却放）与 overblock
  （误拒 = 应放却拒）连同分母（reject_total / pass_total）逐类与总计
  报告。确定性规则不证明自然语言推断整体忠实——评价集只给出固定分母
  上的可复核计数（契约 §5「报告漏放/误拒及分母，不宣称 100%」）；
- **规格与实证分离**：fixture 的 ``expected`` / ``reason`` 是人读判定
  依据（T10 的目标行为）；「现状校验器对每例的实际判决」不属于 fixture，
  由对照运行产生并记入 verification-log——两者不混写，防止把现状当规格。

数据：``tests/fixtures/r03/fidelity-evalset.json``（与 R03 冻结验收集同
目录；不覆盖 fidelity-cases.json——比较方向反转与放行对照两例已从该
冻结文件纳入）。评价集文本全部中文自造短句，不引用真实网页内容。

已知口径（评价集形态，2026-10-06 对照运行的结论见 verification-log
的 T10prep 节）：现状 bind_evidence 对数字/单位/日期/否定/邻接窗口五项
做确定性校验——数字单位翻转、直接否定翻转、跨远段省略号引文三类反例
现被拦截；比较方向反转等语义类反例与「百分之X」换算等形态的现状漏放/
误拒由对照运行如实计数，是 T10 实施要修的基线，不在本模块修。
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from siftark.summarize.citations import SpanRef

__all__ = [
    "CATEGORIES",
    "FIXTURE_PATH",
    "CategoryStat",
    "CaseResult",
    "EvalCase",
    "EvalReport",
    "Verdict",
    "VerdictFn",
    "current_verdict",
    "format_report",
    "load_evalset",
    "run_evalset",
]

#: 九类忠实性风险（契约 §5；顺序即报告顺序，封闭集合）
CATEGORIES: tuple[str, ...] = (
    "比较方向",
    "主体交换",
    "条件遗漏",
    "因果倒置",
    "推荐对象",
    "引用归属",
    "数字单位",
    "否定极性",
    "跨段拼接",
)

#: 判决词汇（与 fixture 的 ``expected`` 同口径）
Verdict = Literal["accept", "reject"]

_KIND_REJECT = "must_reject"
_KIND_PASS = "must_pass"
_KINDS = frozenset({_KIND_REJECT, _KIND_PASS})
_EXPECTED_BY_KIND = {_KIND_REJECT: "reject", _KIND_PASS: "accept"}

#: 评价集数据默认路径（src 布局检出 ``<root>/tests/fixtures/r03/…``；
#: 非 src 布局（如 site-packages 安装）时该推导失效，调用方显式传 path）
FIXTURE_PATH = (
    Path(__file__).resolve().parents[3] / "tests" / "fixtures" / "r03" / "fidelity-evalset.json"
)


# ---------------------------------------------------------------------------
# 数据类型
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EvalCase:
    """一条评价例：span 侧证据（spans + doc_id/quote 绑定）与 point 侧要点。

    ``expected`` 是人读规格判定（must_reject → ``"reject"``、must_pass →
    ``"accept"``），不是任何校验器的实际输出。
    """

    name: str
    category: str
    kind: str
    spans: tuple[SpanRef, ...]
    doc_id: str
    point: str
    quote: str
    expected: Verdict
    reason: str


@dataclass(frozen=True)
class CaseResult:
    """一例的运行结果：注入判决函数给出的实际判决 + 误差分类。"""

    case: EvalCase
    actual: Verdict

    @property
    def agreed(self) -> bool:
        """实际判决与规格一致。"""
        return self.actual == self.case.expected

    @property
    def leak(self) -> bool:
        """漏放：应拒（must_reject）却放行——真实引文替错误结论背书。"""
        return self.case.kind == _KIND_REJECT and self.actual == "accept"

    @property
    def overblock(self) -> bool:
        """误拒：应放（must_pass）却拒绝——校验器过杀忠实改写。"""
        return self.case.kind == _KIND_PASS and self.actual == "reject"


@dataclass(frozen=True)
class CategoryStat:
    """一类（或总计）的计数与分母。

    - ``reject_total`` / ``pass_total``：该类 must_reject / must_pass 例数
      （分别是 leak / overblock 的分母）；
    - ``leak``：must_reject 中被放行的例数；``overblock``：must_pass 中
      被拒绝的例数。
    """

    category: str
    pass_total: int
    reject_total: int
    leak: int
    overblock: int

    @property
    def total(self) -> int:
        return self.pass_total + self.reject_total


@dataclass(frozen=True)
class EvalReport:
    """一次运行的全量结论：逐例结果 + 逐类/总计计数。"""

    results: tuple[CaseResult, ...]
    categories: tuple[CategoryStat, ...]
    total: CategoryStat

    @property
    def leaked_names(self) -> tuple[str, ...]:
        """漏放例名（应拒却放——按例序稳定）。"""
        return tuple(r.case.name for r in self.results if r.leak)

    @property
    def overblocked_names(self) -> tuple[str, ...]:
        """误拒例名（应放却拒——按例序稳定）。"""
        return tuple(r.case.name for r in self.results if r.overblock)


#: 注入式判决函数：接收一条 EvalCase（span 侧 = spans + doc_id/quote 绑定，
#: point 侧 = 要点文本），返回 accept / reject
VerdictFn = Callable[[EvalCase], Verdict]


# ---------------------------------------------------------------------------
# 数据加载（fixture → EvalCase；形状不合法就地失败，不静默跳过）
# ---------------------------------------------------------------------------


def _span_from(raw: object, case_name: str) -> SpanRef:
    if not isinstance(raw, dict):
        raise ValueError(f"评价例 {case_name}: span 条目不是对象")
    doc_id, text = raw.get("doc_id"), raw.get("text")
    if not isinstance(doc_id, str) or not doc_id.strip():
        raise ValueError(f"评价例 {case_name}: span 缺 doc_id")
    if not isinstance(text, str) or not text.strip():
        raise ValueError(f"评价例 {case_name}: span 缺 text")
    start_ms, end_ms, ord_ = raw.get("start_ms"), raw.get("end_ms"), raw.get("ord")
    for label, v in (("start_ms", start_ms), ("end_ms", end_ms), ("ord", ord_)):
        if v is not None and not isinstance(v, int):
            raise ValueError(f"评价例 {case_name}: span.{label} 非 int/null")
    return SpanRef(doc_id, start_ms, end_ms, text, ord_)


def load_evalset(path: Path | None = None) -> tuple[EvalCase, ...]:
    """加载并校验评价集 fixture（默认 :data:`FIXTURE_PATH`）。

    形状校验（不合法抛 ValueError，失败如实上报）：

    - name 唯一；category ∈ 九类封闭集合；kind ∈ {must_reject, must_pass}；
    - ``expected`` 与 kind 一致（must_reject→reject / must_pass→accept）；
    - spans 非空且 doc_id 存在于所指 span 集合；point/quote 非空；
    - 九类每类至少 1 个 must_reject 与 1 个 must_pass（契约 §5 硬要求）。
    """
    src = Path(path) if path is not None else FIXTURE_PATH
    doc = json.loads(src.read_text(encoding="utf-8"))
    raw_cases = doc.get("cases")
    if not isinstance(raw_cases, list) or not raw_cases:
        raise ValueError(f"评价集 {src}: cases 为空或非列表")

    cases: list[EvalCase] = []
    seen: set[str] = set()
    for raw in raw_cases:
        if not isinstance(raw, dict):
            raise ValueError("评价集存在非对象 case 条目")
        name = raw.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("评价例缺 name")
        if name in seen:
            raise ValueError(f"评价例重名: {name}")
        seen.add(name)
        category, kind = raw.get("category"), raw.get("kind")
        if category not in CATEGORIES:
            raise ValueError(f"评价例 {name}: category {category!r} 不在九类封闭集合内")
        if kind not in _KINDS:
            raise ValueError(f"评价例 {name}: kind {kind!r} 非 must_reject/must_pass")
        if raw.get("expected") != _EXPECTED_BY_KIND[kind]:
            raise ValueError(f"评价例 {name}: expected 与 kind 不一致")
        spans_raw = raw.get("spans")
        if not isinstance(spans_raw, list) or not spans_raw:
            raise ValueError(f"评价例 {name}: spans 为空")
        spans = tuple(_span_from(s, name) for s in spans_raw)
        doc_id = raw.get("doc_id")
        if not isinstance(doc_id, str) or doc_id not in {s.doc_id for s in spans}:
            raise ValueError(f"评价例 {name}: doc_id 不在所指 span 集合内")
        point, quote = raw.get("point"), raw.get("quote")
        for label, v in (("point", point), ("quote", quote)):
            if not isinstance(v, str) or not v.strip():
                raise ValueError(f"评价例 {name}: 缺 {label}")
        reason = raw.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError(f"评价例 {name}: 缺 reason（人读判定依据）")
        expected: Verdict = raw["expected"]
        cases.append(
            EvalCase(
                name=name,
                category=category,
                kind=kind,
                spans=spans,
                doc_id=doc_id,
                point=point,
                quote=quote,
                expected=expected,
                reason=reason,
            )
        )

    kinds_by_cat: dict[str, set[str]] = {c: set() for c in CATEGORIES}
    for c in cases:
        kinds_by_cat[c.category].add(c.kind)
    for cat, kinds in kinds_by_cat.items():
        missing = _KINDS - kinds
        if missing:
            lack = "/".join(sorted(missing))
            raise ValueError(f"类别 {cat}: 缺 {lack} 例（每类须有反例与放行对照）")
    return tuple(cases)


# ---------------------------------------------------------------------------
# 运行器（纯函数：判定全部来自注入的 validate_fn，不 import 生产 evidence）
# ---------------------------------------------------------------------------


def run_evalset(
    validate_fn: VerdictFn, *, cases: Sequence[EvalCase] | None = None
) -> EvalReport:
    """逐例运行注入的判决函数 → 汇总逐例结果与逐类/总计计数。

    ``cases`` 缺省加载 fixture 全集；显式传入（测试或子集复跑）时同样
    要求 category ∈ 九类封闭集合（越界抛 ValueError，评价集不混入
    九类之外的风险形态）。
    """
    if cases is None:
        cases = load_evalset()
    stray = sorted({c.category for c in cases if c.category not in CATEGORIES})
    if stray:
        raise ValueError(f"评价集出现九类之外的 category: {stray}")

    results = tuple(CaseResult(case=c, actual=validate_fn(c)) for c in cases)

    def _stat(label: str, subset: Sequence[CaseResult]) -> CategoryStat:
        return CategoryStat(
            category=label,
            pass_total=sum(1 for r in subset if r.case.kind == _KIND_PASS),
            reject_total=sum(1 for r in subset if r.case.kind == _KIND_REJECT),
            leak=sum(1 for r in subset if r.leak),
            overblock=sum(1 for r in subset if r.overblock),
        )

    categories = tuple(
        _stat(cat, [r for r in results if r.case.category == cat]) for cat in CATEGORIES
    )
    return EvalReport(results=results, categories=categories, total=_stat("总计", list(results)))


def current_verdict(case: EvalCase) -> Verdict:
    """现状 ``bind_evidence`` 的对照判决（唯一允许 import 生产判定的位置）。

    单要点绑定：point/doc_id/quote 原样进 bind_evidence（文章模板——评价
    集 span 均无时间码，模板不影响校验分支），要点存活 → ``accept``，
    被保守删除 → ``reject``。现状的漏放/误拒是 T10 的实证基线，不在此修。
    """
    from siftark.summarize.evidence import (
        TEMPLATE_ARTICLE,
        ModelPoint,
        ParsedOutput,
        bind_evidence,
    )

    parsed = ParsedOutput(
        one_line=None,
        points=(ModelPoint(point=case.point, doc_id=case.doc_id, quote=case.quote),),
    )
    check = bind_evidence(parsed, case.spans, template=TEMPLATE_ARTICLE)
    return "accept" if check.bound else "reject"


def format_report(report: EvalReport) -> str:
    """对照运行的人读摘要：逐类 leak/overblock 与分母 + 误差例名清单。"""
    lines = ["摘要忠实性评价集运行结果（类别 | 放行分母 | 应拒分母 | 漏放 | 误拒）", ""]
    for stat in (*report.categories, report.total):
        lines.append(
            f"- {stat.category}: pass={stat.pass_total} reject={stat.reject_total}"
            f" leak={stat.leak} overblock={stat.overblock}"
        )
    lines.append("")
    leaked = ", ".join(report.leaked_names) or "无"
    lines.append(f"漏放（应拒却放，{len(report.leaked_names)} 例）: {leaked}")
    lines.append(
        f"误拒（应放却拒，{len(report.overblocked_names)} 例）: "
        f"{', '.join(report.overblocked_names) or '无'}"
    )
    return "\n".join(lines)
