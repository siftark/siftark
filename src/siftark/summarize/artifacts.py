"""Checked summary output and append-only publication in the manifest and catalog."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from siftark.jobs.ulid import new_ulid
from siftark.objects.writer import ArtifactExistsError, ArtifactRecord, CaptureWriter
from siftark.summarize.citations import CitationCheck
from siftark.summarize.prompts import PROMPT_VERSION

KIND_SUMMARY = "summary"


@dataclass(frozen=True)
class SummarizeOutcome:
    """一次摘要编排的结果（全部如实，无字段虚构）。

    - ok=False + error_category：``no_transcript``（无输入块）/
      ``citation_failed``（证据绑定/解析/复核后零要点/旧标记校验未过，
      该版本作废，summary_path=None）/ ``empty_completion``（模型返回
      空文本）/ LlmError 的脱敏类别 / ``internal_error``（库资料包
      不一致）；
    - citation_failures：作废时的逐条失败明细（脱敏，给人读）；
    - dropped_points：要点级保守删除的明细（ok=True 时也可能非空——
      坏要点已删、好要点照常入库）；
    - evidence_bound：本次是否走了证据绑定管道（新管道失败也如实标
      True；no_transcript/LLM 错误等未到绑定环节的为 False）；
    - number_warnings：数字抽查警示（新管道下内容数字已全量强校验，
      仅剩剔除程序计数后的残留，通常为空）；
    - cost_calls（R03-T10/fix）：本次运行的 provider 计费调用数（提取批 +
      整合 + 语义复核；**含失败/作废/落库失败路径**——已发生的真实付费
      调用必落账；缓存命中 = 0；未授权复核的闸门前拦截不计——调用从未
      上线）——调用方据此写 ``jobs.cost_calls``；
    - semantic_review（R03-T10）：复核状态（``ok``/``skipped``/
      ``unparsed``）；None = 未启用（参数关闭）或未到复核环节。要点级
      判定明细在缓存条目的 ``semantic_review`` 字段（机器侧 sidecar）；
    - input_coverage（R03-T10）：``(blocks_used, total_blocks, chars)``
      ——摘要实际读取的输入块范围（契约 §5）。
    """

    ok: bool
    error_category: str | None
    summary_path: str | None
    citations_total: int
    citations_valid: int
    prompt_version: int
    model_revision: str | None
    citation_failures: tuple[str, ...] = ()
    number_warnings: tuple[str, ...] = ()
    dropped_points: tuple[str, ...] = ()
    skipped_low_value_segments: int = 0
    evidence_bound: bool = False
    cost_calls: int = 0
    semantic_review: str | None = None
    input_coverage: tuple[int, int, int] | None = None


def failed_summary(
    category: str, *, model_revision: str | None = None, prompt_version: int = PROMPT_VERSION,
    cost_calls: int = 0,
) -> SummarizeOutcome:
    """构造未能生成摘要的结果，保留本次实际发生的模型用量。"""
    return SummarizeOutcome(
        ok=False,
        error_category=category,
        summary_path=None,
        citations_total=0,
        citations_valid=0,
        prompt_version=prompt_version,
        model_revision=model_revision,
        cost_calls=cost_calls,
    )


def _model_hash8(model_revision: str | None) -> str:
    """模型标识的 8 位哈希（版本化摘要文件名成分；None → "default"）。"""
    return hashlib.sha256((model_revision or "default").encode("utf-8")).hexdigest()[:8]


def persist_summary(
    conn: sqlite3.Connection,
    library_root: Path,
    *,
    resource_id: str,
    capture_id: str,
    summary_text: str,
    model_revision: str | None,
    check: CitationCheck,
    dropped_points: tuple[str, ...],
    number_warnings: tuple[str, ...],
    extraction_rev: int | None = None,
    prompt_version: int = PROMPT_VERSION,
    filename: str | None = None,
    generation: str | None = None,
) -> SummarizeOutcome:
    """校验通过后的落库：文件（不覆盖）→ manifest 增补（带证据绑定注记）
    → catalog 登记。

    版本化文件名（R03-T10）：同 prompt 版本+模型的重跑/换 extraction
    revision 不覆盖既有文件——``summary-<v>-<model_hash8>[-x<rev>].md``；
    revision 成分仅在当前集合有派生 revision 时附加（legacy 无成分，
    文件名与旧实现一致）。``fresh=True`` 代际重生成（``generation`` 非
    None）使用 ``-g<gen_hash12>`` 唯一文件名，若内容冲突再附加内容哈希，
    绝不静默复用旧摘要。同参数幂等重跑按盘上文件重建登记（字节不动）。
    """
    writer = CaptureWriter(library_root, resource_id, capture_id)

    payload_bytes = summary_text.encode("utf-8")
    chosen_filename = filename or "summary.md"
    if filename is None:
        rev_part = f"-x{extraction_rev}" if extraction_rev is not None else ""
        if generation is not None:
            gen_hash = hashlib.sha256(generation.encode("utf-8")).hexdigest()[:12]
            chosen_filename = (
                f"summary-{prompt_version}-{_model_hash8(model_revision)}{rev_part}-g{gen_hash}.md"
            )
        elif (writer.capture_dir / chosen_filename).exists():
            # 铁律 4：已有 summary.md（重跑/换模型/换 revision）不覆盖 → 版本化文件名
            chosen_filename = (
                f"summary-{prompt_version}-{_model_hash8(model_revision)}{rev_part}.md"
            )
    try:
        record = writer.write_artifact(
            KIND_SUMMARY, chosen_filename, summary_text, mime="text/markdown"
        )
    except ArtifactExistsError:
        target = writer.capture_dir / chosen_filename
        try:
            payload = target.read_bytes()
        except OSError:
            return failed_summary("internal_error", model_revision=model_revision)
        if filename is None and generation is not None and payload != payload_bytes:
            content_hash = hashlib.sha256(payload_bytes).hexdigest()[:8]
            chosen_filename = chosen_filename.removesuffix(".md") + f"-{content_hash}.md"
            try:
                record = writer.write_artifact(
                    KIND_SUMMARY, chosen_filename, summary_text, mime="text/markdown"
                )
            except ArtifactExistsError:
                try:
                    payload = (writer.capture_dir / chosen_filename).read_bytes()
                except OSError:
                    return failed_summary("internal_error", model_revision=model_revision)
                if payload != payload_bytes:
                    return failed_summary("internal_error", model_revision=model_revision)
                record = ArtifactRecord(
                    kind=KIND_SUMMARY,
                    path=f"captures/{capture_id}/{chosen_filename}",
                    mime="text/markdown",
                    bytes=len(payload),
                    sha256=hashlib.sha256(payload).hexdigest(),
                )
        else:
            if filename is not None and payload != payload_bytes:
                # R05 content-addressed versions must not silently reuse different bytes.
                return failed_summary("internal_error", model_revision=model_revision)
            record = ArtifactRecord(
                kind=KIND_SUMMARY,
                path=f"captures/{capture_id}/{chosen_filename}",
                mime="text/markdown",
                bytes=len(payload),
                sha256=hashlib.sha256(payload).hexdigest(),
            )
    record = replace(record, model_revision=model_revision, prompt_version=str(prompt_version))

    # manifest 增补（snapshot/deep_read 接线模式：读回现有，追加不覆盖）。
    # 证据绑定的机器判别 = artifacts.prompt_version ≥ 5（evidence.
    # is_evidence_bound；manifest 的 artifacts 元素 schema 冻结
    # additionalProperties=False，不加字段）；展示口径的区分由摘要文件
    # 尾部的校验脚注（render_summary）自带。
    try:
        manifest_path = writer.manifest_path
        if not manifest_path.is_file():
            return failed_summary("internal_error", model_revision=model_revision)
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if manifest.get("capture_id") != capture_id:
            # R02-T08：resource 级 manifest 只描述**最新** capture（writer
            # 布局规则：旧 capture 目录内文件不受 manifest 约束）。对历史
            # capture 重生成摘要时不能把它的 artifact 塞进新 capture 的
            # manifest——跳过 manifest 增补，catalog 登记照常（读取端以
            # catalog 为准）。
            pass
        else:
            existing_paths = {item["path"] for item in manifest["artifacts"]}
            if record.path not in existing_paths:
                manifest["artifacts"].append(asdict(record))
            writer.write_manifest(manifest)
    except (OSError, ValueError, KeyError, TypeError):
        # OSError=读失败 / ValueError=JSON 或 schema 校验失败 / KeyError=结构缺失
        return failed_summary("internal_error", model_revision=model_revision)

    # catalog 登记（幂等：同 capture 同 path 不重复插行）
    try:
        conn.execute("BEGIN")
        dup = conn.execute(
            "SELECT 1 FROM artifacts WHERE capture_id = ? AND path = ?",
            (capture_id, record.path),
        ).fetchone()
        if dup is None:
            conn.execute(
                "INSERT INTO artifacts (artifact_id, capture_id, kind, path, mime, "
                "bytes, sha256, model_revision, prompt_version) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    new_ulid(),
                    capture_id,
                    record.kind,
                    record.path,
                    record.mime,
                    record.bytes,
                    record.sha256,
                    record.model_revision,
                    record.prompt_version,
                ),
            )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise

    return SummarizeOutcome(
        ok=True,
        error_category=None,
        summary_path=record.path,
        citations_total=check.citations_total,
        citations_valid=check.citations_valid,
        prompt_version=prompt_version,
        model_revision=model_revision,
        citation_failures=(),
        number_warnings=number_warnings,
        dropped_points=dropped_points,
        evidence_bound=True,
    )
