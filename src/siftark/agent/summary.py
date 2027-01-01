"""Theme-based summaries with durable evidence, intent and immutable versions."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

from siftark.catalog.evidence import SOURCE_TITLE_SQL
from siftark.jobs import new_ulid
from siftark.objects.writer import (
    ArtifactExistsError,
    ArtifactRecord,
    CaptureWriter,
    atomic_write_bytes,
)
from siftark.search.scope import SearchScope

PROMPT_VERSION = 6


def _basis(conn: sqlite3.Connection, capture_id: str) -> dict[str, Any] | None:
    from siftark.service.indexing import summary_input_blocks

    capture = conn.execute(
        "SELECT c.resource_id,c.coverage_mode,c.coverage_complete,c.missing,"
        f"{SOURCE_TITLE_SQL} AS title,r.save_intent,"
        "r.content_type "
        "FROM captures c JOIN resources r ON r.resource_id=c.resource_id WHERE capture_id=?",
        (capture_id,),
    ).fetchone()
    if capture is None or capture["coverage_mode"] == "image_content":
        return None
    blocks = [dict(row) for row in summary_input_blocks(conn, capture_id)]
    if not blocks:
        return None
    notes = [
        dict(row)
        for row in conn.execute(
            "SELECT note_id,body,capture_id,doc_id FROM user_notes WHERE resource_id=? "
            "AND kind='note' AND author='user' "
            "AND status='active' AND (capture_id IS NULL OR capture_id=?) "
            "ORDER BY created_at DESC,note_id DESC LIMIT 50",
            (capture["resource_id"], capture_id),
        )
    ]
    return {
        "capture_id": capture_id,
        "capture": dict(capture),
        "blocks": blocks,
        "intentions": [note["body"] for note in notes[:3]],
        "notes": notes,
    }


def _key(basis: dict, provider, generation: str | None = None) -> str:
    material = {
        "basis": basis,
        "model": provider.caps().model_id,
        "prompt_version": PROMPT_VERSION,
        "generation": generation,
    }
    return hashlib.sha256(
        json.dumps(
            material,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()


def cache_key(conn: sqlite3.Connection, capture_id: str, provider) -> str | None:
    basis = _basis(conn, capture_id)
    return _key(basis, provider) if basis else None


def _result_from_payload(payload: dict):
    from siftark.agent.types import AgentPoint, AgentResult, AgentSource

    return AgentResult(
        answer_md=payload["answer_md"],
        sources=tuple(
            AgentSource(**(source | {"doc_ids": tuple(source.get("doc_ids", ()))}))
            for source in payload["sources"]
        ),
        overview=payload["overview"],
        points=tuple(
            AgentPoint(point["text"], tuple(point["source_refs"])) for point in payload["points"]
        ),
        takeaway=payload["takeaway"],
        missing=tuple(payload["missing"]),
        history_json=payload.get("history_json", "[]"),
        model_calls=0,
        tool_calls=0,
        coverage=payload["coverage"],
    )


def _usable(result, basis: dict) -> bool:
    current = {block["doc_id"] for block in basis["blocks"]}
    refs = {source.ref for source in result.sources}
    if not result.overview or not result.points or len(result.points) > 6:
        return False
    for point in result.points:
        if not point.text or not point.source_refs or not set(point.source_refs) <= refs:
            return False
    for source in result.sources:
        if source.doc_id and source.doc_id not in current:
            return False
        if source.doc_ids and not set(source.doc_ids) <= current:
            return False
    return all(
        source.origin in ("web", "calculation")
        or (
            source.origin == "user_note"
            and source.resource_id == basis["capture"]["resource_id"]
            and source.capture_id in (None, basis["capture_id"])
        )
        or (
            source.capture_id == basis["capture_id"]
            and source.doc_id in current
            and set(source.doc_ids or (source.doc_id,)) <= current
        )
        for source in result.sources
    )


def _render(result, basis: dict) -> str:
    sources = {source.ref: source for source in result.sources}

    def position(ref: str) -> str:
        source = sources[ref]
        if source.origin == "user_note":
            return "（个人笔记）"
        if source.origin == "web":
            return "（联网补充）"
        if source.origin == "calculation":
            return "（计算结果）"
        anchor = f"#rd-{source.doc_id}" if source.doc_id else None
        if source.start_ms is not None:
            seconds = source.start_ms // 1000
            label = f"{seconds // 60:02d}:{seconds % 60:02d} 附近"
            return f"[{label}]({anchor})" if anchor else f"[[{label}]]"
        if source.ord is not None:
            label = f"第 {source.ord + 1} 段"
            return f"[{label}]({anchor})" if anchor else label
        return "（收藏原文）"

    lines = ["## 内容概述", result.overview, "", "## 关键要点"]
    for point in result.points:
        locations = " ".join(dict.fromkeys(position(ref) for ref in point.source_refs))
        lines.append(f"- {point.text} {locations}")
    if result.takeaway:
        lines.extend(["", "## 值得收藏的结论", result.takeaway])
    lines.extend(["", "## 覆盖程度"])
    coverage = result.coverage
    used = coverage.get("blocks_used", coverage.get("read_blocks", 0))
    total = coverage.get("total_blocks", len(basis["blocks"]))
    lines.append(f"根据已保存正文整理，读取 {used}/{total} 个内容片段。")
    for missing in result.missing:
        lines.append("- " + missing)
    if not basis["capture"]["coverage_complete"]:
        lines.append("原收藏的获取范围不完整，此摘要仅概括实际读到的内容。")
    lines.extend(["", "## 引用资料"])
    for source in result.sources:
        if source.origin == "web":
            href = source.url or ""
            label = "联网补充"
        else:
            href = f"#rd-{source.doc_id}" if source.doc_id else ""
            label = {"user_note": "个人笔记", "calculation": "计算结果"}.get(
                source.origin, "收藏原文",
            )
        title = source.title.replace("[", "").replace("]", "")
        lines.append(f"- {source.ref} · {label}：[ {title} ]({href})")
    return "\n".join(lines) + "\n"


def _persist_evidence(
    conn, root: Path, resource_id: str, capture_id: str, name: str, payload: dict
):
    writer = CaptureWriter(root, resource_id, capture_id)
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    try:
        record = writer.write_artifact("note", name, text, mime="application/json")
    except ArtifactExistsError:
        data = (writer.capture_dir / name).read_bytes()
        if data != text.encode():
            raise ValueError("existing evidence differs") from None
        record = ArtifactRecord(
            "note",
            f"captures/{capture_id}/{name}",
            "application/json",
            len(data),
            hashlib.sha256(data).hexdigest(),
        )
    manifest = json.loads(writer.manifest_path.read_text())
    if manifest.get("capture_id") == capture_id:
        if record.path not in {artifact["path"] for artifact in manifest["artifacts"]}:
            manifest["artifacts"].append(asdict(record))
        writer.write_manifest(manifest)
    if conn.execute(
        "SELECT 1 FROM artifacts WHERE capture_id=? AND path=?", (capture_id, record.path)
    ).fetchone():
        return
    conn.execute(
        "INSERT INTO artifacts(artifact_id,capture_id,kind,path,mime,bytes,sha256,"
        "prompt_version) VALUES(?,?,?,?,?,?,?,?)",
        (
            new_ulid(),
            capture_id,
            record.kind,
            record.path,
            record.mime,
            record.bytes,
            record.sha256,
            str(PROMPT_VERSION),
        ),
    )
    conn.commit()


def summarize_with_agent(
    conn,
    *,
    library_root: Path,
    policy,
    provider,
    resource_id: str,
    capture_id: str | None = None,
    generation: str | None = None,
    cost_recorder=None,
    model=None,
):
    from siftark.agent.runtime import run_agent
    from siftark.service.capture_select import latest_capture_id
    from siftark.summarize.artifacts import failed_summary, persist_summary
    from siftark.summarize.citations import CitationCheck

    if capture_id is None:
        capture_id = latest_capture_id(conn, resource_id)
    basis = _basis(conn, capture_id) if capture_id else None
    if basis is not None and basis["capture"]["resource_id"] != resource_id:
        raise ValueError("所选版本不属于这份资料。")
    calls = 0

    def record(count: int) -> None:
        nonlocal calls
        if cost_recorder:
            cost_recorder(count)
        calls += count

    def fail(category: str):
        return failed_summary(
            category, model_revision=provider.caps().model_id,
            prompt_version=PROMPT_VERSION, cost_calls=calls,
        )

    if basis is None:
        return fail("no_transcript")
    key = _key(basis, provider, generation)
    path = library_root / "cache" / "summaries" / f"{key}.json"
    result = None
    try:
        cache = json.loads(path.read_text())
        if cache.get("key") == key and cache.get("prompt_version") == PROMPT_VERSION:
            candidate = _result_from_payload(cache["agent_result"])
            if _usable(candidate, basis):
                result = candidate
    except (OSError, ValueError, KeyError, TypeError):
        pass
    if result is None:
        intent = "；".join(basis["intentions"])[:2000] or "以后能快速理解并重用这份内容"
        question = (
            f"请完整阅读这份收藏，按主题而非逐句摘录整理出有用的总结。"
            f"收藏目的：{intent}。资料类型/保存意图：{basis['capture']['save_intent'] or 'page'}。"
            "给出清楚的概述、3–6 个有证据的主题要点，以及值得记住的结论。"
            "保留作者的主张与例子，区分原文观点和客观事实；缺内容时明确说明。"
            "已保存的正文完整时直接归纳，不为核实作者举例而额外搜索；"
            "只在原链接正文不足以理解收藏内容时用联网补充。"
        )
        try:
            result = run_agent(
                conn,
                library_root=library_root,
                policy=policy,
                provider=provider,
                question=question,
                scope=SearchScope(capture_id=capture_id),
                resource_id=resource_id,
                mode="summary",
                web_research=not (
                    basis["capture"]["content_type"] == "video"
                    and basis["capture"]["coverage_complete"] == 1
                    and sum(len(block["text"]) for block in basis["blocks"]) >= 1000
                ),
                cost_recorder=record,
                model=model,
            )
        except Exception as exc:
            category = getattr(exc, "category", "citation_failed")
            allowed = {
                "key_missing",
                "key_invalid",
                "cloud_not_allowed",
                "timeout",
                "upstream_error",
                "decode_error",
                "model_unavailable",
                "model_forbidden",
                "output_truncated",
                "context_limit",
                "input_limit",
                "input_budget",
                "budget_exceeded",
                "tool_budget",
                "evidence_unverified",
                "model_refused",
            }
            return fail(category if category in allowed else "citation_failed")
        if not _usable(result, basis):
            return fail("citation_failed")
        cached_result = asdict(result)
        cached_result.pop("history_json", None)
        cache = {
            "key": key,
            "prompt_version": PROMPT_VERSION,
            "agent_result": cached_result,
            "verification_failed": False,
            "auto_regenerates": 0,
            "basis_digest": key,
            "generation": generation,
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(path, (json.dumps(cache, ensure_ascii=False) + "\n").encode())
    text = _render(result, basis)
    filename = f"summary-agent-{PROMPT_VERSION}-{key[:16]}.md"
    try:
        _persist_evidence(
            conn,
            library_root,
            resource_id,
            capture_id,
            filename.removesuffix(".md") + ".sources.json",
            cache,
        )
        outcome = persist_summary(
            conn,
            library_root,
            resource_id=resource_id,
            capture_id=capture_id,
            summary_text=text,
            model_revision=provider.caps().model_id,
            check=CitationCheck(True, len(result.sources), len(result.sources), (), ()),
            dropped_points=(),
            number_warnings=(),
            prompt_version=PROMPT_VERSION,
            filename=filename,
        )
    except (OSError, ValueError, TypeError):
        return fail("internal_error")
    coverage = result.coverage
    used = coverage.get("blocks_used", coverage.get("read_blocks", 0))
    total = coverage.get("total_blocks", len(basis["blocks"]))
    chars = coverage.get("chars", sum(len(block["text"]) for block in basis["blocks"]))
    return replace(
        outcome,
        cost_calls=calls,
        semantic_review=coverage.get("semantic_review", "skipped"),
        input_coverage=(used, total, chars),
    )
