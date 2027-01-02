"""Local, redacted, selected exports shared by the web and native clients."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pydantic import BaseModel

from siftark.i18n import tr
from siftark.service import ClipService


class ExportIn(BaseModel):
    """R03-T21：选定资料导出（按收藏、版本或专题选定范围）。"""

    resources: list[str] | None = None
    captures: list[str] | None = None
    topic_id: str | None = None
    blocks: bool = False
    cite: bool = False
    copy_local: bool = False


def export_payload(service: ClipService, body: ExportIn) -> tuple[int, dict[str, Any]]:
    """同步构建导出（≤200 资源有界；写库根 exports/ 子目录，零网络零凭证）。"""
    import json as _json

    from siftark.export import build_bundle, render_markdown
    from siftark.export.selection import ExportScope
    from siftark.service import topics as topics_mod

    if not body.resources and not body.captures and not body.topic_id:
        return 400, {
            "error": {
                "category": "bad_scope",
                "message": tr("导出范围不能为空", "Export scope cannot be empty."),
                "next_action": tr(
                    "选择资源/capture/专题之一",
                    "Select a resource, snapshot, or topic to export.",
                ),
            }
        }
    with service.catalog_connection() as conn:
        resolver = None
        if body.topic_id:

            def resolver(tid: str, _conn=conn) -> tuple[str, ...]:  # type: ignore[misc]
                return topics_mod.topic_resource_ids(_conn, tid)

        scope = ExportScope(
            resource_ids=body.resources,
            capture_ids=body.captures,
            topic_id=body.topic_id,
            topic_resolver=resolver,
        )
        try:
            bundle = build_bundle(
                conn,
                scope,
                library_root=service.cfg.library_root,
                include_blocks=body.blocks,
                cite_blocks=body.cite,
                copy_local=body.copy_local,
            )
        except LookupError as exc:
            return 404, {
                "error": {
                    "category": "not_found",
                    "message": tr(f"专题不存在: {exc}", f"Topic not found: {exc}"),
                    "next_action": tr("确认专题 ID", "Check the topic ID and try again."),
                }
            }
        except ValueError as exc:
            return 400, {
                "error": {
                    "category": "bad_scope",
                    "message": str(exc),
                    "next_action": tr(
                        "缩小导出范围后重试", "Narrow the export scope and try again."
                    ),
                }
            }
    from siftark.jobs.ulid import new_ulid

    out_dir = Path(service.cfg.library_root) / "exports" / new_ulid()
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "bundle.json"
    md_path = out_dir / "bundle.md"
    json_path.write_text(
        _json.dumps(bundle.to_dict(), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    md_path.write_text(render_markdown(bundle), encoding="utf-8")
    rel = out_dir.relative_to(service.cfg.library_root)
    return 200, {
        "count": bundle.scope.count,
        "missing_n": len(bundle.missing_report),
        "dir": str(rel),
        "json": f"{rel}/bundle.json",
        "md": f"{rel}/bundle.md",
    }
