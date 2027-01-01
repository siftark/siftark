"""纸燕（Siftark）的出版条件。只检查已读原文与出处，不控制模型轮次。"""

from __future__ import annotations

import json
import re
from decimal import Decimal
from typing import Any

from siftark.agent.tools import AgentTools
from siftark.agent.types import AgentSource, DraftAnswer, sanitize_urls_in_object
from siftark.summarize.evidence import answer_evidence_failures

INLINE_CITATIONS = re.compile(r"\[(来源\d+)\]")
_BARE_CITATIONS = re.compile(r"(?<!\[)来源\d+")
_ENGLISH_NAMES = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z][A-Za-z0-9_+-]{2,}(?![A-Za-z0-9_])")
_GENERIC_TECHNICAL_WORDS = frozenset(
    {
        "agent",
        "agents",
        "markdown",
        "skill",
        "skills",
        "repo",
        "product",
        "context",
        "token",
        "tokens",
        "api",
        "url",
        "html",
        "json",
        "css",
        "llm",
        "asr",
        "pdf",
    }
)
_QUANTITY = re.compile(
    r"(?P<bound>不超过|不高于|不大于|不少于|不低于|不小于|"
    r"不到|少于|小于|低于|不足|超过|多于|大于|高于|至少|最少|至多|最多|"
    r"大约|大概|约|近)?\s*(?P<number>\d+(?:,\d{3})*(?:\.\d+)?)\s*"
    r"(?P<unit>毫秒|秒钟|秒鐘|秒|分钟|分鐘|小时|小時|天|年|美元|元|%|％)"
)
_BOUND_KIND = {
    **dict.fromkeys(("不到", "少于", "小于", "低于", "不足"), "lt"),
    **dict.fromkeys(("超过", "多于", "大于", "高于"), "gt"),
    **dict.fromkeys(("至少", "最少", "不少于", "不低于", "不小于"), "ge"),
    **dict.fromkeys(("至多", "最多", "不超过", "不高于", "不大于"), "le"),
    **dict.fromkeys(("约", "大约", "大概", "近"), "approximate"),
    "": "equal",
}
_UNIT_ALIASES = {"分鐘": "分钟", "小時": "小时", "秒钟": "秒", "秒鐘": "秒", "％": "%"}
_SUPPORTS_BOUND = {
    "lt": {"lt", "le"},
    "gt": {"gt", "ge"},
    "le": {"le"},
    "ge": {"ge"},
    "equal": {"le", "ge"},
    "approximate": set(),
}
_QUANTITY_SUFFIX = re.compile(r"\s*(不到|以内|以內|以下|以上|左右|上下)")
_SUFFIX_KIND = {
    "不到": "lt",
    "以内": "le",
    "以內": "le",
    "以下": "le",
    "以上": "ge",
    "左右": "approximate",
    "上下": "approximate",
}
_QUANTITY_UNCERTAINTY = re.compile(
    r"不是|并非|並非|不能|无法|無法|没有|沒有|是否|假设|假設|如果|若|"
    r"不代表|不等于|不等於|不足以|不一定|不支持|没|未|无|無|否"
)
_QUANTITY_CLAIM_NEGATION = re.compile(r"不|没|未|无|無|否|莫|别|別|勿")
_QUANTITY_SYMBOL = re.compile(r"[<>＜＞≤≥≦≧≠≈~～−﹣－]\s*$")


def validation_detail(problems: list[str]) -> str:
    """Keep useful local diagnostics without persisting draft text or names."""
    categories = (
        ("英文名称", "英文名称与原文对应"),
        ("说话人身份", "观点与说话人的归属"),
        ("数字", "数字与出处"),
        ("引文", "引用文字与原文"),
        ("没有引用", "事实的出处"),
        ("需要附", "事实的出处"),
        ("source_refs", "事实的出处"),
        ("编号", "引用位置"),
        ("简短", "回答篇幅"),
        ("过长", "回答篇幅"),
        ("字段标签", "回答格式"),
        ("内部处理参数", "回答格式"),
    )
    details = []
    for problem in problems[:8]:
        category = next((label for marker, label in categories if marker in problem), "内容与来源")
        # Extract only validator-owned labels/integers, never the free text of
        # a topic, an unsupported brand, a quotation, or a model's suggestion.
        field = re.match(r"^(回答片段|概述|收藏收获|主题|缺件)(\d{1,4})?", problem)
        prefix = "" if field is None else field[0] + "："
        details.append(prefix + category)
    return "正在检查 " + "；".join(dict.fromkeys(details)) + "。正根据原文修正。"


def draft_problems(
    draft: DraftAnswer, toolkit: AgentTools, mode: str, *, question: str = ""
) -> list[str]:
    known = {source.ref: source for source in toolkit.sources}
    unverified_speakers = _unverified_speaker_refs(toolkit)
    problems: list[str] = []
    if (
        mode == "chat"
        and _brief_requested(question)
        and len(INLINE_CITATIONS.sub("", draft.answer_md).strip()) > 240
    ):
        problems.append(
            "用户要求简短，请把正文压缩到180字内，用两三句或三点直接回答，"
            "保留必要引用，不重复列出处网址或长背景"
        )
    texts = {
        **({"回答": draft.answer_md} if mode == "chat" else {}),
        "概述": draft.overview,
        "收藏收获": draft.takeaway,
        **{f"主题{index}": point.text for index, point in enumerate(draft.points, 1)},
        **{f"缺件{index}": item for index, item in enumerate(draft.missing, 1)},
    }
    for label, text in texts.items():
        if re.search(
            r"</?(?:answer_md|overview|points|takeaway|missing|source_refs)\b[^>]*>",
            without_code(text),
        ):
            problems.append(label + "含结构化字段标签，请只输出自然语言正文，不写XML字段标签")
        if re.search(
            r"\b(?:notes_read|scope_complete|blocks_used|total_blocks|model_calls|tool_calls)\s*[:=]",
            text,
        ):
            problems.append(label + "含内部处理参数，请改成普通用户能理解的说明或省略")
        unknown = set(INLINE_CITATIONS.findall(text)) - known.keys()
        if unknown:
            problems.append(
                f"{label}引用了未在本轮实际读取的编号：{'、'.join(sorted(unknown))}；"
                "请只用已读合并来源的 ref"
            )
        bare = _BARE_CITATIONS.findall(text)
        if bare:
            problems.append(
                f"{label}含裸来源编号{'、'.join(dict.fromkeys(bare))}；"
                "请逐个使用 [来源N]，不要写编号范围"
            )
    if mode == "chat" and known and not INLINE_CITATIONS.search(draft.answer_md):
        problems.append("回答的事实结论需要附 [来源N]")
    if mode == "chat" and unverified_speakers:
        for label, body in [
            ("回答", draft.answer_md),
            *((f"缺件{index}", text) for index, text in enumerate(draft.missing, 1)),
        ]:
            for index, unit in enumerate(_citation_units(without_code(body)), 1):
                if not INLINE_CITATIONS.search(unit) and re.search(
                    r"(?:(?:这|该)(?:支|个|段|条|篇)?(?:视频|影片)|视频|影片|本片)"
                    r"(?:也|主要|在|是)?"
                    r"(?:讲|说|提出|指出|介绍|讨论|包含|强调|建议|展示|围绕|把|将|以|用|提到|"
                    r"给|提供|教(?:你|会|我们|大家|了|的是|的|如何))",
                    unit,
                ):
                    problems.append(
                        f"{label}片段{index}介绍了视频内容却没有引用。请为这句事实附实际支持的"
                        "[来源N]，或删除背景开场直接回答问题；下文引用不能替代这句引用。"
                    )
    for index, point in enumerate(draft.points, 1):
        label = f"主题{index}「{INLINE_CITATIONS.sub('', point.text)[:32]}」"
        if not point.source_refs or any(ref not in known for ref in point.source_refs):
            problems.append(label + "需要用 source_refs 绑定本轮实际已读的合并来源")
            continue
        inline = set(INLINE_CITATIONS.findall(point.text))
        if inline - set(point.source_refs):
            problems.append(label + "行内引用也必须列入该主题的 source_refs")
        failures = answer_evidence_failures(
            point.text, [known[ref].text for ref in point.source_refs]
        )
        if failures:
            problems.append(_evidence_feedback(label, point.source_refs, failures))
        problems.extend(
            subtitle_name_problems(label, point.text, point.source_refs, known, unverified_speakers)
        )
        problems.extend(_quantity_bound_problems(label, point.text, point.source_refs, known))
        problems.extend(
            _speaker_attribution_problems(label, point.text, point.source_refs, unverified_speakers)
        )
    bound_texts = [
        (f"{label}{index}", text)
        for label, body in (("概述", draft.overview), ("收藏收获", draft.takeaway))
        for index, text in enumerate(_citation_claims(body), 1)
    ]
    bound_texts.extend(
        (f"缺件{item_index}片段{index}", text)
        for item_index, body in enumerate(draft.missing, 1)
        for index, text in enumerate(_citation_claims(body), 1)
    )
    if mode == "chat":
        bound_texts.extend(
            (f"回答片段{index}", text)
            for index, text in enumerate(_citation_claims(draft.answer_md), 1)
        )
    for label, text in bound_texts:
        refs = list(dict.fromkeys(INLINE_CITATIONS.findall(text)))
        if all(ref in known for ref in refs):
            # Markdown numbering is presentation, but quantities in the item
            # still need its own evidence. An uncited fact cannot borrow refs
            # from another paragraph.
            # _citation_claims removed structural markers using the full
            # unit's balanced formatting before it split trailing citations.
            failures = answer_evidence_failures(text, [known[ref].text for ref in refs])
            if failures:
                problems.append(_evidence_feedback(label, refs, failures))
            problems.extend(subtitle_name_problems(label, text, refs, known, unverified_speakers))
            problems.extend(_quantity_bound_problems(label, text, refs, known))
            problems.extend(_speaker_attribution_problems(label, text, refs, unverified_speakers))
    if mode == "summary":
        if toolkit._doc_ranges and not draft.points:
            problems.append("请为已读正文至少归纳一个有来源的主题点")
        if toolkit._doc_ranges and toolkit.chars_read >= 1_000 and not 3 <= len(draft.points) <= 6:
            problems.append("有正文时请归纳 3–6 个主题要点，合并重复摘句")
        if not draft.overview.strip() or not draft.takeaway.strip():
            problems.append("资料整理必须包含整体概述与结合收藏目的的收获")
        for label in ("概述", "收藏收获"):
            if texts[label].strip() and known and not INLINE_CITATIONS.search(texts[label]):
                problems.append(label + "需要附实际支持内容的 [来源N]")
        if len(draft.answer_md) > 600:
            problems.append("summary 的 answer_md 只写1–3句引导，完整内容写在概述、主题和收获中")
        for index, point in enumerate(draft.points, 1):
            if len(INLINE_CITATIONS.sub("", point.text)) > 260:
                problems.append(f"主题{index}过长，请压缩到80–180字，只保留最关键观点与例子")
    return list(dict.fromkeys(problems))


def _quantity_context_ambiguous(
    text: str, position: int, *, end: int | None = None, source: bool = False
) -> bool:
    # A sentence's negation or condition is not limited to a few characters
    # before the number. Unparsed operators must not silently mean equality.
    prefix = re.split(r"[。；;!?！？\n]", text[:position])[-1]
    if source:
        # Subtitle windows can concatenate many unpunctuated utterances.
        # A condition from hundreds of characters earlier is not evidence
        # about this quantity. This local hint is not a semantic proof.
        prefix = prefix[-128:]
    else:
        # A denial can follow the quoted quantity. Exclude the quantity
        # itself so its bound word (e.g. 不到) is not mistaken for a denial.
        suffix = re.split(r"[。；;!?！？\n]", text[end:], maxsplit=1)[0] if end else ""
        prefix += suffix
    if not source and _QUANTITY_CLAIM_NEGATION.search(prefix):
        # Do not reinterpret an unparsed denial as an affirmative bound.
        # Semantic review still checks whether the denial itself is faithful.
        return True
    return bool(_QUANTITY_UNCERTAINTY.search(prefix) or _QUANTITY_SYMBOL.search(prefix))


def _quantity_bound_problems(
    label: str, text: str, refs: list[str], known: dict[str, AgentSource]
) -> list[str]:
    """Catch added numeric inequalities; semantic review still checks meaning.

    Only compare the same explicitly written Arabic value and unit. Chinese
    number spellings, unit conversion, negation, conditions and multiple
    conflicting occurrences are left to semantic review, not treated as proof.
    This shape check never proves that two quantities describe the same object.
    """
    failures = []
    body = without_code(text)
    for claim in _QUANTITY.finditer(body):
        if claim.start() and body[claim.start() - 1] == "-":
            continue
        kind = _BOUND_KIND[claim["bound"] or ""]
        if _quantity_context_ambiguous(body, claim.start(), end=claim.end()):
            continue
        if kind not in ("lt", "gt", "le", "ge"):
            continue
        value = Decimal(claim["number"].replace(",", ""))
        unit = _UNIT_ALIASES.get(claim["unit"], claim["unit"])
        candidates = []
        ambiguous = False
        for ref in refs:
            if ref not in known:
                continue
            source = known[ref].text
            quantities = [
                item
                for item in _QUANTITY.finditer(source)
                if _UNIT_ALIASES.get(item["unit"], item["unit"]) == unit
            ]
            # Multiple values for one unit can describe different metrics.
            # Without understanding their objects, no one is an equal-value
            # proof for this claim; let the mandatory semantic gate decide.
            if len({Decimal(item["number"].replace(",", "")) for item in quantities}) > 1:
                ambiguous = True
                continue
            for item in quantities:
                if Decimal(item["number"].replace(",", "")) != value:
                    continue
                if item.start() and source[item.start() - 1] == "-":
                    ambiguous = True
                    continue
                if _quantity_context_ambiguous(source, item.start(), source=True):
                    ambiguous = True
                    continue
                source_kind = _BOUND_KIND[item["bound"] or ""]
                suffix = _QUANTITY_SUFFIX.match(source, item.end())
                if suffix:
                    suffix_kind = _SUFFIX_KIND[suffix[1]]
                    if source_kind != "equal" and source_kind != suffix_kind:
                        ambiguous = True
                        continue
                    source_kind = suffix_kind
                candidates.append(source_kind)
        # No literal equivalent, or conflicting/conditional occurrences,
        # cannot establish a relation here; retain the existing semantic gate.
        if ambiguous or not candidates or len(set(candidates)) != 1:
            continue
        if kind not in _SUPPORTS_BOUND[candidates[0]]:
            failures.append(
                f"{label}「{claim[0].strip()}」的数量界限未由本片段所引原文支持。"
                "相同数字不能证明不到/超过/至少/最多；保留原文界限或合引实际依据。"
            )
    return failures


def _speaker_attribution_problems(
    label: str, text: str, refs: list[str], unverified_speakers: set[str]
) -> list[str]:
    """Do not assign unlabelled speech to a publisher or invent an identity.

    A caption may explicitly discuss the creator of a tool or book. That role
    is a content claim for semantic review, not the identity of its speaker.
    Bind this guard to the claim's own sources, and ignore code and explicit
    statements that the speaker's identity is unavailable.
    """
    if not set(refs) & unverified_speakers:
        return []
    prose = re.sub(r"《[^》\n]+》", "", without_code(text))
    for clause in re.split(r"[，。；！？,;!?\n]", prose):
        for match in re.finditer("作者", clause):
            before, after = clause[: match.start()], clause[match.end() :]
            # A qualified third-party creator is still checked against the
            # cited caption by the reviewer. An unrelated mention elsewhere
            # cannot qualify an unlabelled '作者' in this clause.
            if re.search(
                r"(?:skill|工具|项目|书籍|书|文章|网页|论文|作品|清单|设计规则)"
                r"\s*(?:的)?\s*(?:创)?$",
                before,
                re.IGNORECASE,
            ):
                continue
            if re.search(
                r"(?:无法|不能|未能|尚未|没有(?:证据)?|未|缺乏(?:证据|依据)(?:来)?)(?:明确)?"
                r"(?:确认|核实|确定|认定|证明|判断|辨认|标明|识别)"
                r"(?:(?:这|该)(?:段话|句话|种说法|个观点)(?:中的|的)?|这些经历|说话人)?"
                r"(?:(?:是否)?(?:为|是|属于|出自|来自)|谁(?:是|为))?"
                r"(?:视频|影片|本片)?(?:的)?$",
                before,
            ):
                continue
            if re.search(
                r"(?:不确定|不清楚|不知道)(?:谁(?:是|为)|是否(?:为|是|属于|出自|来自)?)?"
                r"(?:视频|影片|本片)?(?:的)?$",
                before,
            ):
                continue
            identity_tail = INLINE_CITATIONS.sub("", after).strip()
            if re.fullmatch(
                r"(?:的)?(?:身份|信息|姓名|是谁)?(?:尚)?(?:未知|不明|不详|尚待核实)",
                identity_tail,
            ):
                continue
            if re.match(
                r"(?:的)?(?:身份|信息|姓名|是谁)?(?:尚)?"
                r"(?:未(?:能)?|没有|无法|不能)(?:明确)?"
                r"(?:确认|核实|确定|标明|标注|识别)(?:[。；！？\s]|$)",
                after,
            ):
                continue
            return [
                label + "的字幕没有已核实说话人身份，请写“视频提出/视频引述”，"
                "不要把未标明的说话人当成视频作者；若原文明确谈工具、项目或书的"
                "创作者，请明确写“skill作者/工具作者/书的作者”，并由对应来源支持；"
                "多个第一人称经历分句写“另有说法”"
            ]
    return []


def subtitle_name_problems(
    label: str, text: str, refs: list[str], known: dict[str, Any], video_refs: set[str]
) -> list[str]:
    """Conservatively avoid inventing English tool names from ambiguous captions.

    This is a narrow spelling guard, not proof of all named-entity semantics.
    Case differences and the cited source union are accepted. Captions may join
    a name to the generic suffix REPO (GITHUBREPO); split only that whole suffix,
    never arbitrary substrings. Semantic review still checks the actual claim.
    Generic vocabulary and explicitly unconfirmed names can remain ordinary language.
    """
    if not set(refs) & video_refs:
        return []
    words = set().union(*(_source_name_words(known[ref]) for ref in refs))
    missing = []
    for match in _ENGLISH_NAMES.finditer(text):
        name = match[0]
        if name.casefold() in words | _GENERIC_TECHNICAL_WORDS:
            continue
        before = text[max(0, match.start() - 24) : match.start()]
        if re.search(
            r"(?:(?:未提到|没有提到|没提到|未提及)|"
            r"(?:未明确|未确定|未确认|不确定|无法确认|无法确定|不能确认|尚不能确认)"
            r"(?:是否(?:为|是)?|是不是|是|为|(?:工具|模型|名称|品牌)(?:是否)?(?:为|是)?)?)"
            r"[\s`]*$",
            before,
        ):
            continue
        missing.append(name)
    if not missing:
        return []
    candidates = [
        ref
        for ref, source in known.items()
        if ref not in refs
        and any(name.casefold() in _source_name_words(source) for name in missing)
    ]
    hint = (
        "已读来源中出现相关词形的定位线索："
        + "、".join(candidates[:6])
        + "。这些只是定位线索，须重新核对每个子事实；不能机械补引用，也不改变来源编号。"
        if candidates
        else ""
    )
    return [
        label
        + "包含所引字幕尚不能核实的英文名称："
        + "、".join(dict.fromkeys(missing))
        + "。不要根据常识或发音把模糊字幕补成具体工具品牌；"
        "请引用本轮确实含该名称的原文，或改成忠实的泛称、明确说明名称尚不确定。" + hint
    ]


def _source_name_words(source: Any) -> set[str]:
    original = source.text + "\n" + source.title + "\n" + (source.url or "")
    words = {match[0].casefold() for match in _ENGLISH_NAMES.finditer(original)}
    return words | {word[:-4] for word in words if re.fullmatch(r"[a-z]{3,}repo", word)}


def _brief_requested(question: str) -> bool:
    # A whole-answer cap must not apply to a negated request or a short opening
    # followed by a detailed section. In ambiguous cases, keep the user's space
    # to ask for depth; the normal prompt still encourages a concise answer.
    if re.search(r"详细|展开|深入|全面|完整", question) or re.search(
        r"(?:不要|不必|无需|不用|别|不需要)[^，。；？！?\n]{0,8}"
        r"(?:简短|简洁|简要|两句话|三句话|两三句)",
        question,
    ):
        return False
    return bool(
        re.search(
            r"(?:请|用|只|最多|直接)[^。？！?\n]{0,12}(?:简短|简洁|简要|两句话|三句话|两三句)"
            r"|请直接告诉我|^简短回答",
            question,
        )
    )


def _evidence_feedback(label: str, refs: list[str], failures: tuple[str, ...]) -> str:
    details = [
        failure.replace("numbers not in evidence:", "未被这些来源支持的数字：").replace(
            "quote not found in evidence (head:", "未找到对应原文的引文（开头："
        )
        for failure in failures
    ]
    return (
        label
        + "绑定"
        + "".join(f"[{ref}]" for ref in refs)
        + "："
        + "；".join(details)
        + "。请补绑定本轮已读且确实含该事实的合并来源，或按原文修正具体数字/引文；"
        "不要增加未经原文支持的事实，也不需要把整个主题改成摘句"
    )


def _unverified_speaker_refs(toolkit: AgentTools) -> set[str]:
    resource_ids = sorted({source.resource_id for source in toolkit.sources if source.resource_id})
    if not resource_ids:
        return set()
    video_ids = {
        row[0]
        for row in toolkit.conn.execute(
            "SELECT resource_id FROM resources WHERE content_type='video' AND resource_id IN ("
            + ",".join("?" for _ in resource_ids)
            + ")",
            resource_ids,
        )
    }
    return {
        source.ref
        for source in toolkit.sources
        if source.resource_id in video_ids and source.start_ms is not None
    }


def _citation_units(text: str) -> list[str]:
    """Keep citation authority within a paragraph or list item, preserving code."""
    units: list[str] = []
    lines: list[str] = []
    fence: str | None = None

    def flush() -> None:
        if lines:
            units.append("\n".join(lines).strip())
            lines.clear()

    for line in text.splitlines():
        marker = re.match(r"^\s{0,3}(`{3,}|~{3,})", line)
        if fence:
            lines.append(line)
            if (
                marker
                and marker[1][0] == fence[0]
                and len(marker[1]) >= len(fence)
                and not line[marker.end() :].strip()
            ):
                fence = None
            continue
        if marker:
            lines.append(line)
            fence = marker[1]
            continue
        if not line.strip():
            flush()
            continue
        if _strip_list_marker(line) != line:
            flush()
        if re.match(r"^\s{0,3}#{1,6}\s", line):
            flush()
            units.append(line.strip())
        else:
            lines.append(line)
    flush()
    return units


def without_code(text: str) -> str:
    """Ignore legitimate XML examples, while rejecting stray output wrappers."""
    from siftark.summarize.evidence import iter_inline_code_spans

    lines: list[str] = []
    fence: str | None = None
    for line in text.splitlines():
        marker = re.match(r"^\s{0,3}(`{3,}|~{3,})", line)
        if fence:
            if (
                marker
                and marker[1][0] == fence[0]
                and len(marker[1]) >= len(fence)
                and not line[marker.end() :].strip()
            ):
                fence = None
            continue
        if marker:
            fence = marker[1]
        else:
            lines.append(line)
    joined = "\n".join(lines)
    spans = iter_inline_code_spans(joined)
    if not spans:
        return joined
    parts: list[str] = []
    cursor = 0
    for start, end in spans:
        if start > cursor:
            parts.append(joined[cursor:start])
        cursor = end
    if cursor < len(joined):
        parts.append(joined[cursor:])
    return "".join(parts)


def _citation_claims(text: str) -> list[str]:
    """Each trailing citation group supports only the text immediately before it."""
    claims: list[str] = []
    groups = re.compile(r"\[来源\d+\](?:[\s,，、]*\[来源\d+\])*")
    for unit in _citation_units(text):
        # A citation may sit inside **an emphasized item [来源N]**. Only the
        # complete unit can prove the emphasis is balanced; the trailing-cite
        # slice alone no longer has its closing delimiter. Strip the ordinal
        # once here, then preserve every factual figure in the resulting claim.
        unit = _evidence_body(unit)
        start = 0
        for group in groups.finditer(unit):
            claims.append(unit[start : group.end()].strip())
            start = group.end()
        tail = unit[start:].strip()
        # Punctuation and closing emphasis following a citation carry no fact.
        if tail and re.search(r"[^\W_]", tail):
            claims.append(tail)
    return claims


def _strip_list_marker(text: str) -> str:
    """Remove an item ordinal, including a balanced emphasized title/ordinal.

    A quantity such as **67 rules** or **99%** remains factual content. Keep
    title text and its emphasis so numbering cannot hide the item's claims.
    """
    plain = re.match(r"^[ \t]*(?:[-*+][ \t]+|\d+[.)、][ \t]+)", text)
    if plain:
        return text[plain.end() :]
    wrapped = re.match(r"^[ \t]*(?P<wrap>\*\*|__|\*|_)\d+[.)、](?P=wrap)[ \t]+", text)
    if wrapped:
        return text[wrapped.end() :]
    titled = re.match(r"^[ \t]*(?P<wrap>\*\*|__|\*|_)\d+[.)、][ \t]+(?=[^\n]*(?P=wrap))", text)
    if titled:
        return titled["wrap"] + text[titled.end() :]
    return text


def _evidence_body(text: str) -> str:
    heading = re.match(r"^\s{0,3}#{1,6}\s+", text)
    if heading:
        text = text[heading.end() :]
    text = _strip_list_marker(text)
    if heading and re.fullmatch(
        r"(?:以下|这|共)?\d+\s*(?:个|条|项)?\s*(?:主要|关键|重要)?"
        r"(?:要点|关键点|提醒|建议|步骤|观点|方法|问题|主题|方面)\s*[:：]?",
        text,
    ):
        return ""
    return text


_SIMPLE_REVIEW_MAX_CHARS = 600


def cited_refs(draft: DraftAnswer) -> set[str]:
    """Collect every [来源N] / source_refs cited anywhere in a DraftAnswer."""
    refs: set[str] = set()
    for text in (
        draft.answer_md,
        draft.overview,
        draft.takeaway,
        *draft.missing,
        *(point.text for point in draft.points),
    ):
        refs.update(INLINE_CITATIONS.findall(text))
    for point in draft.points:
        refs.update(point.source_refs)
    return refs


def is_simple_review_draft(draft: DraftAnswer, toolkit: AgentTools, *, mode: str) -> bool:
    """Return True for straightforward short single-source answers safe to fast-verify first."""
    if mode != "chat" or draft.points or draft.missing:
        return False
    refs = cited_refs(draft)
    if len(refs) != 1:
        return False
    if len(draft.answer_md) > _SIMPLE_REVIEW_MAX_CHARS:
        return False
    source_map = {source.ref: source for source in toolkit.sources}
    ref = next(iter(refs))
    source = source_map.get(ref)
    if source is None or source.transcription_unverified:
        return False
    if ref in _unverified_speaker_refs(toolkit):
        return False
    return not any(item["bound"] for item in _QUANTITY.finditer(without_code(draft.answer_md)))


def review_input(draft: DraftAnswer, toolkit: AgentTools, *, question: str, mode: str) -> str:
    unverified_speakers = _unverified_speaker_refs(toolkit)
    unverified_transcriptions = {
        source.ref for source in toolkit.sources if source.transcription_unverified
    }
    claims = [
        (f"{label}{index}", text, [])
        for label, body in (("概述", draft.overview), ("收藏收获", draft.takeaway))
        for index, text in enumerate(_citation_claims(body), 1)
    ]
    claims.extend(
        (f"主题{index}", point.text, list(point.source_refs))
        for index, point in enumerate(draft.points, 1)
    )
    claims.extend(
        (f"缺件{index}", text, [])
        for index, body in enumerate(draft.missing, 1)
        for text in _citation_claims(body)
    )
    if mode == "chat":
        claims.extend(
            (f"回答片段{index}", text, [])
            for index, text in enumerate(_citation_claims(draft.answer_md), 1)
        )
    refs_in_draft = cited_refs(draft)
    if refs_in_draft:
        selected_sources = [source for source in toolkit.sources if source.ref in refs_in_draft]
        if not selected_sources:
            selected_sources = list(toolkit.sources)
    else:
        selected_sources = list(toolkit.sources)
    saved_ends = {}
    for source in selected_sources:
        if source.ref in unverified_speakers and source.capture_id not in saved_ends:
            row = toolkit.conn.execute(
                "SELECT MAX(end_ms) FROM documents WHERE capture_id=?",
                (source.capture_id,),
            ).fetchone()
            saved_ends[source.capture_id] = row[0] if row else None
    payload = {
        "question": question,
        "mode": mode,
        "support_rule": "每片段各事实由该组任一来源支持即可；不要求每条来源支持整个片段",
        "draft": draft.model_dump(),
        "bound_claims": [
            {
                "label": label,
                "text": text,
                "source_refs": list(dict.fromkeys([*bound, *INLINE_CITATIONS.findall(text)])),
                "quantity_bounds": [
                    item[0].strip()
                    for item in _QUANTITY.finditer(without_code(text))
                    if item["bound"]
                ],
                "transcription_unverified": bool(
                    unverified_transcriptions.intersection(
                        [*bound, *INLINE_CITATIONS.findall(text)]
                    )
                ),
            }
            for label, text, bound in claims
            if text.strip()
        ],
        "coverage": toolkit.coverage(),
        "sources": [
            {
                "ref": source.ref,
                "origin": source.origin,
                "text": source.text,
                "transcription_unverified": source.transcription_unverified,
                "title": source.title,
                "url": source.url,
                "start_ms": source.start_ms,
                "end_ms": source.end_ms,
                "saved_coverage_end_ms": saved_ends.get(source.capture_id),
                "speaker_identity": (
                    "not_verified" if source.ref in unverified_speakers else "not_applicable"
                ),
            }
            for source in selected_sources
        ],
    }
    return json.dumps(sanitize_urls_in_object(payload, toolkit.library_root), ensure_ascii=False)
