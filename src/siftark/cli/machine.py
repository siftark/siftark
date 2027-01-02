"""Formal versioned JSON CLI adapter (``siftark.cli/v1``).

Read-only commands open SQLite strictly with ``?mode=ro`` + ``PRAGMA query_only=ON``
so they never create/migrate catalogs, repair manifests, or load embedding models.
Request commands run through ``application.capabilities`` as external ``caller="cli"``
and can NEVER self-approve sensitive actions.
"""

from __future__ import annotations

import inspect
import json
import platform
import shutil
import sqlite3
import sys
from contextlib import closing, contextmanager
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from siftark.service.config import LibraryConfig

SCHEMA = "siftark.cli/v1"

__all__ = ["SCHEMA", "emit", "run_machine_command"]


def emit(
    *,
    op: str,
    ok: bool,
    state: str,
    data: Any = None,
    next_action: str | None = None,
    error: dict[str, str] | None = None,
) -> int:
    payload = {
        "schema": SCHEMA,
        "op": op,
        "ok": ok,
        "state": state,
        "data": data,
        "next_action": next_action,
        "error": error,
    }
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, allow_nan=False) + "\n")
    sys.stdout.flush()
    return 0 if ok else 1


def _schema_mismatch_exit(cfg: LibraryConfig, op: str) -> int | None:
    from siftark.catalog import MIGRATIONS, current_version

    if not cfg.catalog_path.is_file():
        return None
    with _ro_conn(cfg) as conn:
        ver = current_version(conn)
    latest = max(MIGRATIONS)
    if ver != latest:
        return emit(
            op=op,
            ok=False,
            state="upgrade_required",
            error={
                "code": "schema_upgrade_required",
                "message": (
                    f"资料库架构版本为 v{ver}，当前命令需要 v{latest}。"
                    "为防止隐式升级正式库，请先备份并完成显式升级。"
                ),
            },
        )
    return None


def _error(op: str, code: str, message: str, *, state: str = "error") -> int:
    return emit(
        op=op,
        ok=False,
        state=state,
        data=None,
        next_action=None,
        error={"code": code, "message": message},
    )


def _read_stdin_json(enabled: bool) -> dict[str, Any]:
    if not enabled:
        return {}
    raw = sys.stdin.read()
    if not raw.strip():
        return {}
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("stdin JSON 必须是对象。")
    return parsed


def _strict_bool(value: Any, *, field: str, default: bool = False) -> bool:
    if value is None:
        return default
    if not isinstance(value, bool):
        raise ValueError(f"参数 {field} 必须是布尔值（true/false）。")
    return value


def _strict_int(value: Any, *, field: str, default: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"参数 {field} 必须是整数。")
    return value


def _strict_str(value: Any, *, field: str, default: str | None = None) -> str | None:
    if value is None:
        return default
    if not isinstance(value, str):
        raise ValueError(f"参数 {field} 必须是字符串。")
    return value


@contextmanager
def _ro_conn(cfg: LibraryConfig):
    if not cfg.catalog_path.is_file():
        raise FileNotFoundError("catalog_missing")
    uri = cfg.catalog_path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=3)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        yield conn


def _safe_load_policy(cfg: LibraryConfig):
    from siftark.policy import PolicyLoadError, load_policy

    try:
        return load_policy(cfg.policy_path)
    except PolicyLoadError:
        return None


def _run_plugin_health_check(hc: Any, cfg: LibraryConfig) -> dict[str, Any]:
    """Execute one plugin ``HealthCheck`` in an isolated read-only envelope."""
    try:
        sig = inspect.signature(hc.check)
        accepts_arg = any(
            p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD, p.VAR_POSITIONAL)
            for p in sig.parameters.values()
        )
        raw = hc.check(cfg) if accepts_arg else hc.check()
    except Exception as exc:  # noqa: BLE001 — isolate faulty plugins without crashing doctor
        return {
            "id": hc.id,
            "label": hc.label,
            "ok": False,
            "status": "error",
            "message": f"health check failed ({type(exc).__name__})",
        }
    if isinstance(raw, dict):
        ok = bool(raw.get("ok", True))
        return {
            "id": hc.id,
            "label": hc.label,
            "ok": ok,
            "status": str(raw.get("status") or ("ok" if ok else "degraded")),
            "message": str(raw.get("message") or ""),
        }
    ok = bool(raw)
    return {
        "id": hc.id,
        "label": hc.label,
        "ok": ok,
        "status": "ok" if ok else "degraded",
        "message": "",
    }


def _ro_capabilities(cfg: LibraryConfig, *, domain: str | None, probe_asr: bool) -> dict[str, Any]:
    from siftark.application.capabilities import build_registry
    from siftark.asr.destination import classify_asr_endpoint, probe_local_asr

    policy = _safe_load_policy(cfg)
    reg = build_registry()
    caller = "cli"
    caps = []
    for spec in reg.list(caller=caller, domain=domain):
        avail = {"status": "unknown", "reason": None}
        if spec.id == "video.transcription.request":
            mode = classify_asr_endpoint(policy.asr.endpoint) if policy else "invalid"
            avail = (
                {"status": "available_with_confirmation", "reason": "需在桌面确认后执行。"}
                if mode == "local"
                else {
                    "status": "blocked_not_local" if mode == "remote" else "unconfigured",
                    "reason": "本机转写未就绪。",
                }
            )
        elif "read_only" in spec.effects:
            avail = {"status": "available", "reason": None}
        caps.append(
            {
                "id": spec.id,
                "domain": spec.domain,
                "title": spec.title,
                "description": spec.description,
                "effects": list(spec.effects),
                "confirmation": spec.confirmation,
                "availability": avail,
            }
        )
    asr_probe = (
        probe_local_asr(policy.asr.endpoint, policy=policy)
        if probe_asr and policy is not None
        else None
    )
    return {
        "schema": SCHEMA,
        "caller": caller,
        "capabilities": caps,
        "local_asr": {
            "endpoint_mode": classify_asr_endpoint(policy.asr.endpoint) if policy else "invalid",
            "auto_transcription_enabled": bool(policy.auto_transcription.enabled)
            if policy
            else False,
            "permissions_default_asr": bool(policy.permissions_default.asr) if policy else False,
            "probe": asr_probe,
        },
    }


def _ro_doctor(cfg: LibraryConfig, *, probe_asr: bool) -> dict[str, Any]:
    from siftark.adapters.ytdlp_output import find_ytdlp
    from siftark.asr.destination import classify_asr_endpoint, probe_local_asr
    from siftark.catalog import MIGRATIONS, current_version
    from siftark.desktop.browser_link import browser_host_status
    from siftark.plugins import get_license_context, get_plugins, iter_health_checks
    from siftark.search.embeddings import embedding_cache_status
    from siftark.service.user_config import load_user_config

    user_cfg = load_user_config()
    policy = _safe_load_policy(cfg)
    catalog_exists = cfg.catalog_path.is_file()
    schema_ver: int | None = None
    expected_ver = max(MIGRATIONS)
    if catalog_exists:
        with _ro_conn(cfg) as conn:
            schema_ver = current_version(conn)
    asr_mode = classify_asr_endpoint(policy.asr.endpoint) if policy else "invalid"
    asr_probe = (
        probe_local_asr(policy.asr.endpoint, policy=policy)
        if probe_asr and policy is not None
        else None
    )
    embeddings = embedding_cache_status()
    license_ctx = get_license_context()
    health_checks = [_run_plugin_health_check(hc, cfg) for hc in iter_health_checks()]
    plugins = [
        {
            "name": p.name,
            "version": p.version,
            "api_version": p.api_version,
            "platforms": [plat.id for plat in p.platforms],
            "browsers": [b.id for b in p.browsers],
            "vault": p.vault_provider.id if p.vault_provider is not None else None,
            "sync": p.sync_provider.id if p.sync_provider is not None else None,
        }
        for p in get_plugins()
    ]
    hints: list[str] = []
    if not catalog_exists:
        hints.append(
            f"Run `siftark init --root {cfg.library_root}` to initialize a library here, "
            "or set SIFTARK_LIBRARY_ROOT / config.json to an existing library."
        )
    elif schema_ver != expected_ver:
        hints.append(
            f"Catalog schema is v{schema_ver} (expected v{expected_ver}); "
            "back up first, then run `siftark init` or open Siftark desktop to upgrade."
        )
    if policy is None and catalog_exists:
        hints.append(
            f"policy.json is missing or invalid at {cfg.policy_path}; "
            "run `siftark init` to create defaults or repair policy.json."
        )
    return {
        "library_root": str(cfg.library_root),
        "config_path": str(user_cfg.config_path),
        "secrets_dir": str(user_cfg.secrets_dir),
        "backup_root": str(user_cfg.backup_root),
        "platform": sys.platform,
        "catalog_exists": catalog_exists,
        "schema_version": schema_ver,
        "expected_schema_version": expected_ver,
        "schema_ok": schema_ver == expected_ver if schema_ver is not None else False,
        "policy_ok": policy is not None,
        "license": {
            "tier": license_ctx.tier,
            "edition": license_ctx.edition,
            "capabilities": sorted(license_ctx.capabilities),
            "seats": license_ctx.seats,
            "expires_at": license_ctx.expires_at,
            "verified_offline": license_ctx.verified_offline,
        },
        "health_checks": health_checks,
        "hints": hints,
        "local_asr": {
            "endpoint_mode": asr_mode,
            "auto_transcription_enabled": bool(policy.auto_transcription.enabled)
            if policy
            else False,
            "permissions_default_asr": bool(policy.permissions_default.asr) if policy else False,
            "probe": asr_probe,
        },
        "environment": {
            "platform": sys.platform,
            "python": platform.python_version(),
            "yt_dlp": find_ytdlp(),
            "ffmpeg": shutil.which("ffmpeg"),
            "cwebp": shutil.which("cwebp"),
            "embeddings": embeddings,
            "browser_host": browser_host_status(),
            "plugins": plugins,
            "health_checks": health_checks,
        },
    }


def run_machine_command(args: Any, cfg: LibraryConfig) -> int:
    """Dispatch a formal ``siftark.cli/v1`` command."""
    cmd = args.cmd
    try:
        extra = _read_stdin_json(bool(getattr(args, "stdin_json", False)))
    except (ValueError, json.JSONDecodeError) as exc:
        return _error(cmd, "invalid_input", str(exc))

    try:
        if cmd == "version":
            from siftark.catalog import MIGRATIONS

            return emit(
                op="version",
                ok=True,
                state="ok",
                data={"cli_schema": SCHEMA, "expected_schema_version": max(MIGRATIONS)},
            )
        if cmd == "capabilities":
            data = _ro_capabilities(
                cfg,
                domain=extra.get("domain") or getattr(args, "domain", None),
                probe_asr=_strict_bool(
                    extra.get("probe_asr", None),
                    field="probe_asr",
                    default=bool(getattr(args, "probe_asr", False)),
                ),
            )
            return emit(op="system.capabilities", ok=True, state="ok", data=data)
        if cmd == "doctor":
            data = _ro_doctor(
                cfg,
                probe_asr=_strict_bool(
                    extra.get("probe_asr", None),
                    field="probe_asr",
                    default=bool(getattr(args, "probe_asr", False)),
                ),
            )
            return emit(
                op="system.readiness",
                ok=bool(data["catalog_exists"] and data["schema_ok"] and data["policy_ok"]),
                state="ok" if data["schema_ok"] else "degraded",
                data=data,
            )

        if cmd == "resources":
            from siftark.application.capabilities import InteractionContext
            from siftark.application.capabilities.resources import (
                inspect_resource,
                list_resources,
                resolve_resource,
            )

            sub = args.resources_cmd
            with _ro_conn(cfg) as conn:
                if sub == "list":
                    data = list_resources(
                        conn,
                        limit=_strict_int(
                            extra.get("limit", None),
                            field="limit",
                            default=args.limit,
                        ),
                        cursor=extra.get("cursor") or args.cursor,
                        library_root=cfg.library_root,
                    )
                    return emit(op="resources.list", ok=True, state="ok", data=data)
                if sub == "resolve":
                    ctx = InteractionContext(caller="cli")
                    data = resolve_resource(
                        conn,
                        ctx,
                        query=str(extra.get("query") or args.query or ""),
                        resource_id=extra.get("resource_id") or args.id,
                        capture_id=extra.get("capture_id") or args.capture,
                        native_id=extra.get("native_id") or args.native_id,
                    )
                    return emit(op="resources.resolve", ok=True, state=data["status"], data=data)
                if sub == "inspect":
                    policy = _safe_load_policy(cfg)
                    data = inspect_resource(
                        conn,
                        cfg.library_root,
                        policy,
                        resource_id=extra.get("resource_id") or args.id,
                        capture_id=extra.get("capture_id") or args.capture,
                        native_id=extra.get("native_id") or args.native_id,
                        probe_provider=_strict_bool(
                            extra.get("probe_provider", None),
                            field="probe_provider",
                            default=bool(args.probe_provider),
                        ),
                    )
                    return emit(
                        op="resources.inspect",
                        ok=True,
                        state=data["transcription"]["state"],
                        data=data,
                    )
            return _error("resources", "unknown_subcommand", "未知的 resources 子命令。")

        if cmd == "video":
            sub = args.video_cmd
            if sub == "status":
                from siftark.application.capabilities.processing import transcription_status

                policy = _safe_load_policy(cfg)
                with _ro_conn(cfg) as conn:
                    data = transcription_status(
                        conn,
                        cfg.library_root,
                        policy,
                        resource_id=extra.get("resource_id") or args.id,
                        capture_id=extra.get("capture_id") or args.capture,
                        native_id=extra.get("native_id") or args.native_id,
                        probe_provider=_strict_bool(
                            extra.get("probe_provider", None),
                            field="probe_provider",
                            default=bool(args.probe_provider),
                        ),
                    )
                return emit(
                    op="video.transcription.status",
                    ok=True,
                    state=data["transcription"]["state"],
                    data=data,
                )
            if sub == "transcribe":
                if not getattr(args, "request", False):
                    return _error(
                        "video.transcription.request",
                        "request_flag_required",
                        "外部命令行只能提交待确认申请，请加 --request。",
                    )
                from siftark.application.capabilities import (
                    InteractionContext,
                    request_transcription_action,
                )
                from siftark.service import ClipService

                rid = extra.get("resource_id") or args.id
                if not rid:
                    return _error("video.transcription.request", "invalid_input", "请提供 --id。")
                mismatch = _schema_mismatch_exit(cfg, "video.transcription.request")
                if mismatch is not None:
                    return mismatch
                service = ClipService(cfg, embedder=None)
                data = request_transcription_action(
                    service,
                    InteractionContext(caller="cli"),
                    resource_id=str(rid),
                    capture_id=extra.get("capture_id") or args.capture,
                    keep_audio=_strict_bool(
                        extra.get("keep_audio", None),
                        field="keep_audio",
                        default=bool(args.keep_audio),
                    ),
                    idempotency_key=extra.get("idempotency_key") or args.idempotency_key,
                )
                return emit(
                    op="video.transcription.request",
                    ok=True,
                    state=str(data["state"]),
                    data=data,
                    next_action=data.get("next_action"),
                )
            return _error("video", "unknown_subcommand", "未知的 video 子命令。")

        if cmd == "actions":
            from siftark.application.capabilities import get_action, list_actions

            sub = args.actions_cmd
            with _ro_conn(cfg) as conn:
                if sub == "get":
                    data = get_action(conn, str(extra.get("action_id") or args.id))
                    return emit(op="actions.get", ok=True, state=data["state"], data=data)
                if sub == "list":
                    states = tuple(args.state) if args.state else None
                    items = list_actions(
                        conn,
                        states=states,
                        resource_id=extra.get("resource_id") or args.resource_id,
                        limit=_strict_int(
                            extra.get("limit", None),
                            field="limit",
                            default=args.limit,
                        ),
                    )
                    return emit(op="actions.list", ok=True, state="ok", data={"items": items})
            return _error("actions", "unknown_subcommand", "未知的 actions 子命令。")

        if cmd == "jobs":
            from siftark.application.capabilities.processing import jobs_get, jobs_list

            sub = args.jobs_cmd
            with _ro_conn(cfg) as conn:
                if sub == "get":
                    data = jobs_get(conn, str(extra.get("job_id") or args.id))
                    return emit(op="jobs.get", ok=True, state=data["state"], data=data)
                if sub == "list":
                    items = jobs_list(
                        conn,
                        resource_id=extra.get("resource_id") or args.resource_id,
                        kind=extra.get("kind") or args.kind,
                        state=extra.get("state") or args.state,
                        limit=_strict_int(
                            extra.get("limit", None),
                            field="limit",
                            default=args.limit,
                        ),
                    )
                    return emit(op="jobs.list", ok=True, state="ok", data={"items": items})
            return _error("jobs", "unknown_subcommand", "未知的 jobs 子命令。")

        if cmd == "search-json":
            from siftark.application.capabilities.resources import search_library

            query_val = _strict_str(
                extra.get("query", None),
                field="query",
                default=args.query,
            )
            with _ro_conn(cfg) as conn:
                data = search_library(
                    conn,
                    query_val or "",
                    limit=_strict_int(
                        extra.get("limit", None),
                        field="limit",
                        default=args.limit,
                    ),
                )
            return emit(op="library.search", ok=True, state="ok", data=data)

        if cmd == "documents":
            if args.documents_cmd == "read":
                from siftark.application.capabilities.resources import documents_read

                with _ro_conn(cfg) as conn:
                    data = documents_read(
                        conn,
                        cfg.library_root,
                        resource_id=extra.get("resource_id") or args.id,
                        capture_id=extra.get("capture_id") or args.capture,
                        cursor=extra.get("cursor") or args.cursor,
                        limit=_strict_int(
                            extra.get("limit", None),
                            field="limit",
                            default=args.limit,
                        ),
                    )
                return emit(op="documents.read", ok=True, state="ok", data=data)
            return _error("documents", "unknown_subcommand", "未知的 documents 子命令。")

        if cmd in ("capture-req", "summary-req", "translate-req", "index-req"):
            from siftark.application.capabilities import InteractionContext, build_registry
            from siftark.service import ClipService

            if not getattr(args, "request", False):
                return _error(cmd, "request_flag_required", "外部调用请显式传入 --request。")
            mismatch = _schema_mismatch_exit(cfg, cmd)
            if mismatch is not None:
                return mismatch
            service = ClipService(cfg, embedder=None)
            reg = build_registry()
            ctx = InteractionContext(caller="cli")
            cap_id = {
                "capture-req": "capture.request",
                "summary-req": "summary.request",
                "translate-req": "translation.request",
                "index-req": "index.request",
            }[cmd]
            payload = dict(extra)
            if cmd == "capture-req":
                payload.setdefault("url", args.url)
                payload.setdefault("note", args.note or "")
                payload.setdefault("intent", args.intent or "page")
            else:
                if getattr(args, "id", None):
                    payload.setdefault("resource_id", args.id)
                if getattr(args, "capture", None):
                    payload.setdefault("capture_id", args.capture)
                if cmd == "summary-req" and getattr(args, "fresh", False):
                    payload.setdefault("fresh", True)
            data = reg.invoke(cap_id, service, ctx, payload)
            return emit(
                op=cap_id,
                ok=bool(data.get("ok", True)),
                state=str(data.get("status") or data.get("state") or "ok"),
                data=data,
            )

        return _error(cmd, "unknown_command", "未知命令。")
    except FileNotFoundError:
        return _error(cmd, "catalog_missing", "尚未找到资料库索引文件。")
    except sqlite3.DatabaseError:
        return _error(
            cmd,
            "corrupt_catalog",
            "资料库索引文件已损坏或无法读取，请先检查或从备份恢复。",
        )
    except LookupError as exc:
        return _error(cmd, "not_found", str(exc))
    except ValueError as exc:
        return _error(cmd, "invalid_input", str(exc))
    except PermissionError as exc:
        return _error(cmd, "permission_denied", str(exc))
    except Exception as exc:
        print(f"siftark {cmd}: {type(exc).__name__}", file=sys.stderr)
        return _error(cmd, "internal_error", "命令执行未完成。")
