"""Local file imports. Validate before opening the coordinated catalog session."""

from __future__ import annotations

import hashlib
import json
import logging
import shutil
import sqlite3
import urllib.parse
from collections.abc import Callable
from contextlib import AbstractContextManager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from siftark.adapters.local_video import (
    register_media_import,
    resolve_import_identity,
    validate_media_file,
)
from siftark.adapters.web.extract import extract_article
from siftark.contracts.import_formats import IMPORT_SUFFIXES
from siftark.extract import ExtractResult, extract_document, markdown_to_blocks
from siftark.file_hash import sha256_file
from siftark.identity import parse as parse_identity
from siftark.identity.types import CanonicalIdentity, UrlIdentity
from siftark.jobs import JobQueue, JobState
from siftark.jobs.guidance import next_action_text
from siftark.jobs.ulid import new_ulid
from siftark.objects.writer import CaptureWriter
from siftark.policy import PolicyEngine
from siftark.service.image_archive import ImageArchive
from siftark.service.indexing import (
    index_capture_vector,
    write_blocks,
)
from siftark.service.notes import persist_capture_note
from siftark.service.results import CaptureUrlResult, ImportFileError
from siftark.service.stages import register_stage_jobs

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class LocalFiles:
    root: Path
    engine: PolicyEngine
    session: Callable[[], AbstractContextManager[tuple[sqlite3.Connection, JobQueue]]]
    max_bytes: int

    @property
    def images(self) -> ImageArchive:
        return ImageArchive(self.root, self.engine, self.max_bytes)

    def import_manual_file(
        self,
        file_path: str | Path,
        url: str = "",
        *,
        note: str | None = None,
        display_name: str | None = None,
    ) -> CaptureUrlResult:
        """人工路线产物导入（P2-G2）：直抓失败后用户经浏览器剪藏或本地保存等方式
        取得的 HTML/Markdown 文件，以同一资料包格式入库。

        - 身份来自 ``url``（资源已存在则复用，不建重复资源——G1-1 语义）；
        - provenance 诚实标注 ``adapter='browser_clipper'`` + ``method='manual_import'``；
        - 文件不合法（缺失/空/超限/格式）→ :class:`ImportFileError`（不建 job，
          没有任务可言）；HTML 走 readability 结构提取，失败如实落 partial。
        """
        path = Path(file_path).expanduser()
        if not path.is_file():
            raise ImportFileError("file_not_found")
        if path.suffix.lower() not in IMPORT_SUFFIXES["file"]:
            raise ImportFileError("unsupported_format")
        from siftark.objects.reader import read_limited

        data = read_limited(path, self.max_bytes)
        if not data:
            raise ImportFileError("empty_file")  # 禁占位空文件语义
        if len(data) > self.max_bytes:
            raise ImportFileError("too_large")

        raw_url = (url or "").strip()
        if raw_url:
            identity = parse_identity(raw_url)  # IdentityError 透传（调用方如实展示）
        else:
            digest = hashlib.sha256(data).hexdigest()
            synthetic = f"local-file:{digest}"
            identity = UrlIdentity(
                submitted_url=synthetic,
                resolved_page_url=None,
                identity=CanonicalIdentity("web", synthetic, None),
            )
        capture_id = new_ulid()
        with self.session() as (conn, queue):
            submit = queue.submit(identity, note=note)
            persist_capture_note(conn, submit.resource_id, note)
            resource_id = submit.resource_id
            # 显式导入是用户动作：duplicate 也要新 job 可推进（submit 的
            # duplicate 行是 completed 标记，无法转移）
            job_id = queue.new_job(resource_id) if submit.duplicate else submit.job_id
            queue.transition(job_id, JobState.PROBING)

            writer = CaptureWriter(self.root, resource_id, capture_id)
            try:
                records = []
                article = None
                doc_result = ExtractResult(blocks=[])
                empty_tables = []
                if path.suffix.lower() == ".md":
                    md_text = data.decode("utf-8", errors="replace")
                    records.append(
                        writer.write_artifact(
                            "source_text",
                            "source-text.md",
                            data,
                            mime="text/markdown",
                        )
                    )
                    doc_result = markdown_to_blocks(md_text)
                    first = doc_result.blocks[0] if doc_result.blocks else None
                    title = display_name or (
                        first.text[:300] if first and first.kind == "heading" else path.stem
                    )
                    missing = []
                else:
                    html_text = data.decode("utf-8", errors="replace")
                    records.append(
                        writer.write_artifact("source_html", "source.html", data, mime="text/html")
                    )
                    try:
                        article = extract_article(html_text, identity.submitted_url)
                        doc_result = extract_document(html_text, base_url=identity.submitted_url)
                    except Exception:  # noqa: BLE001 — readability 对畸形 HTML 的各种抛法
                        article = None
                    from siftark.service.quality_check import scan_empty_tables

                    empty_tables = scan_empty_tables(html_text)
                    if article is None:
                        # 提取失败：保留原始 HTML（已写），正文缺失如实标注
                        title = display_name or path.stem
                        missing = ["extract_failed"]
                    else:
                        title = article.title or display_name or path.stem
                        records.append(
                            writer.write_artifact(
                                "source_text",
                                "source-text.md",
                                article.content_md,
                                mime="text/markdown",
                            )
                        )
                        missing = []
                if not doc_result.blocks and "extract_failed" not in missing:
                    missing.append("extract_failed")
                if doc_result.dropped_blocks:
                    missing.append(f"blocks_truncated:{doc_result.dropped_blocks}")
                if empty_tables:
                    missing.append("empty_tables")
                body_ok = bool(doc_result.blocks) and not missing
                coverage_mode = "full_text" if body_ok else "partial_deep_read"
                captured_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
                manifest = {
                    "schema_version": 1,
                    "resource_id": resource_id,
                    "capture_id": capture_id,
                    "submitted_url": identity.submitted_url,
                    "resolved_page_url": identity.resolved_page_url,
                    "canonical_identity": {
                        "platform": identity.identity.platform,
                        "native_id": identity.identity.native_id,
                        "part_id": identity.identity.part_id,
                    },
                    "content_type": "article",
                    "access_state": "authenticated",
                    "captured_at": captured_at,
                    "published_at": None,
                    "provenance": {
                        "adapter": "browser_clipper",
                        "adapter_revision": "manual",
                        "method": "manual_import",
                    },
                    "coverage": {
                        "mode": coverage_mode,
                        "complete": body_ok,
                        "missing": missing,
                    },
                    "permissions": self.engine.effective_permissions(None).to_json(),
                    "artifacts": [
                        {
                            "kind": r.kind,
                            "path": r.path,  # write_artifact 已保证 captures/<cid>/ 前缀
                            "mime": r.mime,
                            "bytes": r.bytes,
                            "sha256": r.sha256,
                            "model_revision": None,
                            "prompt_version": None,
                        }
                        for r in records
                    ],
                    "relations": [],
                }
                from siftark.objects.layout import reject_symlinked_ancestors
                from siftark.service.capture_journal import (
                    ARTICLE_PUBLISH_PENDING_DIR,
                    capture_publish_lock,
                    recover_pending_journal,
                    write_pending_journal,
                )

                with capture_publish_lock(self.root):
                    old_manifest_bytes: bytes | None = None
                    previous_capture_id: str | None = None
                    if writer.manifest_path.exists() or writer.manifest_path.is_symlink():
                        reject_symlinked_ancestors(self.root, writer.manifest_path)
                        if writer.manifest_path.is_symlink():
                            raise ValueError("unsafe_manifest")
                        old_manifest_bytes = writer.manifest_path.read_bytes()
                        prev_doc = json.loads(old_manifest_bytes)
                        if isinstance(prev_doc, dict) and isinstance(
                            prev_doc.get("capture_id"), str
                        ):
                            previous_capture_id = prev_doc["capture_id"]
                    journal_path = write_pending_journal(
                        self.root,
                        ARTICLE_PUBLISH_PENDING_DIR,
                        resource_id=resource_id,
                        capture_id=capture_id,
                        previous_capture_id=previous_capture_id,
                        created_resource=False,
                        old_manifest_bytes=old_manifest_bytes,
                    )
                    try:
                        conn.execute("BEGIN IMMEDIATE")
                        conn.execute(
                            "INSERT INTO captures (capture_id, resource_id, submitted_url, "
                            "resolved_page_url, captured_at, access_state, adapter, "
                            "adapter_revision, coverage_mode, coverage_complete, missing, "
                            "published_at, dir) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (
                                capture_id,
                                resource_id,
                                identity.submitted_url,
                                identity.resolved_page_url,
                                captured_at,
                                "authenticated",
                                "browser_clipper",
                                "manual",
                                manifest["coverage"]["mode"],
                                1 if manifest["coverage"]["complete"] else 0,
                                json.dumps(manifest["coverage"]["missing"]),
                                None,
                                f"objects/{resource_id}/captures/{capture_id}",
                            ),
                        )
                        for r in records:
                            # path 形态与 web pipeline 一致：captures/<cid>/... 相对
                            # resource 目录（drill verify 按此前缀解析）
                            conn.execute(
                                "INSERT INTO artifacts (artifact_id, capture_id, kind, path, "
                                "mime, bytes, sha256) VALUES (?,?,?,?,?,?,?)",
                                (
                                    new_ulid(),
                                    capture_id,
                                    r.kind,
                                    r.path,
                                    r.mime,
                                    r.bytes,
                                    r.sha256,
                                ),
                            )
                        conn.execute(
                            "UPDATE resources SET title=COALESCE(?, title), "
                            "content_type='article' WHERE resource_id=?",
                            (title, resource_id),
                        )
                        conn.execute(
                            "UPDATE jobs SET capture_id=? WHERE job_id=?",
                            (capture_id, job_id),
                        )
                        # 与网页获取共用结构块和派生集合，代码/列表/表格不再漏索引。
                        stats = write_blocks(
                            conn,
                            capture_id,
                            doc_result.blocks,
                            basis="extract-v1:manual_import",
                        )
                        from siftark.service.quality_check import (
                            QualityInput,
                            evaluate_capture_quality,
                        )

                        evaluate_capture_quality(
                            conn,
                            QualityInput(
                                capture_id=capture_id,
                                fetch_state="ok",
                                extract_result=doc_result,
                                document_count=stats.written + stats.reused,
                                baseline_missing=missing,
                                empty_table_hints=empty_tables,
                            ),
                        )
                        writer.write_manifest(manifest)
                        writer.finish()
                        conn.commit()
                    except Exception:
                        conn.rollback()
                        with suppress(Exception):
                            recover_pending_journal(
                                conn,
                                self.root,
                                ARTICLE_PUBLISH_PENDING_DIR,
                                capture_id=capture_id,
                            )
                        raise
                    with suppress(OSError):
                        journal_path.unlink(missing_ok=True)
            except Exception:
                with suppress(ValueError, sqlite3.Error):
                    queue.transition(job_id, JobState.CANCELLED)
                raise
            queue.transition(job_id, JobState.METADATA_SAVED)
            queue.transition(job_id, JobState.CONTENT_SAVED)
            # R02-T10：正文取得 → summarize/index 阶段登记（index 幂等登记
            # 内含 index_capture_vector 语义；提取失败 HTML 无 documents，
            # 阶段执行诚实 no-op）
            if doc_result.blocks:
                register_stage_jobs(conn, resource_id, capture_id)
                from siftark.service.translation import request as request_translation

                request_translation(conn, self.root, capture_id)
            else:
                index_capture_vector(conn, capture_id)
            queue.transition(job_id, JobState.COMPLETED)
            return CaptureUrlResult(
                job_id=job_id,
                resource_id=resource_id,
                state=JobState.COMPLETED.value,
                next_action=next_action_text(JobState.COMPLETED),
                duplicate=submit.duplicate,
            )

    # ------------------------------------------------------------------ R14-T01

    @staticmethod
    def _validate_image_source_url(source_url: str | None) -> str | None:
        """图片来源 URL 预检（R14-T01r1 REV02 + T01r2 R1-04，副作用前执行）。

        接受：None/空白（本地导入，不参与身份）；或**结构合法**的 http(s)
        URL——经 ``urlparse`` 结构化解析：必须有 host、**不得携带 userinfo
        凭据**（``user:pass@host`` 形态整串拒绝，凭据永不进 manifest——
        铁律 3），端口/IPv6 语法非法（解析或 port 访问抛 ValueError）统一
        归 ``invalid_source_url``；且不命中 manifest 既有隐私禁式
        （token=/__biz=/password= 等 query 形态）。其余一律
        :class:`ImportFileError`(``invalid_source_url``)——预检失败时
        catalog 与对象目录零副作用。错误正文为固定脱敏类别串，
        **不回显输入 URL**（敏感输入不进日志/错误正文）。
        """
        from siftark.export.public_text import contains_credentials, url_has_credentials
        from siftark.objects.manifest import MANIFEST_FORBIDDEN_PATTERNS

        if source_url is None:
            return None
        stripped = source_url.strip()
        if not stripped:
            return None
        low = stripped.lower()
        if not low.startswith(("http://", "https://")):
            raise ImportFileError("invalid_source_url")
        try:
            parsed = urllib.parse.urlparse(stripped)
            _ = parsed.port  # 非法/越界端口在属性访问时抛 ValueError
            hostname = parsed.hostname
        except ValueError:
            # 畸形 IPv6（未闭合 '['）等 urlparse 解析失败：统一脱敏类别
            raise ImportFileError("invalid_source_url") from None
        if not hostname:
            raise ImportFileError("invalid_source_url")
        if parsed.username is not None or parsed.password is not None:
            # userinfo（含空串 ``@host`` 形态）一律拒：来源 URL 仅作溯源
            # 记录，任何凭据形态都不得进入 manifest.submitted_url
            raise ImportFileError("invalid_source_url")
        if (
            url_has_credentials(stripped)
            or contains_credentials(stripped)
            or any(p.search(stripped) for p in MANIFEST_FORBIDDEN_PATTERNS)
        ):
            raise ImportFileError("invalid_source_url")
        return stripped

    def import_image_file(
        self,
        file_path: str | Path,
        *,
        source_url: str | None = None,
        note: str | None = None,
        display_name: str | None = None,
    ) -> CaptureUrlResult:
        """独立图片导入（R14-T01）：本地图片作为收藏内容入库。

        - **内容身份**（REV06）：``platform='image'`` + 内容 sha256 前 16 位
          独立命名空间——与来源网页身份彻底解耦：同图重导同资源、同来源
          不同图不同资源、绝不复用/改写既有网页资源（无 retype）。
        - **来源 URL 仅 provenance**：合法 http(s) 时存 ``submitted_url``
          （详情页「打开来源」），否则 ``local-image:<sha16>`` 如实标注本地
          导入；不参与身份键、不渲染为可点内部链接。R14-T01r1 REV02：
          URL 结构（http(s) 前缀 + host）与既有隐私禁式（token=/__biz= 等
          query 形态）在**任何 catalog/对象副作用之前**预检，命中即
          ``invalid_source_url``，不留半截任务或未登记文件。
        - **有限真实解码验证**（C2）：Pillow 完整解码、只收静态图
          （``n_frames>1`` 拒）、宽高 ≤12000px、总像素 ≤48MP、字节 ≤20MB
          （共用 IMPORT_MAX_BYTES；R14-T01r1 REV04：stat 预检 + 预算+1
          有限读取，不先整读再判）；原件字节原样复制保存，不重编码。
        - 索引走本地 index 任务（登记不执行，本地模型后台处理）；**不登记
          summarize**（无正文可摘要，杜绝云调用）。失败处理（REV02 + R1-02
          受控顺序：catalog 登记在前、资源级 manifest 于**提交成功后**发布）：
          提交前失败（复制/登记）清本 capture 目录、任务转 CANCELLED，旧
          manifest 字节与旧 capture/原图原样保住；提交后 manifest 发布失败
          （理论不可达的防御层）**保留已登记资产**、任务落 retryable_failure，
          manifest 停留旧版本（历史清单权威在 catalog），同资源并发失败的
          恢复不覆盖他人已成功发布的新 manifest。

        :raises ImportFileError: file_not_found/unsupported_format/empty_file/
            too_large/decode_failed/animated_image/dimensions_exceeded/
            invalid_source_url/manifest_rejected/copy_failed
        """
        from siftark.media.image_verify import (
            ImageVerifyError,
            read_limited,
            verify_image,
        )

        path = Path(file_path).expanduser()
        if not path.is_file():
            raise ImportFileError("file_not_found")
        suffix = path.suffix.lower()
        if suffix not in IMPORT_SUFFIXES["image"]:
            raise ImportFileError("unsupported_format")
        # REV02：来源 URL 预检在最前（先于读文件与一切 catalog/对象副作用）
        source_url = self._validate_image_source_url(source_url)
        # REV04：stat 预检 + 预算+1 有限读取（防"检查后增长"，不整读大文件）
        if path.stat().st_size > self.max_bytes:
            raise ImportFileError("too_large")
        data = read_limited(path, self.max_bytes)
        if not data:
            raise ImportFileError("empty_file")
        if len(data) > self.max_bytes:
            raise ImportFileError("too_large")
        try:
            meta = verify_image(data, suffix)
        except ImageVerifyError as exc:
            raise ImportFileError(exc.reason) from None

        digest = hashlib.sha256(data).hexdigest()
        native_id = digest[:16]
        submitted_url = source_url or f"local-image:{native_id}"
        identity = UrlIdentity(
            submitted_url=submitted_url,
            resolved_page_url=None,
            identity=CanonicalIdentity("image", native_id, None),
        )
        title = (note or "").strip() or display_name or f"图片 {path.name}"

        with self.session() as (conn, queue):
            submit = queue.submit(identity, note=note)
            persist_capture_note(conn, submit.resource_id, note)
            resource_id = submit.resource_id
            job_id = queue.new_job(resource_id) if submit.duplicate else submit.job_id
            queue.transition(job_id, JobState.PROBING)
            # R5-01/R6-01：真实在场登记与生命周期守卫——普通导入的 job 此前
            # owner/lease 均为 NULL，文件与清单已写、原调用仍在 finish/收尾
            # 的窗口里，阅读懒恢复或**另一进程**的启动恢复会把它当已死残留
            # 抢先 completed，原调用随后 IllegalTransition。hold 把本进程身份
            # （host:pid）写进跨进程可见的行上；恢复侧以「同机进程存活优先、
            # 租约只兜底无法核验的 owner」判在场（见 _job_execution_live）。
            # hold 成功后的**整个真实调用生命周期**（普通返回与任意异常
            # 退出，含最终 COMPLETED 写入的数据库失败）由统一 try/finally
            # 做 owner 守卫释放——不手工枚举分支；os._exit 等进程级死亡
            # 不经过 finally，残留按死亡 PID 判据由恢复入口接管。
            archive = self.images
            owner_token = archive.import_owner()
            queue.hold(job_id, owner_token, lease_seconds=archive.HOLD_LEASE_SECONDS)
            try:
                capture_id = new_ulid()
                writer = CaptureWriter(self.root, resource_id, capture_id)

                def _abort_partial(category: str) -> None:
                    """REV02：部分写入现场处理——清理本 capture 目录（resource 级
                    manifest 与旧 capture 永不触碰——R1-02 重排后 manifest 发布在
                    catalog 提交之后，本闭包只服务提交前失败，旧 manifest 字节
                    天然保住）、任务转终态、统一异常类别。"""
                    shutil.rmtree(writer.capture_dir, ignore_errors=True)
                    with suppress(ValueError, sqlite3.Error):  # 状态机不可转时如实按类别返回
                        queue.transition(job_id, JobState.CANCELLED)
                    raise ImportFileError(category) from None

                try:
                    record = writer.write_artifact(
                        kind="image",
                        filename=f"{native_id}{suffix}",
                        data=data,
                        mime=meta.mime,
                        subdir="assets",
                    )
                except OSError:
                    _abort_partial("copy_failed")
                # Preserve the personal display name locally. Never turn it into body text.
                doc_result = markdown_to_blocks(f"# 图片\n\n![原图]({record.path})")
                captured_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
                manifest = {
                    "schema_version": 1,
                    "resource_id": resource_id,
                    "capture_id": capture_id,
                    "submitted_url": submitted_url,
                    "resolved_page_url": None,
                    "canonical_identity": {
                        "platform": "image",
                        "native_id": native_id,
                        "part_id": None,
                    },
                    "content_type": "image",
                    "access_state": "public",
                    "captured_at": captured_at,
                    "published_at": None,
                    "provenance": {
                        "adapter": "local_import",
                        "adapter_revision": "r14-t01",
                        "method": "image_import",
                    },
                    "coverage": {"mode": "image_content", "complete": True, "missing": []},
                    "permissions": self.engine.effective_permissions(None).to_json(),
                    "artifacts": [
                        {
                            "kind": record.kind,
                            "path": record.path,
                            "mime": record.mime,
                            "bytes": record.bytes,
                            "sha256": record.sha256,
                            "model_revision": None,
                            "prompt_version": None,
                        }
                    ],
                    "relations": [],
                    "images": [
                        {
                            "ordinal": 1,
                            "path": record.path,
                            "status": "saved",
                            "reason": None,
                            "format": meta.format,
                            "width": meta.width,
                            "height": meta.height,
                            "frames": meta.frames,
                        }
                    ],
                }
                # R1-02：受控顺序——先 catalog 登记（提交/失败恢复一体），manifest
                # 在**提交成功后**发布。此前顺序是先原子替换资源级 manifest 再登记，
                # 登记失败时新 capture 目录被清理而 manifest 仍指向它，留下悬空清单
                # （旧 manifest 字节已丢）。重排后登记失败路径根本不触碰 manifest；
                # 历史清单权威在 catalog（CaptureWriter 契约），manifest 是资源当前
                # 状态的尽力登记，发布晚于提交与其语义一致，也免去"失败恢复旧
                # manifest"在并发同资源导入下覆盖他人成功版本的竞态。
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute(
                        "INSERT INTO captures (capture_id, resource_id, submitted_url, "
                        "resolved_page_url, captured_at, access_state, adapter, "
                        "adapter_revision, coverage_mode, coverage_complete, missing, "
                        "published_at, dir) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            capture_id,
                            resource_id,
                            submitted_url,
                            None,
                            captured_at,
                            "public",
                            "local_import",
                            "r14-t01",
                            "image_content",
                            1,
                            "[]",
                            None,
                            f"objects/{resource_id}/captures/{capture_id}",
                        ),
                    )
                    conn.execute(
                        "INSERT INTO artifacts (artifact_id, capture_id, kind, path, "
                        "mime, bytes, sha256) VALUES (?,?,?,?,?,?,?)",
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
                        "UPDATE resources SET title=COALESCE(NULLIF(?, ''), title), "
                        "content_type='image' WHERE resource_id=?",
                        (title, resource_id),
                    )
                    conn.execute(
                        "UPDATE jobs SET capture_id=? WHERE job_id=?", (capture_id, job_id)
                    )
                    write_blocks(
                        conn, capture_id, doc_result.blocks, basis="extract-v1:image_import"
                    )
                    # index 任务登记与 catalog 写同事务（REV02：登记失败整体回滚，
                    # 不留已登记 capture 却无检索任务的部分写入现场）
                    index_capture_vector(conn, capture_id)
                    conn.commit()
                except Exception:
                    # REV02：登记失败不留部分写入现场——回滚、清本 capture 目录、
                    # 任务转终态后原样上抛（DB 层异常不伪装成导入类别）。
                    # R1-02：manifest 尚未发布，旧 manifest 字节与旧 capture/原图
                    # 原样保住，无悬空清单可留。
                    conn.rollback()
                    shutil.rmtree(writer.capture_dir, ignore_errors=True)
                    with suppress(ValueError, sqlite3.Error):
                        queue.transition(job_id, JobState.CANCELLED)
                    raise
                # ---- catalog 已提交：此后失败不再删除已登记资产 ----
                # R3-01：发布走统一原语（与三条本地恢复入口同一协议）——
                # 发布前最新校验 + write_manifest 原子覆盖 + 读盘核对，发现被
                # 较新者超越则按当下最新有界收敛：延迟的旧发布者（含恢复发布者）
                # 不最终覆盖新 capture，也不对已过期清单报成功；让位（not_latest）
                # 不算导入失败。全程不持 catalog 写事务、解码只发生在收敛重建
                # 步骤（无全局写锁）。清单责任最终在较新者或本地恢复路径
                # （重开/读侧/显式 retry）。
                outcome, write_error = archive.publish_latest(
                    conn, resource_id, capture_id, writer, manifest
                )
                if outcome == "published":
                    try:
                        writer.finish()
                    except OSError:
                        with suppress(ValueError, sqlite3.Error):
                            queue.transition(
                                job_id, JobState.RETRYABLE_FAILURE, error_category="internal_error"
                            )
                        raise ImportFileError("copy_failed") from None
                elif outcome == "not_latest":
                    pass  # 较新 capture 已/将发布清单；本 capture 照常收尾
                else:
                    # convergence_bounded / stale_write_unrecovered / write_failed：
                    # capture 已登记、文件已保存——保留现场，任务落可重试失败；
                    # manifest 缺失/停旧由本地恢复路径补发布（不重取原件、不
                    # 外发、不要求再导一次图）。R4-01：stale_write_unrecovered
                    # （写旧后收敛失败）绝不冒充普通 completed 成功。
                    with suppress(ValueError, sqlite3.Error):
                        queue.transition(
                            job_id, JobState.RETRYABLE_FAILURE, error_category="internal_error"
                        )
                    if write_error == "ManifestInvalid":
                        # 防御层（预检后理论不可达）：清单结构校验失败
                        raise ImportFileError("manifest_rejected") from None
                    raise ImportFileError("copy_failed") from None
                queue.transition(job_id, JobState.METADATA_SAVED)
                queue.transition(job_id, JobState.CONTENT_SAVED)
                queue.transition(job_id, JobState.COMPLETED)
                return CaptureUrlResult(
                    job_id=job_id,
                    resource_id=resource_id,
                    state=JobState.COMPLETED.value,
                    next_action=next_action_text(JobState.COMPLETED),
                    duplicate=submit.duplicate,
                    note=("来源链接仅作溯源记录，图片按内容去重归档" if source_url else None),
                )

            finally:
                # R6-01：owner 守卫清理（finally 统一出口）。释放失败如实
                # 记录（类名入日志），不掩盖原异常、不硬报成功。
                try:
                    queue.release(job_id, owner_token)
                except Exception as exc:  # noqa: BLE001 — 只记录类名，不吞原异常
                    log.warning(
                        "image import hold release failed (job_id=%s): %s",
                        job_id,
                        type(exc).__name__,
                    )

    def import_video_file(
        self,
        file_path: str | Path,
        url: str = "",
        *,
        note: str | None = None,
        platform: str | None = None,
        display_name: str | None = None,
    ) -> CaptureUrlResult:
        """视频/音频文件导入兜底（P2-WX-3）：视频号自动路线未获批时的手动路线。

        用户在客户端侧手动保存的文件拖入 → 登记身份 → 复制入 cache →
        停靠 awaiting_deep_read（D4：深读转写须授权，属 P2-A 管道——本方法
        零转写调用）。核心逻辑在 adapters/weixin_channels/import_file.py，
        本方法薄调（校验 → 身份（可选 weixin_channels 手动覆盖/内容哈希
        兜底）→ 幂等 submit + new_job（同 G2 模式）→ 推进
        probing → metadata_saved → awaiting_deep_read）。

        :param file_path: 本地视频或音频文件（支持格式见 import-video --help，
            非空且 ≤2GB；**复制非移动**，原文件不动）
        :param url: 内容对应的原始链接（定身份；资源幂等复用）
        :param note: 收藏理由，保存为个人笔记，并沿用为本地媒体的显示名
        :param platform: 平台覆盖（当前仅 weixin_channels）
        :raises ImportFileError: 文件不合法或复制失败
            （file_not_found/unsupported_format/empty_file/too_large/copy_failed）
        """
        path = Path(file_path).expanduser()
        reason = validate_media_file(path)
        if reason is not None:
            raise ImportFileError(reason)
        raw_url = (url or "").strip()
        if raw_url:
            identity, hash_fallback = resolve_import_identity(
                raw_url, platform=platform, content_sha256_fn=lambda: sha256_file(path)
            )
        else:
            digest = sha256_file(path)
            synthetic = f"local-file:{digest}"
            identity = UrlIdentity(
                submitted_url=synthetic,
                resolved_page_url=None,
                identity=CanonicalIdentity(platform or "web", synthetic, None),
            )
            hash_fallback = True
        with self.session() as (conn, queue):
            submit = queue.submit(identity, note=note)
            persist_capture_note(conn, submit.resource_id, note)
            resource_id = submit.resource_id
            # 显式导入是用户动作：duplicate 也要新 job 可推进（同 G2 模式）
            job_id = queue.new_job(resource_id) if submit.duplicate else submit.job_id
            queue.transition(job_id, JobState.PROBING)
            try:
                register_media_import(
                    conn,
                    job_id,
                    library_root=self.root,
                    file_path=path,
                    identity=identity,
                    # 保留媒体导入时的自定义显示名。原文与问答通过 SOURCE_TITLE_SQL 隔离备注。
                    title=(note or "").strip() or display_name or path.stem,
                    permissions=self.engine.effective_permissions(None).to_json(),
                )
            except OSError:
                # 复制/落盘失败：如实取消本次 job（资源登记保留，可重导入）
                queue.transition(job_id, JobState.CANCELLED)
                raise ImportFileError("copy_failed") from None
            queue.transition(job_id, JobState.METADATA_SAVED)
            # D4：无字幕视频默认停授权门，不走 completed（深读待 P2-A）
            final = queue.transition(job_id, JobState.AWAITING_DEEP_READ)
            return CaptureUrlResult(
                job_id=job_id,
                resource_id=resource_id,
                state=final.state.value,
                next_action=next_action_text(JobState.AWAITING_DEEP_READ),
                duplicate=submit.duplicate,
                note=(
                    "身份为内容哈希兜底：URL 提不出路径段，native_id 取文件内容 sha256 前 16 位"
                    if hash_fallback
                    else None
                ),
            )
