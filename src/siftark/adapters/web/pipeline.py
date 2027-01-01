"""端到端 capture 编排器（任务卡 P1-T7；R02-T02 文件直链仅登记）：URL → 资料包 → catalog 登记。

把前六张卡的模块串成第一条完整管道::

    queued → probing → (fetch → 文件闸门分流 → [文件：仅登记 |
    文章：200≠正文校验 → 提取 → 图片本地化 → 资料包落盘 → catalog 登记])
    → metadata_saved → content_saved → completed

R02-T02 文件直链（契约 §2.1）：``fetch_document`` 按后缀 ∪ MIME 联合分类
（identity.files）。识别为文件 → **只登记元数据**（content_type=file、
coverage_mode=metadata_only，零 artifact、零 body 迭代、零文件落盘——
铁律 2）；HEAD 不可用（405/501）时由 fetch 层回退流式 GET 取头即关。
文章正文超 ``MAX_ARTICLE_BYTES``（8 MiB）→ 截断 + missing 记
``body_truncated:<bytes>``（complete=0）。已识别文件不进文章提取/
浏览器快照兜底（闸门在分类层，早于正文读取）。

失败映射（§3.5 旁路态；任何失败分类都**不落盘假资料包**）：

===================  ===========================  ====================
识别结果              落点                          error_category
===================  ===========================  ====================
验证码页              retryable_failure             captcha_detected
登录墙                needs_login                   needs_login
预览/试读页           retryable_failure             template_changed
JS 渲染空壳           needs_client                  needs_client
正文过短              partial（经 metadata_saved）  decode_error
DNS/网络/超时/5xx     retryable_failure             network_error
429                   retryable_failure             rate_limited
其他 4xx              unavailable                   upstream_gone
网络闸门拒绝          unavailable                   policy_refused
短链无法展开          retryable_failure             network_error
URL 无法解析身份      retryable_failure             decode_error
manifest 校验失败     unavailable                   schema_mismatch
其余未预期异常        retryable_failure             internal_error
===================  ===========================  ====================

文件仅登记**不是失败**（契约 §1.2）：不落旁路态、无 error_category；
「仅登记」语义由 ``captures.coverage_mode='metadata_only'`` 表达（P1 期
§3.5 曾注记元数据收藏以 partial 收尾，但 partial 属 FAILURE_STATES、
强制携带错误类别，与「不是失败」矛盾——以 R02 冻结契约为准，走
completed 主线）。

coverage 决策：文章完整抓取 = ``coverage.mode="full_text"``（P1-T7 为
§3.2 枚举新增的向后兼容值，决策记录见任务报告）。图片有失败 → complete=0
+ missing 逐条记录（序号 + 脱敏原因，不含图片 URL——URL 可能携带签名
参数，禁式扫描会拒绝）；正文截断 → complete=0 + missing 记
``body_truncated:<bytes>``；正文抓不到 → 不落盘，走失败态。

半成品纪律：capture 目录写了部分文件时保留（不删除）但**不登记
captures 行**——半成品不进目录库；下次重试是新 capture_id 新目录。
幂等重入（G1-1）：job 已 completed → 直接返回现有结果，不重抓。

本模块对 web 平台资源生效（resources.native_id 即规范化 URL）；
其他平台（bilibili/douyin/…）由 P2 适配器处理，误路由到本编排器时
在**任何状态变更之前** raise（编程错误，不落假状态）。
"""

from __future__ import annotations

import dataclasses
import json
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import httpx
import lxml.etree
import lxml.html

from siftark import __version__
from siftark.adapters.capture import (
    CaptureOutcome,
    capture_timestamp,
    completed_capture,
    record_capture_failure,
)
from siftark.adapters.web.article import (
    COVERAGE_FULL_TEXT,
    article_source_text,
    manifest_published_at,
    missing_images,
    register_article_capture,
)
from siftark.adapters.web.extract import (
    _extract_article_with_roots,
    extract_article,
)
from siftark.adapters.web.fetch import (
    FetchedPage,
    FetchError,
    FileHeaders,
    fetch_document,
    record_fetch_error,
)
from siftark.adapters.web.github import capture_github_repo
from siftark.adapters.web.images import images_manifest_entries, localize_images
from siftark.adapters.web.validate import classify_page
from siftark.adapters.web.x_post import PublicPost, fetch_public_post
from siftark.contracts.records import X_TEXT_ONLY, ContentBlock
from siftark.extract import extract_document
from siftark.extract.result import ExtractResult
from siftark.identity import IdentityError, ShortLinkUnresolved
from siftark.identity.parsers import parse as parse_identity
from siftark.identity.parsers import x_status_url
from siftark.jobs import IllegalTransition, JobNotFound, JobQueue, JobState
from siftark.jobs.ulid import new_ulid
from siftark.objects.manifest import ManifestInvalid, manifest_permissions
from siftark.objects.writer import CaptureIntegrityError, CaptureWriter
from siftark.policy.engine import Policy
from siftark.policy.network import NetworkForbidden, NetworkGuard

__all__ = ["ADAPTER_NAME", "CaptureOutcome", "capture_web_page"]

#: provenance.adapter / captures.adapter 取值
ADAPTER_NAME = "web"

_DEFAULT_EXTRACT_ARTICLE = extract_article

#: coverage.mode：文件直链仅登记（R02-T02，契约 §1.2/§2.1）
COVERAGE_METADATA_ONLY = "metadata_only"

#: 200≠正文校验失败 → (状态, 脱敏类别, 是否需先经 metadata_saved)
_VERDICT_LANDING: dict[str, tuple[JobState, str, bool]] = {
    "captcha_page": (JobState.RETRYABLE_FAILURE, "captcha_detected", False),
    "login_wall": (JobState.NEEDS_LOGIN, "needs_login", False),
    "preview_page": (JobState.RETRYABLE_FAILURE, "template_changed", False),
    "empty_shell": (JobState.NEEDS_CLIENT, "needs_client", False),
    # partial 只能从 metadata_saved 进入（§3.5 白名单）：页面元数据已到手
    "too_short": (JobState.PARTIAL, "decode_error", True),
}


# ---------------------------------------------------------------------------
# 文件直链：仅登记元数据（R02-T02）——零 artifact、零 body、零文件落盘
# ---------------------------------------------------------------------------


def _file_title(final_url: str) -> str | None:
    """文件直链的兜底标题：最终 URL 路径末段（百分号解码）；目录形态 None。"""
    last = urlsplit(final_url).path.rsplit("/", 1)[-1]
    decoded = unquote(last)
    return decoded or None


def _snapshot_manifest_journal(
    lib_root: Path, writer: CaptureWriter, resource_id: str, capture_id: str
):
    from contextlib import suppress

    from siftark.objects.layout import reject_symlinked_ancestors
    from siftark.service.capture_journal import (
        ARTICLE_PUBLISH_PENDING_DIR,
        write_pending_journal,
    )

    reject_symlinked_ancestors(lib_root, writer.manifest_path)
    old_manifest_bytes = (
        writer.manifest_path.read_bytes() if writer.manifest_path.exists() else None
    )
    prev_cid: str | None = None
    if old_manifest_bytes:
        with suppress(ValueError, json.JSONDecodeError):
            loaded = json.loads(old_manifest_bytes)
            if isinstance(loaded, dict) and isinstance(loaded.get("capture_id"), str):
                prev_cid = loaded["capture_id"]
    pending_file = write_pending_journal(
        lib_root,
        ARTICLE_PUBLISH_PENDING_DIR,
        resource_id=resource_id,
        capture_id=capture_id,
        previous_capture_id=prev_cid,
        created_resource=False,
        old_manifest_bytes=old_manifest_bytes,
    )
    return old_manifest_bytes, pending_file


def _unlink_journal_quietly(pending_file: Path, capture_id: str) -> None:
    import logging

    try:
        pending_file.unlink(missing_ok=True)
    except OSError as exc:
        logging.getLogger(__name__).warning(
            "failed to remove pending journal for %s after completion (%s)",
            capture_id,
            type(exc).__name__,
        )


def _restore_manifest_if_uncommitted(
    conn: sqlite3.Connection,
    writer: CaptureWriter,
    capture_id: str,
    old_manifest_bytes: bytes | None,
    pending_file: Path,
) -> None:
    import logging

    from siftark.objects.writer import atomic_write_bytes

    try:
        committed = conn.execute(
            "SELECT 1 FROM captures WHERE capture_id=?", (capture_id,)
        ).fetchone()
        if committed is None and writer.manifest_path.exists():
            disk = json.loads(writer.manifest_path.read_bytes())
            if disk.get("capture_id") == capture_id:
                if old_manifest_bytes is not None:
                    atomic_write_bytes(writer.manifest_path, old_manifest_bytes)
                else:
                    writer.manifest_path.unlink(missing_ok=True)
    except Exception as exc:
        # Leave pending_file on disk so startup/backup recovery completes rollback.
        logging.getLogger(__name__).warning(
            "manifest rollback incomplete for %s (%s); keeping pending journal",
            capture_id,
            type(exc).__name__,
        )
        return
    _unlink_journal_quietly(pending_file, capture_id)


def _register_file_only_capture(
    conn: sqlite3.Connection,
    queue: JobQueue,
    job_id: str,
    *,
    resource_id: str,
    library_root: str | Path,
    submitted_url: str,
    fetch_url: str,
    resolved_page_url_fallback: str | None,
    file_headers: FileHeaders,
    permissions_json: str,
) -> CaptureOutcome:
    """文件直链登记：resource 级 manifest（零 artifact）+ captures 行。

    - **不写任何文件字节**：无 artifact、无 documents；capture 目录不创建
      （CaptureWriter 零 artifact 语义 = 只写 resource 级 manifest.json）；
    - ``coverage_mode='metadata_only'`` 即「仅登记」状态（不是失败，
      契约 §1.2：无 error_category，走 completed 主线）；
    - ``provenance.method`` 记录取得方式（head / get_headers，与 catalog
      v4 link_checks.method 词汇一致）；
    - 回填规则与文章路径同构：title/content_type 只在空/unknown 时写。
    """
    capture_id = new_ulid()
    writer = CaptureWriter(library_root, resource_id, capture_id)
    captured_at = capture_timestamp()
    adapter_revision = f"siftark {__version__} (httpx, metadata-only)"
    resolved_page_url = (
        file_headers.final_url
        if file_headers.final_url != fetch_url
        else resolved_page_url_fallback
    )
    manifest: dict[str, Any] = {
        "schema_version": 1,
        "resource_id": resource_id,
        "capture_id": capture_id,
        "submitted_url": submitted_url,
        "resolved_page_url": resolved_page_url,
        "canonical_identity": {
            "platform": "web",
            "native_id": fetch_url,
            "part_id": None,
        },
        "content_type": "file",
        "access_state": "public",
        "captured_at": captured_at,
        "published_at": None,
        "provenance": {
            "adapter": ADAPTER_NAME,
            "adapter_revision": adapter_revision,
            "method": file_headers.method,
        },
        "coverage": {"mode": COVERAGE_METADATA_ONLY, "complete": True, "missing": []},
        "permissions": manifest_permissions(permissions_json),
        "artifacts": [],
        "relations": [],
    }
    old_manifest_bytes: bytes | None = None
    pending_file: Path | None = None
    failure: tuple[JobState, str] | None = None
    from siftark.service.capture_journal import capture_publish_lock

    try:
        with capture_publish_lock(Path(library_root)):
            try:
                old_manifest_bytes, pending_file = _snapshot_manifest_journal(
                    Path(library_root), writer, resource_id, capture_id
                )
                writer.write_manifest(manifest)
                writer.finish()
                conn.execute("BEGIN")
                conn.execute(
                    "INSERT INTO captures (capture_id, resource_id, submitted_url, "
                    "resolved_page_url, captured_at, access_state, adapter, adapter_revision, "
                    "coverage_mode, coverage_complete, missing, published_at, dir) "
                    "VALUES (?, ?, ?, ?, ?, 'public', ?, ?, ?, 1, '[]', NULL, ?)",
                    (
                        capture_id,
                        resource_id,
                        submitted_url,
                        resolved_page_url,
                        captured_at,
                        ADAPTER_NAME,
                        adapter_revision,
                        COVERAGE_METADATA_ONLY,
                        f"objects/{resource_id}/captures/{capture_id}",
                    ),
                )
                # 回填规则与文章路径同构：title 只在空时写（不覆盖），content_type
                # 仅 unknown → file（人工定型的不动）；save_intent 仅 NULL →
                # file_register（R03-T18：文件登记意图与类型同源，不覆盖显式选择）
                sql_backfill_file = "UPDATE resources SET title=COALESCE(title, ?), content_type=CASE WHEN content_type='unknown' THEN 'file' ELSE content_type END, save_intent=CASE WHEN save_intent IS NULL THEN 'file_register' ELSE save_intent END WHERE resource_id=?"  # noqa: E501
                conn.execute(sql_backfill_file, (_file_title(file_headers.final_url), resource_id))
                conn.execute(
                    "UPDATE jobs SET capture_id=?, "
                    "updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE job_id=?",
                    (capture_id, job_id),
                )
                conn.commit()
                _unlink_journal_quietly(pending_file, capture_id)
            except ManifestInvalid:
                if pending_file is not None:
                    _restore_manifest_if_uncommitted(
                        conn, writer, capture_id, old_manifest_bytes, pending_file
                    )
                failure = (JobState.UNAVAILABLE, "schema_mismatch")
            except CaptureIntegrityError:
                if pending_file is not None:
                    _restore_manifest_if_uncommitted(
                        conn, writer, capture_id, old_manifest_bytes, pending_file
                    )
                failure = (JobState.RETRYABLE_FAILURE, "internal_error")
            except BaseException:
                if conn.in_transaction:
                    conn.rollback()
                if pending_file is not None:
                    _restore_manifest_if_uncommitted(
                        conn, writer, capture_id, old_manifest_bytes, pending_file
                    )
                failure = (JobState.RETRYABLE_FAILURE, "internal_error")
    except BaseException:
        failure = (JobState.RETRYABLE_FAILURE, "internal_error")

    if failure is not None:
        return record_capture_failure(
            queue,
            job_id,
            failure[0],
            failure[1],
            resource_id=resource_id,
            capture_dir=writer.capture_dir,
        )

    # 「仅登记」不是失败（契约 §1.2）：completed 主线，无 error_category
    queue.transition(job_id, JobState.METADATA_SAVED)
    queue.transition(job_id, JobState.CONTENT_SAVED)
    final = queue.transition(job_id, JobState.COMPLETED)
    return CaptureOutcome(
        job_id=job_id,
        resource_id=resource_id,
        capture_id=capture_id,
        state=final.state,
        coverage_mode=COVERAGE_METADATA_ONLY,
        capture_dir=writer.capture_dir,
        error_category=None,
    )


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------


def _register_rendered_capture(
    conn: sqlite3.Connection,
    queue: JobQueue,
    job_id: str,
    *,
    resource_id: str,
    fetch_url: str,
    submitted_url: str,
    resolved_page_url: str | None,
    writer_root: str | Path,
    permissions_json: str,
    render_result,
    renderer_name: str,
) -> CaptureOutcome:
    """R03-T05：渲染取得视图的专用登记（HTTP 空壳 → 受控渲染回退成功）。

    与 HTTP 路径同构的登记（captures/artifacts/documents/manifest/jobs
    单事务）+ 视图正文按视图产出结构块（meta.provenance_detail 标注视图
    id，跨视图重复内容如实保留可辨）+ 质量评估带视图清单（未取得视图进
    missing_detail）。manifest.provenance.method='controlled_render'。
    """
    from siftark.extract import extract_document
    from siftark.objects.writer import CaptureWriter
    from siftark.service.indexing import write_blocks
    from siftark.service.quality_check import (
        QualityInput,
        evaluate_capture_quality,
    )

    capture_id = new_ulid()
    writer = CaptureWriter(writer_root, resource_id, capture_id)
    captured_at = capture_timestamp()
    adapter_revision = f"siftark {__version__} (controlled-render: {renderer_name})"
    content_views = [v for v in render_result.views if v.obtained and v.dom]
    all_blocks = []
    for view in content_views:
        writer.write_artifact(
            kind="source_html",
            filename=f"view-{view.view_id}.html",
            data=view.dom,
            mime="text/html",
        )
        result = extract_document(view.dom, base_url=fetch_url)
        for block in result.blocks:
            meta = dict(block.meta)
            meta["provenance_detail"] = f"rendered_view:{view.view_id}"
            all_blocks.append(
                ContentBlock(
                    text=block.text,
                    kind=block.kind,
                    origin=block.origin,
                    section=block.section,
                    anchor=block.anchor,
                    ord=block.ord,
                    start_ms=block.start_ms,
                    end_ms=block.end_ms,
                    meta=meta,
                )
            )
    # 视图块序重排：各视图 ord 从 0 起，拼接后统一 0 基连续（T05 接线说明）
    renumbered = [
        ContentBlock(
            text=b.text,
            kind=b.kind,
            origin=b.origin,
            section=b.section,
            anchor=None,
            ord=i,
            start_ms=b.start_ms,
            end_ms=b.end_ms,
            meta=b.meta,
        )
        for i, b in enumerate(all_blocks)
    ]
    doc_result = ExtractResult(
        blocks=renumbered,
        dropped_blocks=0,
        recovered_elements=0,
    )
    view_manifest = [
        {
            "view_id": v.view_id,
            "discovered_via": v.discovered_via,
            "obtained": v.obtained,
            "reason": v.missing_reason or "",
            "next_action": v.next_action or "渲染补取该视图",
        }
        for v in render_result.views
    ]
    missing = [v.view_id for v in render_result.views if not v.obtained]

    manifest: dict[str, Any] = {
        "schema_version": 1,
        "resource_id": resource_id,
        "capture_id": capture_id,
        "submitted_url": submitted_url,
        "resolved_page_url": resolved_page_url,
        "canonical_identity": {"platform": "web", "native_id": fetch_url, "part_id": None},
        "content_type": "article",
        "access_state": "public",
        "captured_at": captured_at,
        "published_at": None,
        "provenance": {
            "adapter": ADAPTER_NAME,
            "adapter_revision": adapter_revision,
            "method": "controlled_render",
            "render": {
                "status": render_result.status,
                "views": view_manifest,
                "enforcement": {
                    k: getattr(render_result.enforcement, k)
                    for k in ("navigation", "redirect", "subresource", "popup", "download")
                }
                if render_result.enforcement is not None
                else None,
            },
        },
        "coverage": {
            "mode": COVERAGE_FULL_TEXT,
            "complete": not missing and render_result.status == "ok",
            "missing": [f"view_not_obtained:{m}" for m in missing],
        },
        "permissions": manifest_permissions(permissions_json),
        "artifacts": [dataclasses.asdict(r) for r in writer.artifacts],
        "relations": [],
    }
    from siftark.service.capture_journal import capture_publish_lock

    with capture_publish_lock(Path(writer_root)):
        old_manifest_bytes, pending_file = _snapshot_manifest_journal(
            Path(writer_root), writer, resource_id, capture_id
        )
        try:
            writer.write_manifest(manifest)
            writer.finish()
            conn.execute("BEGIN")
            conn.execute(
                "INSERT INTO captures (capture_id, resource_id, submitted_url, resolved_page_url, "
                "captured_at, access_state, adapter, adapter_revision, coverage_mode, "
                "coverage_complete, missing, published_at, dir) "
                "VALUES (?, ?, ?, ?, ?, 'public', ?, ?, ?, ?, ?, NULL, ?)",
                (
                    capture_id,
                    resource_id,
                    submitted_url,
                    resolved_page_url,
                    captured_at,
                    ADAPTER_NAME,
                    adapter_revision,
                    COVERAGE_FULL_TEXT,
                    1 if manifest["coverage"]["complete"] else 0,
                    json.dumps(manifest["coverage"]["missing"], ensure_ascii=False),
                    f"objects/{resource_id}/captures/{capture_id}",
                ),
            )
            for record in writer.artifacts:
                conn.execute(
                    "INSERT INTO artifacts (artifact_id, capture_id, kind, path, mime, bytes, "
                    "sha256) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        new_ulid(),
                        capture_id,
                        record.kind,
                        record.path,
                        record.mime,
                        record.bytes,
                        record.sha256,
                    ),
                )
            conn.execute(
                "UPDATE resources SET content_type=CASE WHEN content_type='unknown' "
                "THEN 'article' ELSE content_type END WHERE resource_id=?",
                (resource_id,),
            )
            conn.execute(
                "UPDATE jobs SET capture_id=?, updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') "
                "WHERE job_id=?",
                (capture_id, job_id),
            )
            stats = write_blocks(
                conn, capture_id, doc_result.blocks, basis=f"render-v1:{renderer_name}"
            )
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            _restore_manifest_if_uncommitted(
                conn, writer, capture_id, old_manifest_bytes, pending_file
            )
            raise
        _unlink_journal_quietly(pending_file, capture_id)
    evaluate_capture_quality(
        conn,
        QualityInput(
            capture_id=capture_id,
            fetch_state="ok",
            extract_result=doc_result,
            document_count=stats.written + stats.reused,
            view_manifest=view_manifest,
            baseline_missing=manifest["coverage"]["missing"],
        ),
    )
    conn.commit()
    queue.transition(job_id, JobState.METADATA_SAVED)
    queue.transition(job_id, JobState.CONTENT_SAVED)
    queue.transition(job_id, JobState.COMPLETED)
    return CaptureOutcome(
        job_id=job_id,
        resource_id=resource_id,
        capture_id=capture_id,
        state=JobState.COMPLETED,
        coverage_mode=COVERAGE_FULL_TEXT,
        capture_dir=writer.capture_dir,
        error_category=None,
    )


def capture_web_page(
    conn: sqlite3.Connection,
    queue: JobQueue,
    job_id: str,
    *,
    library_root: str | Path,
    policy: Policy,
    transport: httpx.BaseTransport | None = None,
    expander: Callable[[str], str] | None = None,
    submitted_url: str | None = None,
    renderer=None,
) -> CaptureOutcome:
    """对处于 queued 的 web 平台 capture job 执行端到端抓取与登记。

    :param renderer: R03-T05 受控渲染器注入（siftark.render.Renderer）。
        None（默认）= 零渲染（HTTP 空壳如实 needs_client，保持离线纪律）；
        注入后 empty_shell 页面尝试受控渲染回退（成功走视图登记路径，
        失败维持 needs_client）。

    :param conn: catalog 连接（siftark.catalog.connect/init_db 产出）
    :param queue: 同一连接上的 JobQueue
    :param library_root: 库根（资料包写 ``objects/<rid>/captures/<cid>/``）
    :param policy: 已加载的 Policy（网络闸门由此构造）
    :param transport: httpx transport 注入（测试 MockTransport；生产 None）
    :param expander: 短链展开器（``Callable[[str], str]``；见 identity.parse）
    :param submitted_url: 用户提交的原始 URL 串（§3.2「用户提交的原始URL」；
        §3.6 四档语义：submitted 原样 / resolved 展开 / canonical 清洗后
        分立存档）。传了 → captures.submitted_url 与 manifest.submitted_url
        都用**原串**原样存档（不做清洗）；抓取本身仍用 resources.native_id
        （规范化 fetch_url）。未传（None）→ 向后兼容退回 native_id。
        调用方（P1-T9 capture_url 入口）应传入 ``UrlIdentity.submitted_url``。
    :raises JobNotFound: job_id 不存在
    :raises IllegalTransition: job 不在 queued（completed 的幂等重入除外）
    :raises ValueError: 资源不是 web 平台（P2 适配器的职责，误路由是编程错误）
    """
    job = queue.get(job_id)
    if job is None:
        raise JobNotFound(job_id)
    if job.state is JobState.COMPLETED:
        return completed_capture(conn, job, library_root)
    if job.state is not JobState.QUEUED:
        raise IllegalTransition(
            f"capture_web_page 要求 job 处于 queued（当前 {job.state.value}；"
            "completed 之外的中间态请先 recover/retry 回 queued）"
        )

    resource_row = conn.execute(
        "SELECT platform, native_id, part_id FROM resources WHERE resource_id=?",
        (job.resource_id,),
    ).fetchone()
    if resource_row is None:
        raise RuntimeError("job 指向的 resource 行不存在（catalog 状态不一致）")
    if resource_row["platform"] != "web":
        raise ValueError(
            f"web adapter 只处理 platform=web 的资源（收到 {resource_row['platform']!r}）；"
            "其他平台由 P2 适配器处理"
        )
    resource_id = job.resource_id
    fetch_url = resource_row["native_id"]
    # §3.2/§3.6 四档语义：submitted 原样存档（不清洗）/ resolved 展开 /
    # canonical 清洗（native_id）。原串只进存档字段；抓取永远走规范化
    # fetch_url。submitted_url 未传（None）→ 向后兼容退回 native_id。
    archive_submitted_url = submitted_url if submitted_url is not None else fetch_url

    guard = NetworkGuard(policy)
    queue.transition(job_id, JobState.PROBING)

    # ------------------------------------------------------------- 探测+抓取
    try:
        resolved = parse_identity(fetch_url, expander)
    except ShortLinkUnresolved:
        return record_capture_failure(
            queue,
            job_id,
            JobState.RETRYABLE_FAILURE,
            "network_error",
            resource_id=resource_id,
            capture_dir=None,
        )
    except IdentityError:
        return record_capture_failure(
            queue,
            job_id,
            JobState.RETRYABLE_FAILURE,
            "decode_error",
            resource_id=resource_id,
            capture_dir=None,
        )

    # Exact status URLs use X's public text representation. The ordinary page
    # can otherwise pass validation with only a non-readable JavaScript shell.
    public_url = x_status_url(fetch_url)
    if not public_url:
        gh_outcome = capture_github_repo(
            conn,
            queue,
            job_id,
            resource_id=resource_id,
            library_root=library_root,
            fetch_url=fetch_url,
            submitted_url=archive_submitted_url,
            resolved_page_url=resolved.resolved_page_url,
            permissions_json=job.permissions,
            guard=guard,
            transport=transport,
        )
        if gh_outcome is not None:
            return gh_outcome
    try:
        if public_url:
            fetched = fetch_public_post(fetch_url, public_url, guard=guard, transport=transport)
            if fetched is None:
                return record_capture_failure(
                    queue, job_id, JobState.NEEDS_CLIENT, "needs_client",
                    resource_id=resource_id, capture_dir=None,
                )
        else:
            fetched = fetch_document(fetch_url, guard=guard, transport=transport)
    except FetchError as exc:
        if public_url and exc.status in (401, 403):
            return record_capture_failure(
                queue, job_id, JobState.NEEDS_CLIENT, "needs_client",
                resource_id=resource_id, capture_dir=None,
            )
        return record_fetch_error(queue, job_id, exc, resource_id=resource_id)
    except NetworkForbidden:
        # 政策拒绝重试无意义：unavailable 终态；policy_refused 为
        # NetworkGuard 拒绝专用类别（states.ERROR_CATEGORIES 已扩充）
        return record_capture_failure(
            queue,
            job_id,
            JobState.UNAVAILABLE,
            "policy_refused",
            resource_id=resource_id,
            capture_dir=None,
        )

    page_root = None
    if isinstance(fetched, PublicPost):
        page = fetched
    else:
        # ------------------------------------------------------- 文件闸门分流
        # 已识别文件直链：只登记元数据（零 body 迭代、零文件落盘），不进
        # 200≠正文校验/文章提取/图片本地化（也就到不了 JS 渲染兜底建议）
        if fetched.is_file:
            assert fetched.file_headers is not None  # is_file 的结构保证
            return _register_file_only_capture(
                conn,
                queue,
                job_id,
                resource_id=resource_id,
                library_root=library_root,
                submitted_url=archive_submitted_url,
                fetch_url=fetch_url,
                resolved_page_url_fallback=resolved.resolved_page_url,
                file_headers=fetched.file_headers,
                permissions_json=job.permissions,
            )
        page = fetched.page
        assert page is not None  # 非 file 的结构保证

        # --------------------------------------------------------- 200 ≠ 正文
        try:
            page_root = lxml.html.fromstring(page.html)
        except (lxml.etree.LxmlError, ValueError):
            page_root = None
        verdict = classify_page(page.html, page.final_url, page_root=page_root)
        if not verdict.ok and verdict.failure == "empty_shell" and renderer is not None:
            # R03-T05 接线：HTTP 空壳 → 受控渲染回退（显式注入 renderer 才启用，
            # 默认零渲染保持离线纪律）。取得视图 → 专用登记路径；旁路/失败 →
            # 维持 needs_client 语义（渲染限制如实进质量/说明，不包装成功）。
            from siftark.render import render_page

            render_result = render_page(fetch_url, renderer=renderer, guard=guard)
            content_views = [v for v in render_result.views if v.obtained and v.dom]
            if content_views:
                return _register_rendered_capture(
                    conn,
                    queue,
                    job_id,
                    resource_id=resource_id,
                    fetch_url=fetch_url,
                    submitted_url=archive_submitted_url,
                    resolved_page_url=page.final_url,
                    writer_root=library_root,
                    permissions_json=job.permissions,
                    render_result=render_result,
                    renderer_name=renderer.name,
                )
        if not verdict.ok and verdict.failure:
            state, category, via_metadata = _VERDICT_LANDING[verdict.failure]
            return record_capture_failure(
                queue,
                job_id,
                state,
                category,
                resource_id=resource_id,
                capture_dir=None,
                via_metadata_saved=via_metadata,
            )

    return _store_article(
        conn, queue, job_id, page,
        resource_id=resource_id, library_root=library_root, guard=guard, transport=transport,
        submitted_url=archive_submitted_url, fetch_url=fetch_url,
        resolved_fallback=resolved.resolved_page_url, permissions_json=job.permissions,
        page_root=page_root,
    )


def _scan_empty_tables_dom(root: lxml.html.HtmlElement) -> list[dict]:
    """Mirror ``quality_check.scan_empty_tables`` on an already-parsed DOM tree."""
    hints: list[dict] = []
    for table in root.xpath("//table"):
        trs = table.xpath(".//tr")
        has_header = bool(table.xpath(".//th"))
        data_rows = len(trs) - (1 if has_header else 0)
        if data_rows <= 0:
            hints.append(
                {
                    "id": table.get("id") or "",
                    "header_cells": len(table.xpath(".//th")),
                    "rows": len(trs),
                }
            )
    return hints


def _store_article(
    conn: sqlite3.Connection,
    queue: JobQueue,
    job_id: str,
    page: FetchedPage | PublicPost,
    *,
    resource_id: str,
    library_root: str | Path,
    guard: NetworkGuard,
    transport: httpx.BaseTransport | None,
    submitted_url: str,
    fetch_url: str,
    resolved_fallback: str | None,
    permissions_json: str,
    page_root: lxml.html.HtmlElement | None = None,
) -> CaptureOutcome:
    """Store the source and publish through one versioned article contract."""
    capture_id = new_ulid()
    writer = CaptureWriter(library_root, resource_id, capture_id)
    captured_at = capture_timestamp()
    try:
        source_html = page.article.content_html if isinstance(page, PublicPost) else page.html
        writer.write_artifact(
            kind="source_html", filename="source.html", data=source_html, mime="text/html"
        )
        if isinstance(page, PublicPost):
            method, adapter_kind = "x_oembed", "X oEmbed"
            article, doc_result = page.article, page.documents
            body_md = article.content_md
            source_url = resolved_page_url = page.url
            image_outcomes = []
            missing = [X_TEXT_ONLY]
        else:
            method, adapter_kind = "direct_http", "httpx, readability-lxml"
            source_url = fetch_url
            resolved_page_url = page.final_url if page.final_url != fetch_url else resolved_fallback
            if extract_article is _DEFAULT_EXTRACT_ARTICLE:
                article, content_root = _extract_article_with_roots(
                    source_html, page.final_url, page_root=page_root
                )
            else:
                article = extract_article(source_html, page.final_url)
                content_root = None
            doc_result = extract_document(
                source_html,
                base_url=page.final_url,
                content_html=article.content_html,
                page_root=page_root,
                content_root=content_root,
            )
            body_md, image_outcomes = localize_images(
                article.content_md, page.final_url, writer=writer, guard=guard, transport=transport
            )
            missing = missing_images(image_outcomes)
            if article.unrasterized_charts > 0:
                missing.append(f"unrasterized_charts:{article.unrasterized_charts}")
            if page.truncated:
                missing.insert(0, f"body_truncated:{page.body_bytes}")
        adapter_revision = f"siftark {__version__} ({adapter_kind})"
        source_text = article_source_text(article, source_url, captured_at, body_md)
        writer.write_artifact(
            kind="source_text", filename="source-text.md", data=source_text, mime="text/markdown"
        )
        manifest: dict[str, Any] = {
            "schema_version": 1,
            "resource_id": resource_id,
            "capture_id": capture_id,
            "submitted_url": submitted_url,
            "resolved_page_url": resolved_page_url,
            "canonical_identity": {
                "platform": "web",
                "native_id": fetch_url,
                "part_id": None,
            },
            "content_type": "article",
            "access_state": "public",
            "captured_at": captured_at,
            "published_at": manifest_published_at(article.published_at),
            "provenance": {
                "adapter": ADAPTER_NAME,
                "adapter_revision": adapter_revision,
                "method": method,
            },
            "coverage": {
                "mode": COVERAGE_FULL_TEXT,
                "complete": not missing,
                "missing": missing,
            },
            # R14-T03/REV08：逐图来源映射（新增可选键，旧 manifest 无此键照常
            # 读取）；coverage.missing 维持脱敏不带 URL 的既有纪律
            "images": images_manifest_entries(image_outcomes),
            "permissions": manifest_permissions(permissions_json),
            "artifacts": [dataclasses.asdict(record) for record in writer.artifacts],
            "relations": [],
        }
        from siftark.service.capture_journal import capture_publish_lock

        with capture_publish_lock(Path(library_root)):
            old_manifest_bytes, pending_file = _snapshot_manifest_journal(
                Path(library_root), writer, resource_id, capture_id
            )
            try:
                writer.write_manifest(manifest)
                writer.finish()

                current_rows = register_article_capture(
                    conn,
                    adapter=ADAPTER_NAME,
                    job_id=job_id,
                    resource_id=resource_id,
                    capture_id=capture_id,
                    submitted_url=submitted_url,
                    resolved_page_url=resolved_page_url,
                    captured_at=captured_at,
                    published_at=manifest["published_at"],
                    adapter_revision=adapter_revision,
                    coverage_complete=not missing,
                    missing=missing,
                    capture_rel_dir=f"objects/{resource_id}/captures/{capture_id}",
                    writer=writer,
                    article=article,
                    doc_result=doc_result,
                )
            except BaseException:
                _restore_manifest_if_uncommitted(
                    conn, writer, capture_id, old_manifest_bytes, pending_file
                )
                raise
            _unlink_journal_quietly(pending_file, capture_id)
        # R03-T06：分层质量评估（同事务外独立提交；HTTP 直取路径无渲染
        # 视图清单，动态表缺口由 empty_table_hints 提示——V05 语义）
        from siftark.service.quality_check import (
            QualityInput,
            evaluate_capture_quality,
            scan_empty_tables,
        )

        empty_hints = (
            _scan_empty_tables_dom(page_root)
            if page_root is not None
            else scan_empty_tables(source_html)
        )
        evaluate_capture_quality(
            conn,
            QualityInput(
                capture_id=capture_id,
                fetch_state="ok",
                extract_result=doc_result,
                document_count=current_rows,
                empty_table_hints=empty_hints,
                baseline_missing=missing,
            ),
        )
        conn.commit()
    except ManifestInvalid:
        # manifest 禁式/schema 拒收（如 URL 带签名参数）：确定性失败，重试无解
        return record_capture_failure(
            queue,
            job_id,
            JobState.UNAVAILABLE,
            "schema_mismatch",
            resource_id=resource_id,
            capture_dir=writer.capture_dir,
        )
    except CaptureIntegrityError:
        return record_capture_failure(
            queue,
            job_id,
            JobState.RETRYABLE_FAILURE,
            "internal_error",
            resource_id=resource_id,
            capture_dir=writer.capture_dir,
        )
    except Exception:
        # 未预期异常（磁盘写失败、catalog 写失败等）：落旁路态如实上报；
        # 半成品目录保留但不登记 capture 行（铁律 6 + 半成品纪律）
        return record_capture_failure(
            queue,
            job_id,
            JobState.RETRYABLE_FAILURE,
            "internal_error",
            resource_id=resource_id,
            capture_dir=writer.capture_dir,
        )

    # ------------------------------------------------------- 状态推进到终点
    queue.transition(job_id, JobState.METADATA_SAVED)
    queue.transition(job_id, JobState.CONTENT_SAVED)
    final = queue.transition(job_id, JobState.COMPLETED)

    return CaptureOutcome(
        job_id=job_id,
        resource_id=resource_id,
        capture_id=capture_id,
        state=final.state,
        coverage_mode=COVERAGE_FULL_TEXT,
        capture_dir=writer.capture_dir,
        error_category=None,
    )
