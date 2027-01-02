"""Capture and import receipts shared by desktop and HTTP callers."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pydantic import BaseModel

from siftark.contracts.import_formats import IMPORT_SUFFIXES
from siftark.i18n import tr
from siftark.identity import IdentityError
from siftark.service import ClipService
from siftark.service.results import ImportFileError


class CaptureIn(BaseModel):
    # 不设 min_length：空串要落到 capture_payload 走 400 中文文案（422 只兜底
    # 缺字段/类型错这类请求格式问题）
    url: str
    note: str | None = None
    # R02-T14：显式「保存为网站入口」（不抓取；与普通文章采集分开）
    as_site: bool = False
    title: str | None = None
    # R03-T18：保存意图（site_entry|page|report；缺省 auto=按类型推荐）。
    # file_register 不收——文件直链由管道按 content_type 自动登记（铁律 2）
    intent: str | None = None


def capture_payload(service: ClipService, body: CaptureIn) -> tuple[int, dict[str, Any]]:
    """同步执行（抓取秒级）；返回 (http_status, payload)。"""
    url = body.url.strip()
    intent = (body.intent or "").strip() or None
    if intent is not None and intent not in ("auto", "site_entry", "page", "report"):
        return 400, {
            "error": {
                "category": "bad_intent",
                "message": tr(
                    "保存意图只支持 site_entry/page/report（文件直链自动按文件登记）",
                    "Save intent must be site_entry, page, or report "
                    "(direct file links register automatically).",
                ),
                "next_action": tr("重新选择保存意图", "Choose a valid save intent."),
            }
        }
    if not url:
        return 400, {
            "error": {
                "category": "bad_url",
                "message": tr("URL 不能为空", "URL cannot be empty."),
                "next_action": tr("粘贴链接后重试", "Paste a link and try again."),
            }
        }
    if body.as_site or intent == "site_entry":
        # 网站入口：登记 metadata_only（标题/URL/说明/标签），不抓站点
        try:
            saved = service.save_site(url, title=body.title or None, note=body.note or None)
        except IdentityError as exc:
            return 400, {
                "error": {
                    "category": "bad_url",
                    "message": tr(f"无法识别链接：{exc}", f"Unrecognized link: {exc}"),
                    "next_action": tr("检查链接是否完整", "Check that the URL is complete."),
                }
            }
        return 200, {
            "resource_id": saved.resource_id,
            "capture_id": saved.capture_id,
            "content_type": "site",
            "save_intent": "site_entry",
            "reused": saved.reused,
            "state": "completed",
            "next_action": tr(
                "网站入口已登记（可在收藏页整理；不会自动抓取站点）",
                "Site entry saved (the site will not be crawled automatically).",
            ),
        }
    try:
        # R03-T18：report=时点报告意图（落 save_intent；快照版本在资料卡
        # 明示，刷新走显式 refetch）；其余按普通页收藏
        result = service.capture_url(
            url, note=body.note or None, requested_level="report" if intent == "report" else None
        )
    except IdentityError as exc:
        return 400, {
            "error": {
                "category": "bad_url",
                "message": tr(f"无法识别链接：{exc}", f"Unrecognized link: {exc}"),
                "next_action": tr(
                    "检查链接是否完整（支持短链与分享文案）",
                    "Check that the URL is complete.",
                ),
            }
        }
    payload: dict[str, Any] = {
        "job_id": result.job_id,
        "resource_id": result.resource_id,
        "capture_id": _resolve_capture_id(service, result.job_id),
        "state": result.state,
        "next_action": result.next_action,
        "duplicate": result.duplicate,
    }
    if intent == "report":
        # 意图回执只报显式选择；普通提交的最终意图由读侧按 content_type
        # 推断（文件直链 probing 后才定型，此处不预判）
        payload["save_intent"] = "report"
        payload["next_action"] = tr(
            "已按时点报告收藏：快照版本在资料卡查看，刷新快照用「重新获取」",
            "Saved as a point-in-time report snapshot. Use Refetch to capture a newer snapshot.",
        )
    return 200, payload


def _import_error_action(reason: str) -> str:
    return {
        "file_not_found": tr(
            "确认文件还在原位置后重试", "Verify the file still exists and try again."
        ),
        "unsupported_format": tr(
            f"文件类型不支持：文章支持 {'/'.join(IMPORT_SUFFIXES['file'])}，"
            f"媒体支持 {'/'.join(IMPORT_SUFFIXES['video'])}，"
            f"图片支持 {'/'.join(IMPORT_SUFFIXES['image'])}",
            f"Unsupported file type. Documents: {'/'.join(IMPORT_SUFFIXES['file'])}; "
            f"Media: {'/'.join(IMPORT_SUFFIXES['video'])}; "
            f"Images: {'/'.join(IMPORT_SUFFIXES['image'])}.",
        ),
        "empty_file": tr(
            "文件是空的，不入库（禁占位空文件）", "File is empty and cannot be imported."
        ),
        "too_large": tr(
            "文件超过大小上限（文章/图片 20MB / 媒体 2GB）",
            "File exceeds size limit (20 MB for documents/images, 2 GB for media).",
        ),
        "copy_failed": tr(
            "复制入库失败（磁盘空间或权限），请检查后重试",
            "Failed to copy file into the library. Check disk space and permissions.",
        ),
        "decode_failed": tr(
            "图片无法完整解码（截断、损坏、伪格式或解码超限），未入库",
            "Image could not be decoded cleanly (corrupted, truncated, or unsupported) "
            "and was not imported.",
        ),
        "animated_image": tr(
            "动图首版不支持独立收藏（仅接受静态图片，单帧 GIF/WebP 可以）",
            "Animated images are not supported as standalone imports (static images only).",
        ),
        "dimensions_exceeded": tr(
            "图片尺寸超上限（宽高各 ≤12000px、总像素 ≤4800 万），未入库",
            "Image dimensions exceed limits (max 12,000 px per side, 48M pixels total).",
        ),
        "invalid_source_url": tr(
            "来源链接必须是带域名的 http(s) 网址且不带敏感查询参数"
            "（token=/password= 等），或留空按图片内容去重",
            "Source URL must be a valid http(s) URL without sensitive query parameters, "
            "or left blank.",
        ),
        "manifest_rejected": tr(
            "图片登记清单未通过合规校验，已取消并清理未入库文件；请检查来源链接后重试",
            "Image manifest failed validation and was discarded. "
            "Check the source URL and try again.",
        ),
    }.get(reason, tr("请检查文件后重试", "Check the file and try again."))


def _resolve_capture_id(service: ClipService, job_id: str | None) -> str | None:
    if not job_id:
        return None
    with service.catalog_connection() as conn:
        row = conn.execute("SELECT capture_id FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        return row["capture_id"] if row is not None and row["capture_id"] else None


def _import_error(exc: ImportFileError) -> tuple[int, dict]:
    reason = exc.reason
    return 422, {
        "error": {
            "category": reason,
            "message": tr(f"导入失败：{reason}", f"Import failed: {reason}"),
            "next_action": _import_error_action(reason),
        }
    }


def import_file_payload(
    service: ClipService, path: Path, url: str, note: str | None, display_name: str | None = None
):
    """文章文件导入（multipart 暂存或桌面壳绝对路径共用）；返回 (status, payload)。"""
    try:
        result = service.import_manual_file(path, url, note=note, display_name=display_name)
    except ImportFileError as exc:
        return _import_error(exc)
    except IdentityError as exc:
        return 400, {
            "error": {
                "category": "bad_url",
                "message": tr(f"无法识别来源链接：{exc}", f"Unrecognized source URL: {exc}"),
                "next_action": tr(
                    "粘贴该内容的原始链接（定身份用）",
                    "Paste the original URL for this content.",
                ),
            }
        }
    return 200, {
        "job_id": result.job_id,
        "resource_id": result.resource_id,
        "state": result.state,
        "next_action": result.next_action,
        "duplicate": result.duplicate,
    }


def import_image_payload(
    service: ClipService,
    path: Path,
    source_url: str | None,
    note: str | None,
    display_name: str | None = None,
):
    """独立图片导入（multipart 暂存或桌面壳绝对路径共用）；返回 (status, payload)。

    图片身份按内容哈希独立命名空间；来源 URL 可空（仅溯源，不参与去重键）。
    """
    try:
        result = service.import_image_file(
            path, source_url=source_url, note=note, display_name=display_name
        )
    except ImportFileError as exc:
        return _import_error(exc)
    return 200, {
        "job_id": result.job_id,
        "resource_id": result.resource_id,
        "capture_id": _resolve_capture_id(service, result.job_id),
        "state": result.state,
        "next_action": result.next_action,
        "duplicate": result.duplicate,
        "note": result.note,
    }


def import_video_payload(
    service: ClipService,
    path: Path,
    url: str,
    note: str | None,
    platform: str | None,
    display_name: str | None = None,
):
    """视频/音频文件导入（复制入对象库，原文件不动）；返回 (status, payload)。"""
    try:
        result = service.import_video_file(
            path, url, note=note, platform=platform, display_name=display_name
        )
    except ImportFileError as exc:
        return _import_error(exc)
    except IdentityError as exc:
        return 400, {
            "error": {
                "category": "bad_url",
                "message": tr(f"无法识别来源链接：{exc}", f"Unrecognized source URL: {exc}"),
                "next_action": tr(
                    "粘贴该内容的原始链接（定身份用）",
                    "Paste the original URL for this content.",
                ),
            }
        }
    except ValueError as exc:  # platform 覆盖非法等
        return 400, {
            "error": {
                "category": "bad_request",
                "message": str(exc),
                "next_action": tr(
                    "请检查平台名称或留空以自动识别来源",
                    "Check the platform ID or leave it blank for automatic detection.",
                ),
            }
        }
    return 200, {
        "job_id": result.job_id,
        "resource_id": result.resource_id,
        "capture_id": _resolve_capture_id(service, result.job_id),
        "state": result.state,
        "next_action": result.next_action,
        "duplicate": result.duplicate,
        "note": result.note,
    }
