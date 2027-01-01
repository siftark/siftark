"""Shared source ordering and document anchors for local reading surfaces."""

from __future__ import annotations

import re
import sqlite3
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path

from siftark.application.markdown import (
    _CODESPAN_RE,
    _LINK_RE,
    _unescaped_codespans,
    render_markdown_safe,
)
from siftark.objects.reader import read_limited
from siftark.service.capture_select import resolve_artifact_path


def source_markdown(
    conn: sqlite3.Connection, root: Path, resource_id: str, capture_id: str
) -> str | None:
    """Read only the selected capture's registered source; never fetch a URL."""
    row = conn.execute(
        "SELECT a.path FROM artifacts a JOIN captures c USING(capture_id) "
        "WHERE a.capture_id=? AND c.resource_id=? AND a.kind='source_text' "
        "ORDER BY a.created_at DESC,a.artifact_id DESC LIMIT 1",
        (capture_id, resource_id),
    ).fetchone()
    if row is None:
        return None
    try:
        path = resolve_artifact_path(root, resource_id, row[0])
        raw = read_limited(path, 2_000_000)
        if len(raw) > 2_000_000:
            return None
        return raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    except (OSError, ValueError):
        return None


@dataclass(slots=True)
class SourceLayout:
    blocks: list[dict]
    before: dict[str, list[tuple[int, str]]] = field(default_factory=dict)
    after: dict[str, list[tuple[int, str]]] = field(default_factory=dict)
    leading: list[str] = field(default_factory=list)
    unlocated: list[tuple[int, str]] = field(default_factory=list)

    def remaining(self, emitted: set[str]) -> list[str]:
        """Return unmatched and unrendered occurrences in original order, including repeats."""
        tail = self.unlocated.copy()
        for side in (self.before, self.after):
            for doc, images in side.items():
                if doc not in emitted:
                    tail.extend(images)
        return [md for _, md in sorted(tail)]


#: 源 md 图片 token（含可选 ``"title"``；与 reader._LINK_RE 的 bang+url+title 同构）
_SRC_IMAGE_RE = re.compile(
    r"!\[[^\]]*\]\(\s*(?:[^\s()]|\([^()\s]*\))+\s*(?:\"(?:[^\"\\]|\\.)*\")?\s*\)"
)

#: 围栏代码块整段（与既有剔除同款形态；T03r1 起不再整体删除，改为保留在
#: chunk 序列里作**源序/邻接屏障**——围栏内的图片语法不参与恢复、围栏
#: chunk 不作锚点，图片不得越过围栏制造假邻接）
_FENCE_SPAN_RE = re.compile(r"(?ms)^ {0,3}(`{3,}|~{3,})[^\n]*\n.*?^ {0,3}\1[^\n]*$")


def source_layout(copy, blocks) -> SourceLayout:
    """源序恢复丢失图片 + 逐块链接/代码字面恢复（R14-T03 重写）。

    位置契约（可证明锚点，REV03；不猜）：

    - 先沿用 chunk↔原文块 plain-text 精确匹配建立 doc_id 对应；重复正文
      按 1:1 顺序消费，**任一侧有剩余 → 该文本全部判歧义**，不作锚点；
    - 图片 token 在**行内代码片段**内的一律不参与恢复；围栏代码块保留
      在 chunk 序列里作源序/邻接屏障（围栏内图片语法不参与、不作锚点，
      图片不越过围栏制造假邻接；围栏也**计为文本 chunk**——只有代码与
      图片的源不是纯图，不套整篇图前置，T03r2/R1-02）；已存在于原文块
      文本里的图片只在**可证明源区间**（该图片块两侧最近已锚定块的源
      chunk 区间）且**目标视图确已渲染**该块时核销对应源出现——同 token
      的其余出现照常恢复，无位置证据或译文缺映射时不核销（出现保持丢失
      进可靠位置或未定位区，不丢不重复，T03r2/R1-01）；**纯图源**没有散
      文锚点可给区间，改按目标视图块序实际渲染的图片 token 与源出现序
      作全局保序对应核销——每个保留 token 对应首个未核销的同 token 源出
      现，杜绝同一出现恢复一份 + 原块再渲染一份（T03r3/R2-01）；纯图
      **部分保留**时待恢复出现按同一源序插到最近保留块前/后（A→B 仅 A
      块保留输出 A→B，不整体前置成 B→A，T03r4/R3-01）；代码块/行内代
      码里的字面量不核销真实图片；
    - 图片与可证锚点的相对位置遵循**源序**：图片在锚点 chunk 之前 → 放
      锚点块前；在其后 → 放锚点块后。连续纯图 chunk 视作一个图组，锚定
      于组前/组后**相邻**（源 md 连续 chunk 序）的可证 chunk——双侧都在
      时优先后侧锚点（图随其后内容，不把后章图接到前章）；只有前侧时放
      前侧锚点块后；
    - 无相邻可证锚点（章节断档、正文全未匹配、混排在未匹配文本里）→
      不猜位置，进文末明确标注的「未定位图片」折叠区（附原图入口）；
      直接未定位与锚点未渲染而回收的图片**统一按源序 ordinal 输出**
      （T03r1/T03-03），重复 URL 仍各自保留；
    - 纯图原文（源 md 除图片语法外无任何文本 chunk）按图片源序整篇作
      正文；普通文章不套用该分支；
    - 译文视图：锚点先在原文块上计算，再按原 doc_id ↔ 译文块对应映射
      （translation.py 由原块派生、保序同 doc_id）；映射缺失的图不入译文
      正文，同样进未定位区。摘要视图不经本函数，结构上零附图。
    """
    markdown = (copy or {}).get("source_markdown") or ""
    if not markdown:
        return SourceLayout(blocks)

    class Text(HTMLParser):
        def __init__(self):
            super().__init__()
            self.parts = []

        def handle_data(self, data):
            self.parts.append(data)

    def plain(value):
        parser = Text()
        parser.feed(render_markdown_safe(value))
        return " ".join("".join(parser.parts).split())

    def _chunk_is_image_only(chunk: str) -> bool:
        """chunk 剥离图片 token 与行内代码 span 后无任何文本 → 纯图 chunk。

        代码 span 先以占位符整体遮蔽（`` `![](x)` `` 是代码不是图）；
        图片 token（含可选 title）剥除后仍有正文的 chunk 属混排，不进图组。
        """
        text = _CODESPAN_RE.sub("\x00code", chunk)
        text = _SRC_IMAGE_RE.sub("", text)
        return not text.strip()

    originals = (copy or {}).get("original_blocks", blocks)
    ids = defaultdict(deque)
    for b in originals:
        if b["kind"] not in ("code", "code_block", "image"):
            ids[" ".join(b["text"].split())].append(b["doc_id"])
    links = {}
    code_spans = {}
    # 围栏保留在 chunk 序列里（屏障不删除）；先剥 front-matter 再分段
    markdown = re.sub(r"\A---\n.*?\n---\n", "", markdown, flags=re.S)
    chunks: list[tuple[str, bool]] = []  # (chunk 原文, 是否围栏代码块)
    pos = 0
    for fence in _FENCE_SPAN_RE.finditer(markdown):
        pre = markdown[pos : fence.start()]
        chunks.extend((c, False) for c in re.split(r"\n\s*\n", pre) if c.strip())
        chunks.append((fence.group(), True))
        pos = fence.end()
    chunks.extend((c, False) for c in re.split(r"\n\s*\n", markdown[pos:]) if c.strip())

    # ---- Pass A：按 chunk 收集片段 plain 与全部源图片出现（保持源序） ----
    chunk_raw: list[str] = []  # 非空 chunk 原文（判定纯图用）
    chunk_is_fence: list[bool] = []  # 围栏代码块：屏障，无片段/锚点/图片
    chunk_frags: list[list[tuple[int, str, str]]] = []  # (首行号, plain, 原文)
    chunk_anchorable: list[list[tuple[int, str]]] = []  # (首行号, doc_id)
    source_occurrences: list[tuple[int, int, str]] = []  # (chunk 序号, 行号, token)
    chunk_occurrences: list[list[int]] = []  # 每 chunk 的出现索引（进 source_occurrences）
    for chunk_index, (chunk, is_fence) in enumerate(chunks):
        chunk_raw.append(chunk)
        chunk_is_fence.append(is_fence)
        occs: list[int] = []
        if not is_fence:
            for li, line in enumerate(chunk.splitlines()):
                code_ranges = [(m.start(), m.end()) for m in _unescaped_codespans(line)]
                for m in _SRC_IMAGE_RE.finditer(line):
                    if any(m.start() < e and s < m.end() for s, e in code_ranges):
                        continue  # 行内代码片段里的图片语法不参与恢复
                    occs.append(len(source_occurrences))
                    source_occurrences.append((chunk_index, li, m.group()))
        chunk_occurrences.append(occs)
        if is_fence:
            chunk_frags.append([])  # 围栏不建片段/锚点（屏障，不是正文）
        else:
            fragments = chunk.splitlines() if re.match(r"\s*(?:[-*+] |\d+\. )", chunk) else [chunk]
            frags = [
                (fi, plain(re.sub(r"^\s*(?:[-*+] |\d+\. )", "", fragment)), fragment)
                for fi, fragment in enumerate(fragments)
            ]
            chunk_frags.append(frags)
        chunk_anchorable.append([])

    # ---- 歧义判定：同一 plain 的片段数 ≠ 原文块数 → 全部不作锚点 ----
    frag_counts = Counter(p for frags in chunk_frags for _, p, _ in frags)
    block_counts = {p: len(q) for p, q in ids.items()}
    ambiguous = {p for p, n in frag_counts.items() if p in block_counts and n != block_counts[p]}

    # ---- Pass B：1:1 顺序消费建链接/代码装饰（既有语义不变）+ 锚点登记 ----
    matched_chunk: dict[str, int] = {}  # 已锚定 doc_id → 源 chunk 序号（区间证据）
    for chunk_index, (frags, anchors) in enumerate(zip(chunk_frags, chunk_anchorable, strict=True)):
        for first_line, p, fragment in frags:
            urls = list(
                dict.fromkeys(
                    m.group("url") for m in _LINK_RE.finditer(fragment) if not m.group("bang")
                )
            )
            matching = ids.get(p)
            if not matching:
                continue
            doc_id = matching.popleft()
            if p not in ambiguous:
                anchors.append((first_line, doc_id))
                matched_chunk[doc_id] = chunk_index
            code_spans[doc_id] = {m.group(2): m.group() for m in _unescaped_codespans(fragment)}
            if urls:
                links[doc_id] = " · ".join(
                    f"[原文链接{n if len(urls) > 1 else ''}]({url})"
                    for n, url in enumerate(urls, 1)
                )

    # ---- 核销绑定（T03r2/R1-01 + T03r3/R2-01）：块内保留图只在可证明
    # 对应时核销对应的源出现，不再按全局 token 数量从首个源出现消费。----
    redeemed = [False] * len(source_occurrences)
    # 纯图源部分保留时：视图块索引 → 该块承载（核销）的源出现索引，
    # 供输出阶段按同一源序合并保留块与恢复图（T03r4/R3-01）
    redeemed_in_block: dict[int, list[int]] = {}
    # 源是否有任何文本性 chunk（围栏或含正文）；纯图源没有散文锚点链
    has_text_chunk = any(
        fence or not _chunk_is_image_only(raw)
        for raw, fence in zip(chunk_raw, chunk_is_fence, strict=True)
    )
    if has_text_chunk:
        # 文本性源：块内保留图只在「可证明源区间 + 目标视图确已渲染」时
        # 核销。区间 = 该图片块两侧最近**已锚定**块的源 chunk 序号（开
        # 区间）；无任何锚定邻居（位置不可证明）或目标视图未渲染该块
        # （如译文缺映射）时不核销——出现保持丢失并进可靠位置恢复或
        # 未定位区，不丢、不重复。
        view_doc_ids = {b["doc_id"] for b in blocks}
        original_index = {b["doc_id"]: i for i, b in enumerate(originals)}
        rendered_image_blocks: list[tuple[str, list[str]]] = []
        for b in originals:
            if b["kind"] in ("code", "code_block"):
                continue  # 代码字面量不是已渲染图片
            if b["doc_id"] not in view_doc_ids:
                continue  # 目标视图（译文等）未渲染该块 → 不能据其核销源出现
            masked_block = _CODESPAN_RE.sub("\x00code", b["text"])
            block_tokens = [m.group() for m in _SRC_IMAGE_RE.finditer(masked_block)]
            if block_tokens:
                rendered_image_blocks.append((b["doc_id"], block_tokens))
        for doc_id, block_tokens in rendered_image_blocks:
            i = original_index.get(doc_id)
            if i is None:
                continue
            lo = -1
            for j in range(i - 1, -1, -1):
                bound = matched_chunk.get(originals[j]["doc_id"])
                if bound is not None:
                    lo = bound
                    break
            hi = None
            for j in range(i + 1, len(originals)):
                bound = matched_chunk.get(originals[j]["doc_id"])
                if bound is not None:
                    hi = bound
                    break
            if lo == -1 and hi is None:
                continue  # 无任何位置证据：保留出现（宁可恢复也不误核销）
            for token in block_tokens:
                for k, (occ_chunk, _li, occ_token) in enumerate(source_occurrences):
                    if redeemed[k] or occ_token != token:
                        continue
                    if not (lo < occ_chunk < (hi if hi is not None else len(chunks))):
                        continue
                    redeemed[k] = True
                    break
    else:
        # 纯图源（T03r3/R2-01）：没有任何散文锚点，区间核销给不出位置
        # 证据；单靠「块已渲染」跳过会让同一源出现恢复一份 + 原块再渲染
        # 一份（一源两图）。改作全局保序对应：目标视图按块序实际渲染的
        # 图片 token（视图块文本内、非代码）逐个对应**首个未核销**的同
        # token 源出现；对不上的保留 token 不消费任何出现（它是块自身
        # 内容，不是源出现的重复副本），剩余源出现照常按丢失恢复——
        # 不丢、不重复、不按 URL 全局去重。
        for vi, vb in enumerate(blocks):
            if vb["kind"] in ("code", "code_block"):
                continue  # 视图代码块里的图片语法是字面量，不是已渲染图
            masked_view = _CODESPAN_RE.sub("\x00code", vb["text"])
            for token_match in _SRC_IMAGE_RE.finditer(masked_view):
                token = token_match.group()
                for k, (_occ_chunk, _li, occ_token) in enumerate(source_occurrences):
                    if redeemed[k] or occ_token != token:
                        continue
                    redeemed[k] = True
                    redeemed_in_block.setdefault(vi, []).append(k)
                    break

    # 每 chunk 的丢失图（核销后剩余；序号=源出现全局序，天然源序）
    chunk_images: list[list[tuple[int, int, str]]] = [
        [(source_occurrences[k][1], k, source_occurrences[k][2]) for k in occs if not redeemed[k]]
        for occs in chunk_occurrences
    ]

    def restore_code(block):
        text = block["text"]
        spans = code_spans.get(block["doc_id"], {})
        if not spans or block["kind"] in ("code", "code_block", "image"):
            return text

        def literal_pattern(value):
            left = r"(?<![A-Za-z0-9_])" if re.match(r"[A-Za-z0-9_]", value) else ""
            right = r"(?![A-Za-z0-9_])" if re.search(r"[A-Za-z0-9_]$", value) else ""
            return left + re.escape(value) + right

        pattern = re.compile(
            "|".join(literal_pattern(s) for s in sorted(spans, key=len, reverse=True))
        )
        # Restore only exact source literals outside already formatted code spans.
        parts, pos = [], 0
        for match in _unescaped_codespans(text):
            parts.extend(
                (pattern.sub(lambda m: spans[m.group()], text[pos : match.start()]), match.group())
            )
            pos = match.end()
        parts.append(pattern.sub(lambda m: spans[m.group()], text[pos:]))
        return "".join(parts)

    decorated = [
        {
            **b,
            "text": restore_code(b) + ("\n\n" + links[b["doc_id"]] if b["doc_id"] in links else ""),
        }
        for b in blocks
    ]

    before_map: dict[str, list[tuple[int, str]]] = defaultdict(list)
    after_map: dict[str, list[tuple[int, str]]] = defaultdict(list)
    unlocated: list[tuple[int, str]] = []

    all_lost = [md for images in chunk_images for _, _, md in images]

    if not has_text_chunk and all_lost:
        # 纯图原文：按源序整篇作为正文（普通文章不套用本分支）。
        if redeemed_in_block:
            # 部分保留（T03r4/R3-01）：已保留出现与待恢复出现按同一源序
            # 合并——每个待恢复出现放到其源序最近**前驱**保留块之后（无
            # 前驱则最近后继保留块之前），原块/doc_id/内容/引用原位不变，
            # 不再把 all_lost 整体前置（A→B 仅 A 块保留时输出 A→B，而非
            # B(restored)→A）。
            owner_of: dict[int, str] = {}
            for vi, occs in redeemed_in_block.items():
                doc = blocks[vi]["doc_id"]
                for k in occs:
                    owner_of[k] = doc
            owner_keys = sorted(owner_of)
            for images in chunk_images:  # chunk 序+行序 = 源出现升序
                for _line, k, md in images:
                    prev_doc = None
                    for ok in owner_keys:
                        if ok < k:
                            prev_doc = owner_of[ok]
                        else:
                            break
                    if prev_doc is not None:
                        after_map[prev_doc].append((k, md))
                        continue
                    nxt = next((owner_of[ok] for ok in owner_keys if ok > k), None)
                    if nxt is not None:
                        before_map[nxt].append((k, md))
            return SourceLayout(decorated, before_map, after_map)
        return SourceLayout(decorated, leading=all_lost)

    n = len(chunk_frags)
    i = 0
    while i < n:
        images = chunk_images[i]
        if images and not chunk_is_fence[i] and _chunk_is_image_only(chunk_raw[i]):
            j = i
            while (
                j < n
                and chunk_images[j]
                and not chunk_is_fence[j]
                and _chunk_is_image_only(chunk_raw[j])
            ):
                j += 1
            run = [(occ, md) for k in range(i, j) for _, occ, md in chunk_images[k]]
            next_docs = chunk_anchorable[j] if j < n else []
            prev_docs = chunk_anchorable[i - 1] if i > 0 else []
            if next_docs:
                before_map[next_docs[0][1]].extend(run)
            elif prev_docs:
                after_map[prev_docs[-1][1]].extend(run)
            else:
                unlocated.extend(run)
            i = j
            continue
        if images:
            # 混排 chunk：就近可证锚点（图行 ≤ 首锚点行 → 其前；否则最后一个
            # 首行 ≤ 图行的锚点之后）
            anchors = chunk_anchorable[i]
            for line_no, occ, md in images:
                if not anchors:
                    unlocated.append((occ, md))
                elif line_no <= anchors[0][0]:
                    before_map[anchors[0][1]].append((occ, md))
                else:
                    doc = anchors[0][1]
                    for first_line, anchor_doc in anchors:
                        if first_line <= line_no:
                            doc = anchor_doc
                    after_map[doc].append((occ, md))
        i += 1

    return SourceLayout(decorated, before_map, after_map, unlocated=unlocated)
