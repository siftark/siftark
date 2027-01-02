"""Bundle the locked native renderer and its own relocatable uv CPython runtime."""

from __future__ import annotations

import argparse
import json
import os
import plistlib
import py_compile
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import offline_model
from versioning import git_release_metadata, read_bundle_version, sha256_file

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parents[1]
NATIVE = PROJECT / "desktop-native"
DEFAULT_APP_NAME = "Siftark"
DEFAULT_BUNDLE_ID = "app.siftark.desktop"
DEFAULT_HOST_NAME = "app.siftark.clipper"
LEGAL_RESOURCE_FILES = ("LICENSE", "NOTICE", "THIRD_PARTY_NOTICES.txt")
EXTENSION_LEGAL_FILES = ("LICENSE", "NOTICE")
REQUIRED_EXTENSION_FILES = (
    "manifest.json",
    "background.js",
    "popup.html",
    "popup.js",
    "i18n.js",
    "collectors.js",
    "collectors.local.js",
    "host_config.js",
)
NEUTRAL_RUNTIME_PREFIX = "/opt/siftark-runtime"
_MACHO_MAGICS = frozenset(
    {
        b"\xfe\xed\xfa\xce",
        b"\xce\xfa\xed\xfe",
        b"\xfe\xed\xfa\xcf",
        b"\xcf\xfa\xed\xfe",
        b"\xca\xfe\xba\xbe",
        b"\xbe\xba\xfe\xca",
        b"\xca\xfe\xba\xbf",
        b"\xbf\xba\xfe\xca",
    }
)
_LOCAL_ESM_IMPORT_RE = re.compile(
    r"(?:^|\n)[ \t]*(?:import|export)[ \t]+"
    r"(?:(?:type[ \t]+)?(?:\*[^;\n]*|[\w$]+|\{[^}]*\})"
    r"(?:[ \t]*,[ \t]*(?:\*[^;\n]*|[\w$]+|\{[^}]*\}))?[ \t]+from[ \t]+)?"
    r"""["'](\.[^"']+)["']"""
)

_SAFE_ICON_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_SAFE_LAUNCHER_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}-host$")
_SAFE_CLI_CMD_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
_SAFE_DNS_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,127}$")
# Aligned with Chromium Native Messaging and siftark.desktop.native_host.is_valid_host_name.
_SAFE_HOST_NAME_RE = re.compile(r"^[a-z0-9_]+(?:\.[a-z0-9_]+)+$")
_CORE_PACKAGED_CLI = frozenset(
    {
        "version",
        "capabilities",
        "doctor",
        "resources",
        "video",
        "actions",
        "jobs",
        "search",
        "documents",
        "capture",
        "summary",
        "translate",
        "index",
        "mcp",
        "embeddings",
        "reindex",
    }
)
_FORBIDDEN_PACKAGED_CLI = frozenset(
    {
        "approve",
        "approve-request",
        "deep-read",
        "vision-sample",
        "backup",
        "restore-check",
        "restore-backup",
        "delete",
        "purge",
        "init",
        "policy",
        "worker",
        "run-stages",
        "gui",
        "native",
        "ui",
        "import",
        "import-file",
        "import-video",
        "drill",
        "export",
        "report",
        "snapshot",
        "retry",
        "refetch",
        "repair-images",
        "backfill-sites",
        "check-link",
        "set-intent",
        "approvals",
        "asr-probe",
        "read",
        "ask",
    }
)
_FORBIDDEN_SITE_PATTERNS = ("pywebview", "webview", "pyobjc", "objc", "AppKit", "WebKit")


def run(*args: str | Path, cwd: Path = PROJECT, env: dict[str, str] | None = None) -> None:
    subprocess.run(args, cwd=cwd, env=env, check=True)


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug or "custom"


def is_valid_host_name(value: str) -> bool:
    return len(value) <= 128 and bool(_SAFE_HOST_NAME_RE.fullmatch(value))


def normalize_sign_identity(value: str | None) -> str | None:
    """Validate optional codesign identity; returns None for local ad-hoc signing."""
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("Invalid --sign-identity: value must not be empty")
    if cleaned == "-":
        return None
    if cleaned.startswith("-") or any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError(f"Invalid --sign-identity: {value!r}")
    return cleaned


def build_codesign_args(
    target: Path,
    *,
    sign_identity: str | None,
    hardened_runtime: bool = True,
    entitlements: Path | None = None,
) -> list[str | Path]:
    """Build deterministic codesign arguments (Developer ID hardened runtime or ad-hoc)."""
    if sign_identity is None:
        return ["codesign", "--force", "--sign", "-", "--timestamp=none", target]
    cmd: list[str | Path] = ["codesign", "--force", "--sign", sign_identity]
    if hardened_runtime:
        cmd.extend(["--options", "runtime"])
    cmd.append("--timestamp")
    if hardened_runtime and entitlements is not None:
        cmd.extend(["--entitlements", entitlements])
    cmd.append(target)
    return cmd


def _is_macho_binary(path: Path) -> bool:
    if not path.is_file() or path.is_symlink():
        return False
    try:
        with path.open("rb") as stream:
            return stream.read(4) in _MACHO_MAGICS
    except OSError:
        return False


def _sign_file(
    target: Path,
    *,
    sign_identity: str | None,
    hardened_runtime: bool,
    entitlements: Path | None = None,
) -> None:
    orig_mode: int | None = None
    if target.is_file() and not target.is_symlink():
        mode = target.stat().st_mode
        if not (mode & 0o200):
            orig_mode = mode
            target.chmod(mode | 0o200)
    try:
        run(
            *build_codesign_args(
                target,
                sign_identity=sign_identity,
                hardened_runtime=hardened_runtime,
                entitlements=entitlements,
            )
        )
    finally:
        if orig_mode is not None:
            target.chmod(orig_mode)


def _sign_bundle(
    bundle: Path,
    *,
    sign_identity: str | None,
    entitlements: Path | None = None,
) -> None:
    """Sign a .app bundle (inside-out for Developer ID hardened runtime; ad-hoc otherwise)."""
    if sign_identity is not None:
        resources = bundle / "Contents" / "Resources"
        if resources.is_dir():
            macho_files = [
                path for path in resources.rglob("*") if _is_macho_binary(path)
            ]
            macho_files.sort(key=lambda p: (-len(p.parts), p.as_posix()))
            for path in macho_files:
                is_shared_lib = path.suffix.lower() in {".dylib", ".so"}
                _sign_file(
                    path,
                    sign_identity=sign_identity,
                    hardened_runtime=not is_shared_lib,
                    entitlements=None if is_shared_lib else entitlements,
                )
    run(
        *build_codesign_args(
            bundle,
            sign_identity=sign_identity,
            hardened_runtime=True,
            entitlements=entitlements,
        )
    )
    run("codesign", "--verify", "--deep", "--strict", bundle)


def build_version_manifest(
    *,
    version: str,
    build: str | int,
    app_name: str,
    bundle_id: str,
    host_name: str,
    meta: dict[str, str | bool],
    overlay_meta: dict[str, str | bool] | None,
    built_at: str,
    embeddings_revision: str | None,
    sign_identity: str | None,
    plugin_info: dict[str, list[str]],
    copied_icons: list[str],
    apps_manifest: dict[str, dict[str, object]],
    dmg_artifact: dict[str, object] | None,
    ext_zip_artifact: dict[str, object] | None,
    sha256sums_paths: list[Path],
) -> dict[str, object]:
    """Assemble VERSION.json payload (never embedding raw signing identity strings)."""
    return {
        "version": version,
        "build": int(build),
        "app_name": app_name,
        "bundle_id": bundle_id,
        "host_name": host_name,
        "signing_mode": "developer_id" if sign_identity is not None else "ad_hoc",
        "git_commit": meta["commit"],
        "git_branch": meta["branch"],
        "git_dirty": meta["dirty"],
        "overlay_git_commit": overlay_meta["commit"] if overlay_meta is not None else None,
        "overlay_git_branch": overlay_meta["branch"] if overlay_meta is not None else None,
        "overlay_git_dirty": overlay_meta["dirty"] if overlay_meta is not None else None,
        "built_at": built_at,
        "embeddings_revision": embeddings_revision,
        "plugins": plugin_info["plugins"],
        "plugin_launchers": plugin_info["launchers"],
        "plugin_icons": copied_icons,
        "apps": apps_manifest,
        "dmg": dmg_artifact,
        "extension_zip": ext_zip_artifact,
        "sha256sums": [p.name for p in sha256sums_paths],
    }


def resolve_archive_targets(
    *,
    out: Path,
    version: str,
    app_name: str,
    host_name: str,
    has_extension_overlay: bool,
    build_dmg: bool,
    dmg_out: Path | None,
    build_ext_zip: bool,
    ext_zip_out: Path | None,
    overwrite_artifacts: bool,
) -> tuple[Path | None, Path | None, str]:
    """Compute and validate DMG/ZIP output paths, preventing collisions and overwrites."""
    dmg_target: Path | None = None
    if build_dmg:
        dmg_target = (
            dmg_out.expanduser().resolve()
            if dmg_out is not None
            else (out.parent / f"{app_name}-{version}-arm64.dmg").resolve()
        )

    ext_zip_target: Path | None = None
    ext_archive_dir = "siftark-browser-extension"
    if build_ext_zip:
        if ext_zip_out is not None:
            ext_zip_target = ext_zip_out.expanduser().resolve()
        elif app_name.lower() != DEFAULT_APP_NAME.lower():
            slug = _slugify(app_name)
            ext_archive_dir = f"{slug}-browser-extension"
            ext_zip_target = (out.parent / f"{slug}-browser-extension-{version}.zip").resolve()
        elif has_extension_overlay or host_name != DEFAULT_HOST_NAME:
            ext_archive_dir = "siftark-custom-browser-extension"
            ext_zip_target = (
                out.parent / f"siftark-custom-browser-extension-{version}.zip"
            ).resolve()
        else:
            ext_zip_target = (out.parent / f"siftark-browser-extension-{version}.zip").resolve()

    if (
        dmg_target is not None
        and ext_zip_target is not None
        and str(dmg_target).lower() == str(ext_zip_target).lower()
    ):
        raise SystemExit(
            "--dmg-out and --extension-zip-out must not resolve to the same path: "
            f"{dmg_target}"
        )

    if dmg_target is not None and dmg_target.exists() and not overwrite_artifacts:
        raise SystemExit(
            f"{dmg_target.name} already exists; pass --overwrite-artifacts or --dmg-out."
        )
    if ext_zip_target is not None and ext_zip_target.exists() and not overwrite_artifacts:
        raise SystemExit(
            f"{ext_zip_target.name} already exists; "
            "pass --overwrite-artifacts or --extension-zip-out."
        )
    return dmg_target, ext_zip_target, ext_archive_dir


def _assert_no_legacy_gui_packages(packages: Path) -> None:
    for entry in packages.iterdir():
        lowered = entry.name.lower()
        for forbidden in _FORBIDDEN_SITE_PATTERNS:
            fl = forbidden.lower()
            if (
                lowered == fl
                or lowered == f"{fl}.py"
                or lowered.startswith(f"{fl}-")
                or lowered.startswith(f"{fl}_")
            ):
                raise RuntimeError(
                    f"Bundled site-packages must not contain legacy GUI dep: {entry.name}"
                )


def _remove_pycache(root: Path) -> None:
    for cache_dir in list(root.rglob("__pycache__")):
        if cache_dir.is_dir():
            shutil.rmtree(cache_dir)
    for pyc in list(root.rglob("*.pyc")):
        if pyc.is_file():
            pyc.unlink()


def _scrub_runtime_host_paths(target: Path, base_prefix: Path) -> None:
    """Remove build-machine paths from staged dylib install names, sysconfig, and dist-info."""
    version = f"python{sys.version_info.major}.{sys.version_info.minor}"
    dylib = target / "lib" / f"lib{version}.dylib"
    if dylib.is_file() and not dylib.is_symlink():
        dylib.chmod(dylib.stat().st_mode | 0o200)
        run("install_name_tool", "-id", f"@rpath/lib{version}.dylib", dylib, cwd=target)
        run("codesign", "--force", "--sign", "-", "--timestamp=none", dylib, cwd=target)

    packages = target / "lib" / version / "site-packages"
    bin_dir = packages / "bin"
    if bin_dir.exists():
        shutil.rmtree(bin_dir)
    for direct_url in packages.glob("*.dist-info/direct_url.json"):
        direct_url.unlink(missing_ok=True)

    home = Path.home().resolve()
    replacements = sorted(
        {
            str(base_prefix.resolve()): NEUTRAL_RUNTIME_PREFIX,
            str(base_prefix): NEUTRAL_RUNTIME_PREFIX,
            str(PROJECT.resolve()): "/siftark-src",
            str(home): "/siftark-build",
        }.items(),
        key=lambda item: len(item[0]),
        reverse=True,
    )
    stdlib_dir = target / "lib" / version
    text_candidates = [
        *stdlib_dir.glob("_sysconfigdata*.py"),
        *(stdlib_dir.glob("config-*/Makefile")),
    ]
    for path in text_candidates:
        if not path.is_file() or path.is_symlink():
            continue
        original = path.read_text(encoding="utf-8", errors="surrogateescape")
        updated = original
        for old, new in replacements:
            if old:
                updated = updated.replace(old, new)
        if updated != original:
            path.write_text(updated, encoding="utf-8", errors="surrogateescape")
            if path.suffix == ".py":
                relative = path.relative_to(target)
                py_compile.compile(
                    str(path),
                    dfile=f"runtime/{relative}",
                    doraise=True,
                    invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH,
                )


def _cargo_release_env() -> dict[str, str]:
    """Build deterministic Cargo/Rust/Clang environment remapping host paths out of binaries."""
    env = os.environ.copy()
    home = Path.home().resolve()
    cargo_home = Path(env.get("CARGO_HOME") or (home / ".cargo")).expanduser().resolve()
    rustup_home = Path(env.get("RUSTUP_HOME") or (home / ".rustup")).expanduser().resolve()
    sysroot_proc = subprocess.run(
        ["rustc", "--print", "sysroot"],
        cwd=NATIVE,
        check=True,
        capture_output=True,
        text=True,
    )
    sysroot = Path(sysroot_proc.stdout.strip()).resolve()

    # rustc checks --remap-path-prefix in reverse order (last matching prefix wins),
    # so list broader prefixes first and more specific subdirectories last.
    remaps = [
        (str(home), "/siftark-build"),
        (str(cargo_home), "/cargo"),
        (str(rustup_home), "/rustup"),
        (str(sysroot), "/rustc-sysroot"),
        (str(PROJECT.resolve()), "/siftark-src"),
    ]
    remap_flags = [f"--remap-path-prefix={src}={dst}" for src, dst in remaps]
    existing_rustflags = env.get("RUSTFLAGS", "").strip().split()
    env["RUSTFLAGS"] = " ".join([*existing_rustflags, *remap_flags])

    c_remaps = [
        f"-fdebug-prefix-map={PROJECT.resolve()}=/siftark-src",
        f"-fmacro-prefix-map={PROJECT.resolve()}=/siftark-src",
        f"-fdebug-prefix-map={home}=/siftark-build",
        f"-fmacro-prefix-map={home}=/siftark-build",
    ]
    for var in ("CFLAGS", "OBJCFLAGS"):
        prev = env.get(var, "").strip()
        env[var] = " ".join([*(prev.split() if prev else []), *c_remaps])
    return env


def _is_third_party_runtime_lib(rel: str) -> bool:
    """Return True for bundled stdlib/third-party runtime files (excluding first-party siftark)."""
    if not rel.startswith("Contents/Resources/runtime/lib/"):
        return False
    return "/site-packages/siftark/" not in rel and "/site-packages/siftark-" not in rel


def _assert_no_host_path_leaks(root: Path) -> None:
    """Fail the build if any staged bundle file leaks the build-machine home path or username."""
    home = Path.home().resolve()
    user = home.name
    home_bytes = str(home).encode("utf-8")
    user_path_bytes = f"/Users/{user}".encode()
    generic_users = {"runner", "admin", "user", "root", "build", "ci", "macos", "ubuntu"}
    is_generic_ci_user = user.lower() in generic_users
    check_bare_user = len(user) >= 4 and not is_generic_ci_user
    bare_user_bytes = user.encode("utf-8") if check_bare_user else b""

    leaks: list[str] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        rel = path.relative_to(root).as_posix()
        # Upstream PyPI wheels compiled on hosted runners legitimately contain /Users/runner.
        if is_generic_ci_user and _is_third_party_runtime_lib(rel):
            continue
        data = path.read_bytes()
        home_hits = data.count(home_bytes) + data.count(user_path_bytes)
        bare_hits = data.count(bare_user_bytes) if bare_user_bytes else 0
        if home_hits or bare_hits:
            leaks.append(f"{rel} (home_path={home_hits}, username={bare_hits})")
    if leaks:
        summary = "\n  ".join(leaks[:20])
        raise RuntimeError(
            f"Staged bundle leaks build-machine host paths ({len(leaks)} file(s)):\n  {summary}"
        )


def bundle_runtime(
    target: Path,
    staging: Path,
    extra_packages: list[Path],
) -> None:
    prefix = Path(sys.base_prefix)
    version = f"python{sys.version_info.major}.{sys.version_info.minor}"
    if not (prefix / "lib" / f"lib{version}.dylib").is_file():
        raise SystemExit("Please build using a relocatable uv-managed CPython runtime.")
    (target / "bin").mkdir(parents=True)
    shutil.copy2(prefix / "bin" / version, target / "bin" / "python3")
    shutil.copytree(
        prefix / "lib",
        target / "lib",
        symlinks=True,
        ignore=shutil.ignore_patterns("site-packages", "__pycache__", "*.pyc", "pkgconfig"),
    )
    packages = target / "lib" / version / "site-packages"
    lock = staging / "requirements.txt"
    with lock.open("w", encoding="utf-8") as output:
        subprocess.run(
            ["uv", "export", "--frozen", "--no-dev", "--no-emit-project", "--no-editable"],
            cwd=PROJECT,
            stdout=output,
            check=True,
        )
    run(
        "uv",
        "pip",
        "install",
        "--no-deps",
        "--require-hashes",
        "--link-mode",
        "copy",
        "--python",
        sys.executable,
        "--target",
        packages,
        "-r",
        lock,
    )
    shutil.copytree(
        PROJECT / "src" / "siftark",
        packages / "siftark",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"),
    )
    for extra_pkg in extra_packages:
        resolved_pkg = extra_pkg.expanduser().resolve()
        if not resolved_pkg.exists():
            raise SystemExit(f"--extra-package not found: {resolved_pkg}")
        run(
            "uv",
            "pip",
            "install",
            "--no-deps",
            "--link-mode",
            "copy",
            "--python",
            sys.executable,
            "--target",
            packages,
            str(resolved_pkg),
        )
    _remove_pycache(packages)
    _scrub_runtime_host_paths(target, prefix)
    _assert_no_legacy_gui_packages(packages)
    for path in target.rglob("*"):
        if path.is_symlink() and not path.resolve().is_relative_to(target):
            raise ValueError(f"Bundled runtime contains external symlink: {path}")
    run(
        target / "bin" / "python3",
        "-I",
        "-B",
        HERE / "prepare_runtime.py",
        target,
        cwd=staging,
    )


def validate_plugin_cli_commands(raw_entries: list[str]) -> list[str]:
    """Validate plugin ``packaged_cli_commands`` entries, failing fast on forbidden names."""
    top_commands: set[str] = set()
    for entry in raw_entries:
        if not isinstance(entry, str) or not entry:
            raise ValueError(f"Invalid empty plugin packaged CLI command: {entry!r}")
        if ":" in entry:
            cmd, sub = entry.split(":", 1)
            if not (_SAFE_CLI_CMD_RE.fullmatch(cmd) and _SAFE_CLI_CMD_RE.fullmatch(sub)):
                raise ValueError(f"Unsafe plugin packaged CLI command entry: {entry!r}")
            if (
                cmd in _FORBIDDEN_PACKAGED_CLI
                or sub in _FORBIDDEN_PACKAGED_CLI
                or cmd in _CORE_PACKAGED_CLI
            ):
                raise ValueError(
                    f"Plugin packaged CLI command is forbidden or overrides core: {entry!r}"
                )
            top_commands.add(cmd)
        else:
            if not _SAFE_CLI_CMD_RE.fullmatch(entry):
                raise ValueError(f"Unsafe plugin packaged CLI command entry: {entry!r}")
            if entry in _FORBIDDEN_PACKAGED_CLI or entry in _CORE_PACKAGED_CLI:
                raise ValueError(
                    f"Plugin packaged CLI command is forbidden or overrides core: {entry!r}"
                )
            top_commands.add(entry)
    return sorted(top_commands)


def inspect_staged_plugins(
    runtime: Path,
    staging: Path,
    *,
    strict_extra_packages: bool = False,
) -> dict[str, list[str]]:
    """Query the staged isolated runtime for installed plugins, failing fast on load errors."""
    probe = (
        "import importlib.metadata, json, sys\n"
        "from siftark.plugins import ENTRY_POINT_GROUP, Plugin\n"
        "strict = sys.argv[1] == '1'\n"
        "eps = list(importlib.metadata.entry_points(group=ENTRY_POINT_GROUP))\n"
        "if strict and not eps:\n"
        "    raise SystemExit(\n"
        "        'ERROR: --extra-package supplied but no siftark.plugins entry points found'\n"
        "    )\n"
        "plugins = []\n"
        "for ep in eps:\n"
        "    obj = ep.load()\n"
        "    plugin = obj() if callable(obj) and not isinstance(obj, Plugin) else obj\n"
        "    if not isinstance(plugin, Plugin):\n"
        "        raise SystemExit(\n"
        "            f'ERROR: plugin entry point {ep.name!r} returned '\n"
        "            f'{type(plugin).__name__}, expected Plugin'\n"
        "        )\n"
        "    plugins.append(plugin)\n"
        "cli_cmds = sorted({c for p in plugins for c in p.packaged_cli_commands})\n"
        "print(json.dumps({\n"
        "    'plugins': [p.name for p in plugins],\n"
        "    'launchers': sorted({b.launcher_name for p in plugins for b in p.browsers}),\n"
        "    'cli_commands': cli_cmds,\n"
        "}))\n"
    )
    proc = subprocess.run(
        [
            str(runtime / "bin" / "python3"),
            "-IB",
            "-c",
            probe,
            "1" if strict_extra_packages else "0",
        ],
        cwd=staging,
        check=False,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise SystemExit(f"Staged plugin verification failed:\n{detail}")
    data = json.loads(proc.stdout)
    launchers = [
        name
        for name in data.get("launchers", [])
        if name != "host" and _SAFE_LAUNCHER_RE.fullmatch(name)
    ]
    try:
        cli_commands = validate_plugin_cli_commands(list(data.get("cli_commands", [])))
    except ValueError as exc:
        raise SystemExit(f"Staged plugin CLI allowlist rejected: {exc}") from exc
    return {
        "plugins": list(data.get("plugins", [])),
        "launchers": launchers,
        "cli_commands": cli_commands,
    }


def _copy_extension_overlay(overlay_dirs: list[Path], target_ext: Path) -> list[str]:
    """Copy one or more extension overlays into ``target_ext``.

    When multiple overlays supply a root ``collectors.local.js``, each module is
    copied alongside sibling files as ``collectors.overlay.<N>.js`` and a static
    ESM ``collectors.local.js`` aggregator is generated so overlays compose cleanly
    in CLI order without clobbering each other or breaking relative ``./`` imports.
    """
    skip_names = {".DS_Store", "__pycache__", "node_modules"}
    collector_sources: list[Path] = []
    for raw_dir in overlay_dirs:
        overlay_root = raw_dir.expanduser().resolve()
        if not overlay_root.is_dir():
            raise SystemExit(f"--extension-overlay directory not found: {overlay_root}")
        for src in sorted(overlay_root.rglob("*")):
            rel = src.relative_to(overlay_root)
            if any(part in skip_names for part in rel.parts) or src.suffix == ".map":
                continue
            if src.is_symlink():
                resolved = src.resolve()
                if not resolved.is_relative_to(overlay_root):
                    raise ValueError(f"Extension overlay symlink escapes root: {src}")
                src = resolved
            if not src.is_file():
                continue
            if rel == Path("collectors.local.js"):
                collector_sources.append(src)
                continue
            dest = target_ext / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)

    if not collector_sources:
        return []
    if len(collector_sources) == 1:
        dest = target_ext / "collectors.local.js"
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(collector_sources[0], dest)
        return ["collectors.local.js"]

    composed_modules: list[tuple[str, str]] = []
    used_names: set[str] = set()
    for idx, src in enumerate(collector_sources, start=1):
        candidate = f"collectors.overlay.{idx}.js"
        suffix = 1
        while candidate in used_names or (target_ext / candidate).exists():
            candidate = f"collectors.overlay.{idx}_{suffix}.js"
            suffix += 1
        used_names.add(candidate)
        shutil.copy2(src, target_ext / candidate)
        composed_modules.append((f"overlay{idx}", candidate))

    import_lines = [
        f'import {ident} from "./{filename}";'
        for ident, filename in composed_modules
    ]
    spread_lines = [f"  ...normalize({ident})," for ident, _ in composed_modules]
    aggregator = "\n".join(
        [
            "// Auto-generated by build_native.py to compose multiple --extension-overlay"
            " collector modules.",
            *import_lines,
            "",
            "const normalize = (value) => (Array.isArray(value) ? value : value ? [value] : []);",
            "",
            "export default [",
            *spread_lines,
            "];",
            "",
        ]
    )
    (target_ext / "collectors.local.js").write_text(aggregator, encoding="utf-8")
    return [filename for _, filename in composed_modules]


def verify_extension_bundle(extension_dir: Path) -> None:
    """Assert core MV3 files (including i18n.js) and all relative ES module imports exist."""
    ext_root = extension_dir.resolve()
    missing_core = [
        name for name in REQUIRED_EXTENSION_FILES if not (ext_root / name).is_file()
    ]
    if missing_core:
        raise RuntimeError(
            "Packaged browser extension is missing required file(s): "
            + ", ".join(missing_core)
        )
    missing_imports: list[str] = []
    for js_file in sorted(ext_root.rglob("*")):
        if not js_file.is_file() or js_file.suffix.lower() not in {".js", ".mjs"}:
            continue
        text = js_file.read_text(encoding="utf-8")
        for match in _LOCAL_ESM_IMPORT_RE.finditer(text):
            specifier = match.group(1)
            resolved = (js_file.parent / specifier).resolve()
            if not resolved.is_relative_to(ext_root) or not resolved.is_file():
                rel_src = js_file.relative_to(ext_root).as_posix()
                missing_imports.append(f"{rel_src} -> {specifier}")
    if missing_imports:
        raise RuntimeError(
            "Packaged browser extension has unresolved ES module import(s): "
            + ", ".join(missing_imports)
        )


def _copy_icons_overlay(overlay_dirs: list[Path], target_icons: Path) -> list[str]:
    copied: list[str] = []
    for raw_dir in overlay_dirs:
        overlay_root = raw_dir.expanduser().resolve()
        if not overlay_root.is_dir():
            raise SystemExit(f"--icons-overlay directory not found: {overlay_root}")
        for src in sorted(overlay_root.iterdir()):
            if src.suffix.lower() != ".svg":
                continue
            if src.is_symlink() or not src.is_file():
                raise ValueError(f"Plugin icon must be a regular SVG file (no symlinks): {src}")
            if not _SAFE_ICON_KEY_RE.fullmatch(src.stem):
                raise ValueError(f"Unsafe plugin icon key: {src.name}")
            target_icons.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, target_icons / src.name)
            copied.append(src.name)
    return copied


def _install_cli_wrapper(dest: Path, extra_commands: list[str]) -> None:
    text = (HERE / "siftark").read_text(encoding="utf-8")
    if extra_commands:
        base_cmds = (
            "version|capabilities|doctor|resources|video|actions|jobs|search|documents|"
            "capture|summary|translate|index|mcp|embeddings|reindex"
        )
        base_usage = (
            "version,capabilities,doctor,resources,video,actions,jobs,search,documents,"
            "capture,summary,translate,index,mcp,embeddings,reindex"
        )
        extras = [cmd for cmd in extra_commands if cmd not in base_cmds.split("|")]
        if extras:
            joined = "|".join([base_cmds, *extras])
            joined_usage = ",".join([base_usage, *extras])
            if f"    {base_cmds}) ;;" not in text or f"{{{base_usage}}}" not in text:
                raise RuntimeError("Unexpected packaging/macos/siftark allowlist format.")
            text = text.replace(f"    {base_cmds}) ;;", f"    {joined}) ;;", 1)
            text = text.replace(f"{{{base_usage}}}", f"{{{joined_usage}}}", 1)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(text, encoding="utf-8")
    dest.chmod(0o755)


def write_sha256sums(artifacts: list[Path]) -> list[Path]:
    """Write ``SHA256SUMS.txt`` next to built DMG/extension ZIP artifacts."""
    by_dir: dict[Path, list[Path]] = {}
    for artifact in artifacts:
        by_dir.setdefault(artifact.parent, []).append(artifact)
    written: list[Path] = []
    for directory, items in sorted(by_dir.items()):
        sums_path = directory / "SHA256SUMS.txt"
        lines = [
            f"{sha256_file(path)}  {path.name}\n"
            for path in sorted(items, key=lambda p: p.name)
        ]
        sums_path.write_text("".join(lines), encoding="utf-8")
        written.append(sums_path)
    return written


def _build_dmg(
    app_bundle: Path,
    dmg_path: Path,
    volume_name: str,
    *,
    sign_identity: str | None = None,
) -> Path:
    dmg_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dmg_path.parent, prefix=".dmg-") as temp:
        stage = Path(temp) / "root"
        stage.mkdir()
        run("ditto", app_bundle, stage / app_bundle.name, cwd=dmg_path.parent)
        # Standard macOS drag-to-Applications symlink inside the read-only DMG image.
        os.symlink(Path("/") / "Applications", stage / "Applications")
        run(
            "hdiutil",
            "create",
            "-volname",
            volume_name,
            "-srcfolder",
            stage,
            "-ov",
            "-format",
            "UDZO",
            dmg_path,
            cwd=dmg_path.parent,
        )
    if sign_identity is not None:
        run(
            *build_codesign_args(
                dmg_path,
                sign_identity=sign_identity,
                hardened_runtime=False,
            ),
            cwd=dmg_path.parent,
        )
        run("codesign", "--verify", "--verbose=2", dmg_path, cwd=dmg_path.parent)
    return dmg_path


def _build_extension_zip(extension_dir: Path, zip_path: Path, *, archive_dir: str) -> Path:
    verify_extension_bundle(extension_dir)
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    top_dir = Path(archive_dir)
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for file_path in sorted(extension_dir.rglob("*")):
            if not file_path.is_file() or file_path.name == ".DS_Store":
                continue
            arcname = (top_dir / file_path.relative_to(extension_dir)).as_posix()
            info = zipfile.ZipInfo(arcname, date_time=(2026, 12, 31, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            zf.writestr(info, file_path.read_bytes())
        for legal_name in EXTENSION_LEGAL_FILES:
            legal_src = PROJECT / legal_name
            arcname = (top_dir / legal_name).as_posix()
            info = zipfile.ZipInfo(arcname, date_time=(2026, 12, 31, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            zf.writestr(info, legal_src.read_bytes())
    return zip_path


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Build Siftark macOS .app bundles, DMG installer, and extension archive.",
        allow_abbrev=False,
    )
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--sample-only", action="store_true")
    parser.add_argument(
        "--allow-dirty", action="store_true", help="Allow building from a dirty tree"
    )
    parser.add_argument(
        "--overwrite-artifacts",
        action="store_true",
        help="Allow overwriting existing --dmg or --extension-zip output archives",
    )
    parser.add_argument(
        "--app-name",
        default=DEFAULT_APP_NAME,
        help="macOS .app bundle display name (default: Siftark)",
    )
    parser.add_argument(
        "--bundle-id",
        default=DEFAULT_BUNDLE_ID,
        help="macOS CFBundleIdentifier (default: app.siftark.desktop)",
    )
    parser.add_argument(
        "--host-name",
        default=DEFAULT_HOST_NAME,
        help="Native Messaging host name (default: app.siftark.clipper)",
    )
    parser.add_argument(
        "--extra-package",
        type=Path,
        action="append",
        default=[],
        help=(
            "Install an extra wheel or Python package directory into the bundled runtime"
            " (repeatable)"
        ),
    )
    parser.add_argument(
        "--extension-overlay",
        type=Path,
        action="append",
        default=[],
        help="Overlay additional files into Contents/Resources/browser/extension/ (repeatable)",
    )
    parser.add_argument(
        "--icons-overlay",
        type=Path,
        action="append",
        default=[],
        help="Copy plugin <key>.svg files into Contents/Resources/plugins/icons/ (repeatable)",
    )
    parser.add_argument(
        "--overlay-repo",
        type=Path,
        default=None,
        help="Optional overlay Git repository path recorded in VERSION.json",
    )
    parser.add_argument(
        "--sign-identity",
        default=None,
        help=(
            "Optional macOS codesign identity (e.g. 'Developer ID Application: ...') "
            "enabling hardened runtime (--options runtime --timestamp); "
            "defaults to local ad-hoc signing ('-')"
        ),
    )
    parser.add_argument(
        "--entitlements",
        type=Path,
        default=None,
        help="Optional entitlements plist path passed to codesign when --sign-identity is set",
    )
    parser.add_argument(
        "--dmg",
        action="store_true",
        help="Package the main .app bundle into a compressed UDZO .dmg",
    )
    parser.add_argument(
        "--dmg-out",
        type=Path,
        default=None,
        help="Explicit output path for the .dmg (implies --dmg)",
    )
    parser.add_argument(
        "--extension-zip",
        action="store_true",
        help="Package the browser extension into a ZIP archive",
    )
    parser.add_argument(
        "--extension-zip-out",
        type=Path,
        default=None,
        help="Explicit output path for the extension ZIP (implies --extension-zip)",
    )
    model = parser.add_mutually_exclusive_group()
    model.add_argument(
        "--without-embeddings",
        action="store_true",
        help="Build lean bundle without offline embedding weights (default)",
    )
    model.add_argument(
        "--with-embeddings",
        "--download-embeddings",
        dest="download_embeddings",
        action="store_true",
        help="Download and bundle the pinned offline Qwen3 embedding weights",
    )
    model.add_argument(
        "--embedding-cache",
        type=Path,
        help="Bundle a pre-downloaded verified offline Qwen3 embedding snapshot",
    )
    args = parser.parse_args()

    app_name = args.app_name.strip()
    if not app_name or "/" in app_name or app_name in (".", ".."):
        parser.error(f"Invalid --app-name: {args.app_name!r}")
    if not _SAFE_DNS_ID_RE.fullmatch(args.bundle_id):
        parser.error(f"Invalid --bundle-id: {args.bundle_id!r}")
    if not is_valid_host_name(args.host_name):
        parser.error(
            f"Invalid --host-name: {args.host_name!r} "
            "(expected lowercase dot-separated ASCII/digits/underscores, <=128 chars)"
        )
    try:
        sign_identity = normalize_sign_identity(args.sign_identity)
    except ValueError as exc:
        parser.error(str(exc))
    entitlements_path: Path | None = None
    if args.entitlements is not None:
        if sign_identity is None:
            parser.error("--entitlements requires a non-ad-hoc --sign-identity.")
        entitlements_path = args.entitlements.expanduser().resolve()
        if not entitlements_path.is_file():
            raise SystemExit(f"--entitlements file not found: {entitlements_path}")
    if args.sample_only and (args.embedding_cache or args.download_embeddings):
        parser.error("Sample-only bundle uses keyword search and does not bundle embeddings.")

    build_dmg = args.dmg or args.dmg_out is not None
    build_ext_zip = args.extension_zip or args.extension_zip_out is not None
    if args.sample_only and (build_dmg or build_ext_zip):
        parser.error("--dmg and --extension-zip require the full app build (not --sample-only).")

    version, build = read_bundle_version(NATIVE / "Cargo.toml")
    default_out = (
        (PROJECT / "dist" / f"Siftark-{version}")
        if app_name == DEFAULT_APP_NAME
        else (PROJECT / "dist" / f"{app_name}-{version}")
    )
    out = args.out.expanduser().resolve() if args.out is not None else default_out.resolve()

    dmg_target, ext_zip_target, ext_archive_dir = resolve_archive_targets(
        out=out,
        version=version,
        app_name=app_name,
        host_name=args.host_name,
        has_extension_overlay=bool(args.extension_overlay),
        build_dmg=build_dmg,
        dmg_out=args.dmg_out,
        build_ext_zip=build_ext_zip,
        ext_zip_out=args.extension_zip_out,
        overwrite_artifacts=args.overwrite_artifacts,
    )

    out.mkdir(parents=True, exist_ok=True)

    meta = git_release_metadata(PROJECT)
    if meta["dirty"] and not args.allow_dirty:
        raise SystemExit(
            "Working tree has uncommitted changes; commit first or pass --allow-dirty for previews."
        )
    overlay_meta: dict[str, str | bool] | None = None
    if args.overlay_repo is not None:
        overlay_repo = args.overlay_repo.expanduser().resolve()
        if not overlay_repo.is_dir():
            raise SystemExit(f"--overlay-repo directory not found: {overlay_repo}")
        overlay_meta = git_release_metadata(overlay_repo)
        if overlay_meta["dirty"] and not args.allow_dirty:
            raise SystemExit(
                "Overlay repository has uncommitted changes; commit first or pass --allow-dirty."
            )
    built_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    demo_name = f"{app_name} Demo"
    names = [demo_name] if args.sample_only else [demo_name, app_name]
    for name in names:
        if (out / f"{name}.app").exists():
            raise SystemExit(f"{name}.app already exists; choose a fresh directory via --out.")
    extension_dir = out / "Siftark Clipper"
    if not args.sample_only and extension_dir.exists():
        raise SystemExit(
            f"{extension_dir.name} already exists; choose a fresh directory via --out."
        )
    version_manifest = out / "VERSION.json"
    if version_manifest.exists():
        raise SystemExit("VERSION.json already exists; choose a fresh directory via --out.")

    icon = HERE / "AppIcon.icns"
    if not icon.is_file():
        raise SystemExit(f"Missing macOS AppIcon.icns at {icon}")
    for legal_name in LEGAL_RESOURCE_FILES:
        if not (PROJECT / legal_name).is_file():
            raise SystemExit(f"Missing required legal notice file: {PROJECT / legal_name}")

    snapshot = None
    if args.embedding_cache:
        snapshot = (
            args.embedding_cache.expanduser()
            / offline_model.FOLDER
            / "snapshots"
            / offline_model.REVISION
        )
    elif args.download_embeddings:
        snapshot = offline_model.download()

    run("cargo", "build", "--release", "--locked", cwd=NATIVE, env=_cargo_release_env())
    binary = Path(os.environ.get("CARGO_TARGET_DIR", "target")) / "release" / "siftark-desktop"
    if not binary.is_absolute():
        binary = NATIVE / binary
    if not binary.is_file():
        raise SystemExit(f"Expected compiled Rust binary at {binary}")

    with tempfile.TemporaryDirectory(dir=out, prefix=".native-") as temp:
        staging = Path(temp)
        bundle_runtime(staging / "runtime", staging, args.extra_package)
        plugin_info = inspect_staged_plugins(
            staging / "runtime",
            staging,
            strict_extra_packages=bool(args.extra_package),
        )

        apps_manifest: dict[str, dict[str, object]] = {}
        copied_icons: list[str] = []
        for name in names:
            demo = name == demo_name
            bundle = staging / f"{name}.app"
            contents = bundle / "Contents"
            resources = contents / "Resources"
            resources.mkdir(parents=True)
            (contents / "MacOS").mkdir()
            exe = "SiftarkDemo" if demo else "Siftark"
            bundle_id = f"{args.bundle_id}.demo" if demo else args.bundle_id
            info = {
                "CFBundleDevelopmentRegion": "en",
                "CFBundlePackageType": "APPL",
                "CFBundleInfoDictionaryVersion": "6.0",
                "CFBundleIconFile": "AppIcon",
                "LSApplicationCategoryType": "public.app-category.productivity",
                "LSMinimumSystemVersion": "14.0",
                "NSHighResolutionCapable": True,
                "CFBundleName": name,
                "CFBundleDisplayName": name,
                "CFBundleExecutable": exe,
                "CFBundleIdentifier": bundle_id,
                "CFBundleVersion": build,
                "CFBundleShortVersionString": version,
                "SiftarkGitCommit": meta["commit"],
                "SiftarkBuildDate": built_at,
                "SiftarkNativeHost": args.host_name,
                "NSPrincipalClass": "NSApplication",
            }
            (contents / "Info.plist").write_bytes(plistlib.dumps(info))
            shutil.copy2(binary, contents / "MacOS" / exe)
            shutil.copy2(icon, resources / icon.name)
            for legal_name in LEGAL_RESOURCE_FILES:
                shutil.copy2(PROJECT / legal_name, resources / legal_name)
            shutil.copytree(staging / "runtime", resources / "runtime", symlinks=True)
            if args.icons_overlay:
                copied_icons = _copy_icons_overlay(
                    args.icons_overlay, resources / "plugins" / "icons"
                )
            if not demo:
                _install_cli_wrapper(resources / "bin" / "siftark", plugin_info["cli_commands"])
                browser = resources / "browser"
                ext_target = browser / "extension"
                shutil.copytree(
                    PROJECT / "browser-extension",
                    ext_target,
                    ignore=shutil.ignore_patterns(".DS_Store", "*.map", "node_modules"),
                )
                if args.extension_overlay:
                    _copy_extension_overlay(args.extension_overlay, ext_target)
                if args.host_name != DEFAULT_HOST_NAME:
                    (ext_target / "host_config.js").write_text(
                        f"export const HOST_NAME = {json.dumps(args.host_name)};\n",
                        encoding="utf-8",
                    )
                verify_extension_bundle(ext_target)
                host_dest = browser / "host"
                shutil.copy2(HERE / "browser-host", host_dest)
                host_dest.chmod(0o755)
                for launcher_name in plugin_info["launchers"]:
                    extra_host = browser / launcher_name
                    shutil.copy2(HERE / "browser-host", extra_host)
                    extra_host.chmod(0o755)
            if not demo and snapshot is not None:
                offline_model.bundle(snapshot, resources / "embeddings")
            _sign_bundle(
                bundle,
                sign_identity=sign_identity,
                entitlements=entitlements_path,
            )
            _assert_no_host_path_leaks(bundle)
            apps_manifest[f"{name}.app"] = {
                "bundle_id": bundle_id,
                "executable": exe,
                "executable_sha256": sha256_file(contents / "MacOS" / exe),
                "codesign_verified": True,
                "signing_mode": "developer_id" if sign_identity is not None else "ad_hoc",
            }

        if not args.sample_only:
            packaged = staging / f"{app_name}.app" / "Contents/Resources/browser/extension"
            shutil.copytree(packaged, staging / extension_dir.name)

        dmg_artifact: dict[str, object] | None = None
        if dmg_target is not None:
            _build_dmg(
                staging / f"{app_name}.app",
                dmg_target,
                app_name,
                sign_identity=sign_identity,
            )
            dmg_artifact = {
                "file": dmg_target.name,
                "bytes": dmg_target.stat().st_size,
                "sha256": sha256_file(dmg_target),
            }
            print(dmg_target)

        ext_zip_artifact: dict[str, object] | None = None
        if ext_zip_target is not None:
            _build_extension_zip(
                staging / extension_dir.name, ext_zip_target, archive_dir=ext_archive_dir
            )
            ext_zip_artifact = {
                "file": ext_zip_target.name,
                "bytes": ext_zip_target.stat().st_size,
                "sha256": sha256_file(ext_zip_target),
            }
            print(ext_zip_target)

        built_archives: list[Path] = []
        if dmg_target is not None:
            built_archives.append(dmg_target)
        if ext_zip_target is not None:
            built_archives.append(ext_zip_target)
        sha256sums_paths = write_sha256sums(built_archives) if built_archives else []
        for sums_path in sha256sums_paths:
            print(sums_path)

        manifest = build_version_manifest(
            version=version,
            build=build,
            app_name=app_name,
            bundle_id=args.bundle_id,
            host_name=args.host_name,
            meta=meta,
            overlay_meta=overlay_meta,
            built_at=built_at,
            embeddings_revision=offline_model.REVISION if snapshot is not None else None,
            sign_identity=sign_identity,
            plugin_info=plugin_info,
            copied_icons=copied_icons,
            apps_manifest=apps_manifest,
            dmg_artifact=dmg_artifact,
            ext_zip_artifact=ext_zip_artifact,
            sha256sums_paths=sha256sums_paths,
        )
        (staging / "VERSION.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        if not args.sample_only:
            (staging / extension_dir.name).rename(extension_dir)
        for name in names:
            destination = out / f"{name}.app"
            (staging / destination.name).rename(destination)
            print(destination)
        (staging / "VERSION.json").rename(version_manifest)


if __name__ == "__main__":
    main()
