"""Capture and import receipts shared by desktop and HTTP callers."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pydantic import BaseModel

from siftark.contracts.import_formats import IMPORT_SUFFIXES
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
                "message": "保存意图只支持 site_entry/page/report（文件直链自动按文件登记）",
                "next_action": "重新选择保存意图",
            }
        }
    if not url:
        return 400, {
            "error": {
                "category": "bad_url",
                "message": "URL 不能为空",
                "next_action": "粘贴链接后重试",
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
                    "message": f"无法识别链接：{exc}",
                    "next_action": "检查链接是否完整",
                }
            }
        return 200, {
            "resource_id": saved.resource_id,
            "capture_id": saved.capture_id,
            "content_type": "site",
            "save_intent": "site_entry",
            "reused": saved.reused,
            "state": "completed",
            "next_action": "网站入口已登记（可在收藏页整理；不会自动抓取站点）",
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
                "message": f"无法识别链接：{exc}",
                "next_action": "检查链接是否完整（支持短链与分享文案）",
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
        payload["next_action"] = "已按时点报告收藏：快照版本在资料卡查看，刷新快照用「重新获取」"
    return 200, payload


_IMPORT_ERROR_ACTIONS = {
    "file_not_found": "确认文件还在原位置后重试",
    "unsupported_format": (
        f"文件类型不支持：文章支持 {'/'.join(IMPORT_SUFFIXES['file'])}，"
        f"媒体支持 {'/'.join(IMPORT_SUFFIXES['video'])}，"
        f"图片支持 {'/'.join(IMPORT_SUFFIXES['image'])}"
    ),
    "empty_file": "文件是空的，不入库（禁占位空文件）",
    "too_large": "文件超过大小上限（文章/图片 20MB / 媒体 2GB）",
    "copy_failed": "复制入库失败（磁盘空间或权限），请检查后重试",
    # R14-T01 图片解码验证失败类别（C2：如实反馈，不包装成功）
    "decode_failed": "图片无法完整解码（截断、损坏、伪格式或解码超限），未入库",
    "animated_image": "动图首版不支持独立收藏（仅接受静态图片，单帧 GIF/WebP 可以）",
    "dimensions_exceeded": "图片尺寸超上限（宽高各 ≤12000px、总像素 ≤4800 万），未入库",
    "invalid_source_url": (
        "来源链接必须是带域名的 http(s) 网址且不带敏感查询参数"
        "（token=/password= 等），或留空按图片内容去重"
    ),
    "manifest_rejected": (
        "图片登记清单未通过合规校验，已取消并清理未入库文件；请检查来源链接后重试"
    ),
}


def _resolve_capture_id(service: ClipService, job_id: str | None) -> str | None:
    if not job_id:
        return None
    with service.catalog_connection() as conn:
        row = conn.execute("SELECT capture_id FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        return row["capture_id"] if row is not None and row["capture_id"] else None


def _import_error(exc: ImportFileError) -> tuple[int, dict]:
    # category 用裸类别（exc.reason）——str(exc) 带 "manual import rejected: "
    # 前缀，会让 _IMPORT_ERROR_ACTIONS 查不中而落到泛化提示（R14-T01 起
    # 图片解码失败/动图/超尺寸依赖这些明确 next_action）
    reason = exc.reason
    return 422, {
        "error": {
            "category": reason,
            "message": f"导入失败：{reason}",
            "next_action": _IMPORT_ERROR_ACTIONS.get(reason, "请检查文件后重试"),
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
                "message": f"无法识别来源链接：{exc}",
                "next_action": "粘贴该内容的原始链接（定身份用）",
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
                "message": f"无法识别来源链接：{exc}",
                "next_action": "粘贴该内容的原始链接（定身份用）",
            }
        }
    except ValueError as exc:  # platform 覆盖非法等
        return 400, {
            "error": {
                "category": "bad_request",
                "message": str(exc),
                "next_action": "请检查平台名称或留空以自动识别来源",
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
