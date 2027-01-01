"""Publish and recover image manifests from the catalog without network access."""

from __future__ import annotations

import hashlib
import json
import os
import socket
import sqlite3
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from siftark.jobs import JobQueue, JobState
from siftark.objects.writer import CaptureWriter
from siftark.policy import PolicyEngine
from siftark.service.actions import ActionResult
from siftark.service.capture_select import latest_capture_id


def _capture_job(conn: sqlite3.Connection, capture_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT job_id, state, owner, lease_expires_at FROM jobs "
        "WHERE capture_id=? AND kind='capture' ORDER BY created_at DESC, job_id DESC LIMIT 1",
        (capture_id,),
    ).fetchone()


@dataclass(frozen=True, slots=True)
class ImageArchive:
    """One local image archive, shared by import, startup recovery, retry and diagnosis."""

    root: Path
    engine: PolicyEngine
    max_bytes: int

    # ------------------------------------------- R2-02 manifest 顺序与本地恢复

    # R3-01：乐观收敛发布的重试上限（有界——不给活锁/无限重试留口子）
    _MANIFEST_PUBLISH_MAX_ATTEMPTS = 3

    def publish_latest(
        self,
        conn: sqlite3.Connection,
        resource_id: str,
        capture_id: str,
        writer: CaptureWriter,
        manifest: Mapping[str, Any],
    ) -> tuple[str, str | None]:
        """统一最新清单发布原语（R3-01；普通导入与三条恢复入口共用）。

        乐观收敛协议：发布前校验本 capture 仍是最新 → write_manifest
        原子覆盖 → **读盘核对**（盘上清单描述的仍是本 capture 且 catalog
        仍最新）→ 不成立则按**当下最新** capture 重建重发，有界
        （默认 3 轮，超出按可恢复失败如实返回）。
        所有发布者共用时：延迟的旧发布者（无论导入还是恢复）写完旧清单
        会在自己的读盘核对发现已被超越，随即收敛到最新——旧者不最终覆盖
        新 capture，也不对已过期清单报 published；较新者先完成的发布可能
        被旧者瞬间盖回，但旧者的核对必然发现并重写（崩溃残留由启动/读侧/
        retry 恢复入口收敛）。全程不持 catalog 写事务、不做发布间等待，
        解码/大图读取只发生在重建步骤（锁外语义，无全局写锁）。

        :return: (outcome, error)；outcome ∈ published / not_latest /
            stale_write_unrecovered / convergence_bounded / write_failed，
            write_failed 时 error 为异常类名（调用方如实分类，不吞错）。
            R4-01：not_latest 只表示「未写任何清单便让位」；一旦本轮已把
            旧清单写上盘、后续无法收敛到最新（重建材料不可得/反复被超越
            到上限/资源行异常），返回 stale_write_unrecovered——调用方不得
            将其当普通成功，须落明确失败或持久待恢复。
        """
        current_cid = capture_id
        current_writer = writer
        current_manifest = manifest
        wrote_any = False
        for _ in range(self._MANIFEST_PUBLISH_MAX_ATTEMPTS):
            if latest_capture_id(conn, resource_id) != current_cid:
                # 未写过任何清单 → 干净让位；写过（后续轮次被再次超越）→
                # 盘面已停旧且无法收敛，不是让位
                return ("not_latest", None) if not wrote_any else ("stale_write_unrecovered", None)  # noqa: E501
            try:
                current_writer.write_manifest(dict(current_manifest))
            except Exception as exc:  # noqa: BLE001 — 类名如实返回，由调用方定处置
                return ("write_failed", type(exc).__name__)
            wrote_any = True
            disk = self._read_existing_image_manifest(resource_id)
            if (
                disk is not None
                and disk.get("capture_id") == current_cid
                and latest_capture_id(conn, resource_id) == current_cid
            ):
                return ("published", None)
            # 盘面已被他人覆盖（较新者先发布、本发布者写后被判旧）或本
            # capture 已被超越 → 按当下最新收敛（有界）
            latest_id = latest_capture_id(conn, resource_id)
            if latest_id is None:
                return ("stale_write_unrecovered", None)
            if latest_id == current_cid:
                continue  # 盘面读取瞬时空/抖动：原地重试（有界）
            rebuilt = self._rebuild_image_manifest(conn, resource_id, latest_id)
            if rebuilt is None:
                # 已把旧清单写上盘、代发最新又无材料：如实报告「写旧后
                # 收敛失败」，不是干净让位——调用方按失败/待恢复处理
                return ("stale_write_unrecovered", None)
            current_cid = latest_id
            current_writer = CaptureWriter(self.root, resource_id, current_cid)
            current_manifest = rebuilt
        return ("convergence_bounded", None)

    @staticmethod
    def _safe_registered_artifact_path(
        library_root: Path, resource_id: str, capture_id: str, rel_path: str
    ) -> Path | None:
        """登记路径 → 读前安全绝对路径（R3-02；读取 manifest/原件前调用）。"""
        from siftark.service.image_admission import safe_registered_artifact_path

        return safe_registered_artifact_path(library_root, resource_id, capture_id, rel_path)

    def _read_existing_image_manifest(self, resource_id: str) -> dict[str, Any] | None:
        """安全读取资源级 manifest 现值（R3-02/R3-03）。

        读前拒绝链组件；最终文件是软链、读不动、非法 JSON 或顶层不是
        对象（如 ``[]``）一律返回 None——按「不可信现值」处理，交由重建
        路径决定后续，不让畸形形态把异常抛进启动流程。
        """
        from siftark.objects.layout import (
            UnsafePathError,
            reject_symlinked_ancestors,
        )

        manifest_path = self.root / "objects" / resource_id / "manifest.json"
        try:
            reject_symlinked_ancestors(self.root, manifest_path)
            if manifest_path.is_symlink():
                return None
            current = json.loads(manifest_path.read_text("utf-8"))
        except (OSError, ValueError, UnsafePathError):
            return None
        return current if isinstance(current, dict) else None

    def repair_image_manifest(
        self, conn: sqlite3.Connection, resource_id: str
    ) -> dict[str, str | None]:
        """本地收敛该图片资源的清单与收尾状态（R2-02/R3-01/R3-04；纯本地、幂等）。

        适用状态：资源最新 capture 已登记，但资源级 manifest 缺失/停旧/
        形态损坏（发布失败、旧者覆盖竞态、finish 失败的残留），或清单虽
        最新但获取 job 因**本地收尾失败**停在 retryable_failure。从 catalog
        行 + 已保存资产本地重建并经统一原语发布（发布前最新校验+
        读盘核对+被超越时有界收敛）；
        清单已最新时先做完整性核对，通过才把 job 收至 completed——
        capture_id 相同不等于收尾完成（R3-04）。不重取原件、不外发、不
        要求再导一次图、不走不支持的远程抓取。任一必要材料缺失/不一致
        → 如实 skipped+reason（不伪装成功）。
        """
        from siftark.objects.writer import CaptureWriter

        out: dict[str, str | None] = {
            "resource_id": resource_id,
            "capture_id": None,
            "action": "skipped",
            "reason": None,
            "manifest_path": None,
        }
        capture_id = latest_capture_id(conn, resource_id)
        if capture_id is None:
            out["reason"] = "no_capture"
            return out
        out["capture_id"] = capture_id
        manifest_path = self.root / "objects" / resource_id / "manifest.json"
        out["manifest_path"] = str(manifest_path)
        current = self._read_existing_image_manifest(resource_id)
        if current is not None and current.get("capture_id") == capture_id:
            # R3-04/R4-02：清单 capture_id 一致 ≠ 收尾完成——发布成功后
            # finish/收尾失败（retryable_failure）、进程中断（probing 无
            # owner）、最终写失败半推进（content_saved）都留下「清单最新 +
            # job 未完成」的现场。只有完整性核对通过且 DB 真实到达
            # completed 才 finalized；缺件/原件变化/推进失败保持失败。
            job_sql = "SELECT job_id, state FROM jobs WHERE capture_id=? AND kind=? ORDER BY created_at DESC, job_id DESC LIMIT 1"  # noqa: E501
            job = conn.execute(job_sql, (capture_id, "capture")).fetchone()
            if job is not None and job["state"] in self._LOCAL_FINALIZE_STATES:
                intact, why = self._image_capture_intact(conn, resource_id, capture_id)
                if not intact:
                    out["reason"] = why
                    return out  # 清单留着（确属最新），失败如实保留可再触发
                ok, adv_why = self._advance_recovered_image_job(conn, capture_id)
                if not ok:
                    # R4-02：推进失败（DB 写失败/活 owner/事务占用）不吞——
                    # 不宣称 finalized，原因如实可再触发
                    out["reason"] = f"finalize_failed:{adv_why}"
                    return out
                out["action"] = "finalized"
                return out
            out["action"] = "already_consistent"
            return out
        # R3-01：重建（含解码，不持任何全局写锁）→ 统一原语发布（发布前
        # 最新校验+读盘核对+被超越时有界收敛，全部收敛逻辑在原语内）。
        manifest = self._rebuild_image_manifest(conn, resource_id, capture_id)
        if manifest is None:
            out["reason"] = "rebuild_unavailable"
            return out
        writer = CaptureWriter(self.root, resource_id, capture_id)
        outcome, write_error = self.publish_latest(conn, resource_id, capture_id, writer, manifest)
        if outcome == "published":
            # 原语可能已代较新 capture 收敛——收尾以**盘面实际描述**的
            # capture 为准（R3-04/R4-02：完整性核对 + 推进结果都消费）
            disk = self._read_existing_image_manifest(resource_id)
            final_cid = (disk or {}).get("capture_id") or capture_id
            out["capture_id"] = final_cid
            job = _capture_job(conn, final_cid)
            if job is not None and job["state"] in self._LOCAL_FINALIZE_STATES:
                intact, why = self._image_capture_intact(conn, resource_id, final_cid)
                if not intact:
                    out["reason"] = why
                    return out
                ok, adv_why = self._advance_recovered_image_job(conn, final_cid)
                if not ok:
                    # 清单已发布但任务收尾未完成：action 保持 published，
                    # reason 如实携带收尾失败——调用方不得据此报全部完成
                    out["action"] = "published"
                    out["reason"] = f"finalize_failed:{adv_why}"
                    return out
            out["action"] = "published"
            out["reason"] = None
            return out
        if outcome == "not_latest":
            # 原语已按当下最新有界收敛仍让位（无法代发较新清单等）：
            # 如实 skipped——清单责任在较新者或后续恢复入口，不伪装成功
            out["reason"] = "not_latest"
            return out
        out["reason"] = write_error or outcome
        return out

    def _image_capture_intact(
        self, conn: sqlite3.Connection, resource_id: str, capture_id: str
    ) -> tuple[bool, str]:
        """完整性核对（R3-04）：本 capture 全部登记资产盘上仍在且字节一致。

        只做有界读取+哈希（不解码）；路径先经 R3-02 读前纪律。任一资产
        缺失/大小不符/哈希不一致 → (False, 原因)。核对通过才允许把失败
        job 收至 completed——「不能按 capture_id 对任意失败任务报完成」。
        """
        from siftark.media.image_verify import read_limited

        art_sql = "SELECT kind, path, bytes, sha256 FROM artifacts WHERE capture_id=? ORDER BY created_at, artifact_id"  # noqa: E501
        rows = conn.execute(art_sql, (capture_id,)).fetchall()
        if not rows:
            return (False, "integrity_no_artifacts")
        for row in rows:
            abs_path = self._safe_registered_artifact_path(
                self.root, resource_id, capture_id, row["path"]
            )
            if abs_path is None:
                return (False, "integrity_unsafe_path")
            try:
                if abs_path.stat().st_size != row["bytes"]:
                    return (False, "integrity_size_mismatch")
                data = read_limited(abs_path, self.max_bytes)
            except OSError:
                return (False, "integrity_read_failed")
            if len(data) != row["bytes"] or hashlib.sha256(data).hexdigest() != row["sha256"]:
                return (False, "integrity_hash_mismatch")
        return (True, "")

    # R4-02：本地收尾闭包覆盖的已复现状态（其余状态不在本地收尾范围）
    _LOCAL_FINALIZE_STATES = ("retryable_failure", "probing", "content_saved")

    # R5-01：真实在场执行的跨进程判据。owner 编码 host:pid——同机可核验
    # 进程存活（死亡即接管，不等租约）；租约只作无法核验形态的兜底。
    # R6-01 审查核准的准确语义（与代码一致，旧检查点表述以本段为准）：
    # 同机可解析 PID **存活优先**——即使租约已过期仍在场；同机进程已死
    # ——即使租约未到期也立即可接管；900 秒租约只兜底**无法核验**的
    # owner（未知/异机：有租约按是否到期，无租约保守在场）。
    _IMPORT_OWNER_PREFIX = "clip-image-import@"
    HOLD_LEASE_SECONDS = 900.0

    @staticmethod
    def import_owner() -> str:
        """在场执行身份（host:pid，跨进程可核验）。"""
        return f"{ImageArchive._IMPORT_OWNER_PREFIX}{socket.gethostname()}:{os.getpid()}"

    @staticmethod
    def _holder_process_alive(owner: str | None) -> bool | None:
        """owner → 持有进程是否存活；None = 无法核验（非本格式/异机/信号歧义）。

        只对同机、可解析出 pid 的本格式 owner 做核验（os.kill 0 探测），
        不猜测其他 owner 形态的生死。
        """
        if not owner or not owner.startswith(ImageArchive._IMPORT_OWNER_PREFIX):
            return None
        body = owner[len(ImageArchive._IMPORT_OWNER_PREFIX) :]
        host, _, pid_text = body.rpartition(":")
        if not host or not pid_text.isdigit():
            return None
        if host != socket.gethostname():
            return None  # 异机持有者：本机无法核验进程生死
        try:
            os.kill(int(pid_text), 0)
        except ProcessLookupError:
            return False  # 同机且进程已死（真实 exit73 现场等）
        except PermissionError:
            return True  # 存在但非本用户——按存活保守处理
        except OSError:
            return None
        return True

    @classmethod
    def _job_execution_live(cls, owner: str | None, lease_expires_at: str | None) -> bool:
        """job 是否有在场执行——本地收尾/接管让路（R5-01 跨进程语义）。

        判据优先级：同机可核验的持有进程**存活即在场**（不等租约——真实
        导入哪怕finish窗口再长也不被抢；进程死亡即不在场——真实 exit73
        现场立即可接管）。无法核验的 owner（手工/异机/未知格式）沿用租约
        兜底：租约未过期视为在场，仅有 owner 也保守视为在场。
        """
        alive = cls._holder_process_alive(owner)
        if alive is not None:
            return alive
        if lease_expires_at:
            now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%fZ")
            return lease_expires_at > now_iso  # 有租约按租约（过期可接管，有界）
        return bool(owner)  # 无租约的未知 owner：保守在场（不猜测生死）

    def image_availability(
        self, conn: sqlite3.Connection, resource_id: str, capture_id: str | None = None
    ) -> str:
        """当前图片可用性诊断（R4-03；只做存在性检查，不产生新读取面）。

        返回：ok（正常）/ missing_original（选定 capture 的登记图本体缺件
        或路径不安全）/ recovery_incomplete（图本体在、资源级清单缺失或
        未描述最新 capture——本地恢复未完成）/ no_capture / no_image_artifacts。
        供读侧在绿色 ready 之外给出准确的局部缺件提示；不改历史 job、
        不触发下载或原件改写。
        """
        latest_id = latest_capture_id(conn, resource_id)
        if latest_id is None:
            return "no_capture"
        cid = capture_id or latest_id
        art_sql = "SELECT path FROM artifacts WHERE capture_id=? AND kind='image' ORDER BY created_at, artifact_id"  # noqa: E501
        rows = conn.execute(art_sql, (cid,)).fetchall()
        if not rows:
            return "no_image_artifacts"
        for row in rows:
            path = self._safe_registered_artifact_path(self.root, resource_id, cid, row["path"])
            if path is None or not path.is_file():
                return "missing_original"
        if cid == latest_id:
            current = self._read_existing_image_manifest(resource_id)
            if current is None or current.get("capture_id") != cid:
                return "recovery_incomplete"
        return "ok"

    def _advance_recovered_image_job(
        self, conn: sqlite3.Connection, capture_id: str
    ) -> tuple[bool, str]:
        """本地收尾：把三种已复现状态的获取 job 推进到 completed（R4-02）。

        覆盖状态（有限矩阵，不扩展）：
        - retryable_failure（发布/收尾失败残留，既有路径）；
        - probing（真进程在 write_manifest 后、最终转移前退出——仅当**无
          活 owner/租约**时收尾，在场执行受保护）；
        - content_saved（最终 completed 写入失败的半推进）。

        每次真实转移，不吞错：任一转移异常 → (False, 异常类名) 如实上抛
        给调用方；全部转移后**回读 DB 确认**终态确为 completed 才返回成功
        （R4-02：DB 真实到达目标终态才可说 finalized）。不重导、不远程抓取。
        """
        from siftark.jobs.queue import JobQueue

        job = _capture_job(conn, capture_id)
        if job is None:
            return (False, "no_job")
        state = job["state"]
        if state == JobState.COMPLETED.value:
            return (True, "already_completed")
        if state not in self._LOCAL_FINALIZE_STATES:
            return (False, f"unsupported_state:{state}")
        if self._job_execution_live(job["owner"], job["lease_expires_at"]):
            return (False, "owner_active")  # 保护活 owner/租约/在场执行
        if conn.in_transaction:
            return (False, "transaction_active")  # 防御：不吞并他人在途事务
        chain = {
            "retryable_failure": (
                JobState.QUEUED,
                JobState.PROBING,
                JobState.METADATA_SAVED,
                JobState.CONTENT_SAVED,
                JobState.COMPLETED,
            ),
            "probing": (
                JobState.METADATA_SAVED,
                JobState.CONTENT_SAVED,
                JobState.COMPLETED,
            ),
            "content_saved": (JobState.COMPLETED,),
        }[state]
        queue = JobQueue(conn, self.engine)
        try:
            for target in chain:
                queue.transition(job["job_id"], target)
        except Exception as exc:  # noqa: BLE001 — 类名如实上抛，绝不吞掉推进失败
            return (False, type(exc).__name__)
        verify = conn.execute("SELECT state FROM jobs WHERE job_id=?", (job["job_id"],)).fetchone()  # noqa: E501
        if verify is None or verify["state"] != JobState.COMPLETED.value:
            return (False, "state_mismatch")
        # R5-01：接管收尾后清残留的死亡持有者字段（终态守卫内清，永不
        # 抹掉仍在执行者的登记）——completed 行不应再显示被谁持有
        with suppress(ValueError, sqlite3.Error):
            queue.clear_holder(job["job_id"])
        return (True, "")

    def _rebuild_image_manifest(
        self, conn: sqlite3.Connection, resource_id: str, capture_id: str
    ) -> dict[str, Any] | None:
        """从 catalog 行 + 已保存资产重建 image manifest（无原始上下文）。

        字段来源逐项对应 import_image_file 的写入面：captures/resources/
        artifacts 行 + capture job 的权限快照原串；images[] 的几何元数据由
        已保存原件本地重验证（read_limited 有界读 + verify_image，同一张图
        字节相同结果相同）得到。任一必要材料缺失/不一致 → None（宁缺勿造）。
        """
        from siftark.media.image_verify import (
            ImageVerifyError,
            read_limited,
            verify_image,
        )

        cap_sql = "SELECT submitted_url, resolved_page_url, captured_at, access_state, adapter, adapter_revision, coverage_mode, coverage_complete, missing, published_at FROM captures WHERE capture_id=?"  # noqa: E501
        cap = conn.execute(cap_sql, (capture_id,)).fetchone()
        if cap is None:
            return None
        res_sql = "SELECT platform, native_id, part_id FROM resources WHERE resource_id=?"
        res = conn.execute(res_sql, (resource_id,)).fetchone()
        if res is None:
            return None
        art_sql = "SELECT kind, path, mime, bytes, sha256 FROM artifacts WHERE capture_id=? ORDER BY created_at, artifact_id"  # noqa: E501
        art_rows = conn.execute(art_sql, (capture_id,)).fetchall()
        if not art_rows:
            return None
        job_sql = "SELECT permissions FROM jobs WHERE capture_id=? AND kind='capture' ORDER BY created_at DESC, job_id DESC LIMIT 1"  # noqa: E501
        job = conn.execute(job_sql, (capture_id,)).fetchone()
        permissions_json = (
            job["permissions"]
            if job is not None
            else json.dumps(self.engine.effective_permissions(None).to_json())
        )
        images: list[dict[str, Any]] = []
        artifacts: list[dict[str, Any]] = []
        if cap["adapter"] == "x_vault":
            art_rows.sort(key=lambda f: f["path"])
        for row in art_rows:
            artifacts.append(
                {
                    "kind": row["kind"],
                    "path": row["path"],
                    "mime": row["mime"],
                    "bytes": row["bytes"],
                    "sha256": row["sha256"],
                    "model_revision": None,
                    "prompt_version": None,
                }
            )
            if row["kind"] == "image":
                # R3-02：读前纪律（词法归属+全组件拒链+终件非软链）先于
                # stat/有限读取/解码——恢复路径不得先读后拒。任何不满足
                # 直接放弃重建（宁缺勿造），不产生越界读取。
                abs_path = self._safe_registered_artifact_path(
                    self.root, resource_id, capture_id, row["path"]
                )
                if abs_path is None:
                    return None
                try:
                    if abs_path.stat().st_size > self.max_bytes:
                        return None
                    data = read_limited(abs_path, self.max_bytes)
                    meta = verify_image(data, abs_path.suffix.lower())
                except (OSError, ImageVerifyError):
                    return None
                images.append(
                    {
                        "ordinal": len(images) + 1,
                        "path": row["path"],
                        "status": "saved",
                        "reason": None,
                        "format": meta.format,
                        "width": meta.width,
                        "height": meta.height,
                        "frames": meta.frames,
                    }
                )
        article = cap["adapter"] in ("x_vault", "browser_x")
        if article:
            required = (
                {"source_text", "x_provenance"}
                if cap["adapter"] == "x_vault"
                else {"source_text", "x_snapshot"}
            )
            if not required <= {a["kind"] for a in artifacts}:
                return None
            permissions_json = '{"asr":false,"vision":false,"cloud_processing":false}'
        if not images and not article:
            return None  # 图片资源无 image 资产：不是本恢复路径的形态
        try:
            missing_list = json.loads(cap["missing"] or "[]")
        except ValueError:
            missing_list = []
        method = "image_import"
        if cap["adapter"] == "x_vault":
            method = "offline_archive"
        elif cap["adapter"] == "browser_x":
            from siftark.service.image_admission import safe_registered_artifact_path

            method = "bookmark_rich"
            snap_row = next((a for a in artifacts if a["kind"] == "x_snapshot"), None)
            snap_path = (
                safe_registered_artifact_path(
                    self.root,
                    resource_id,
                    capture_id,
                    snap_row["path"],
                    require_capture_subtree=True,
                )
                if snap_row
                else None
            )
            if snap_path is not None:
                try:
                    snap_data = json.loads(snap_path.read_text("utf-8"))
                    if isinstance(snap_data, dict) and snap_data.get("mode") in (
                        "bookmark_rich",
                        "post_rich",
                    ):
                        method = snap_data["mode"]
                except (OSError, ValueError):
                    pass
        return {
            "schema_version": 1,
            "resource_id": resource_id,
            "capture_id": capture_id,
            "submitted_url": cap["submitted_url"],
            "resolved_page_url": cap["resolved_page_url"],
            "canonical_identity": {
                "platform": res["platform"],
                "native_id": res["native_id"],
                "part_id": res["part_id"],
            },
            "content_type": "article" if article else "image",
            "access_state": cap["access_state"],
            "captured_at": cap["captured_at"],
            "published_at": cap["published_at"],
            "provenance": {
                "adapter": cap["adapter"],
                "adapter_revision": cap["adapter_revision"],
                "method": method,
            },
            "coverage": {
                "mode": cap["coverage_mode"],
                "complete": bool(cap["coverage_complete"]),
                "missing": missing_list,
            },
            "permissions": json.loads(permissions_json),
            "artifacts": artifacts,
            "relations": [],
            "images": images,
        }

    def retry(self, conn: sqlite3.Connection, queue: JobQueue, resource_id: str) -> ActionResult:
        """图片资源的显式 retry：本地补发布清单（不远程抓取）。

        补发布由 repair_image_manifest 完成（含把发布失败残留的
        retryable_failure job 推进到 completed）。manifest 已一致 → noop；
        无 capture/重建失败 → rejected（不伪装成功）。
        """
        from siftark.service.actions import ActionStatus, _result

        result = self.repair_image_manifest(conn, resource_id)
        if result["action"] == "already_consistent":
            return _result(
                ActionStatus.NOOP,
                message="资源清单已是最新，无需恢复。",
                next_action="已入库，可 search/read",
                resource_id=resource_id,
                capture_id=result["capture_id"],
            )
        if result["action"] == "finalized":
            # R3-04/R4-02：清单本已最新、本地收尾完成——finalized 只在完整
            # 性核对通过且 DB 回读确认 completed 后产生
            return _result(
                ActionStatus.ACCEPTED,
                message="清单已是最新；本地收尾核对通过，获取任务已收至完成。",
                next_action="已入库，可 search/read",
                resource_id=resource_id,
                capture_id=result["capture_id"],
            )
        if result["action"] == "published" and result["reason"]:
            # R4-02：清单已发布但任务收尾未完成（推进失败/活 owner 等）——
            # 不宣称全部完成，如实 rejected 可再触发
            return _result(
                ActionStatus.REJECTED,
                message=f"资源清单已发布，但本地收尾未完成（{result['reason']}）。",
                next_action="资产仍在库中；稍后重开或重试本操作会再次尝试本地收尾",
                resource_id=resource_id,
                capture_id=result["capture_id"],
            )
        if result["action"] != "published":
            return _result(
                ActionStatus.REJECTED,
                message=f"本地清单恢复未完成（{result['reason']}）。",
                next_action="资产仍在库中；稍后重开或重试本操作会再次尝试本地恢复",
                resource_id=resource_id,
                capture_id=result["capture_id"],
            )
        job = _capture_job(conn, result["capture_id"])
        return _result(
            ActionStatus.ACCEPTED,
            message="已从已保存资产本地补发布资源清单，无需重新获取。",
            next_action="已入库，可 search/read",
            resource_id=resource_id,
            capture_id=result["capture_id"],
            job_id=job["job_id"] if job is not None else None,
            job_state=JobState(job["state"]) if job is not None else None,
        )
