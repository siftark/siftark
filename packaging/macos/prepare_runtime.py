"""Verify the staged interpreter and cache only its desktop and Agent imports.

The signed application is read-only at runtime. Keep the source and check its
hash on each load so a relocated bundle never depends on source timestamps.
"""

from __future__ import annotations

import importlib.metadata
import py_compile
import sys
from pathlib import Path

FORBIDDEN_DISTRIBUTIONS = frozenset({"pywebview", "webview", "pyobjc", "pyobjc-core"})
FORBIDDEN_PREFIXES = ("pyobjc-framework-",)
FORBIDDEN_SITE_ENTRIES = frozenset({"webview", "objc", "AppKit", "Foundation", "WebKit"})


def _verify_no_legacy_gui_deps(runtime: Path) -> None:
    for dist in importlib.metadata.distributions():
        name = (dist.metadata.get("Name") or "").strip().lower()
        if name in FORBIDDEN_DISTRIBUTIONS or name.startswith(FORBIDDEN_PREFIXES):
            raise RuntimeError(f"Bundled runtime must not contain legacy GUI package: {name}")
    version = f"python{sys.version_info.major}.{sys.version_info.minor}"
    site_packages = runtime / "lib" / version / "site-packages"
    for entry in FORBIDDEN_SITE_ENTRIES:
        if (site_packages / entry).exists() or (site_packages / f"{entry}.py").exists():
            raise RuntimeError(f"Bundled runtime must not contain legacy module: {entry}")


def main() -> None:
    runtime = Path(sys.prefix).resolve()
    if runtime != Path(sys.argv[1]).resolve() or not sys.flags.isolated:
        raise SystemExit("Please invoke with the staged standalone interpreter.")
    _verify_no_legacy_gui_deps(runtime)

    import siftark
    import siftark.desktop.bridge  # noqa: F401

    unwanted = {"PIL.Image", "webview", "objc", "AppKit", "uvicorn", "fastembed"}
    if unwanted.intersection(sys.modules):
        raise RuntimeError("Startup loaded unwanted image, legacy web, or embedding modules.")
    if not Path(siftark.__file__).resolve().is_relative_to(runtime):
        raise RuntimeError("Staged runtime resolved package sources outside the bundle.")

    # The first sample library uses the same local SDK as a real conversation.
    import pydantic_ai_harness  # noqa: F401
    import sqlite_vec  # noqa: F401

    import siftark.agent.runtime  # noqa: F401

    sources = {
        Path(filename).resolve()
        for module in tuple(sys.modules.values())
        if module is not sys.modules["__main__"]
        and (filename := getattr(module, "__file__", None))
        and filename.endswith(".py")
    }
    for source in sorted(sources):
        relative = source.relative_to(runtime)
        py_compile.compile(
            str(source),
            dfile=f"runtime/{relative}",
            doraise=True,
            invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH,
        )
    print(f"Precompiled {len(sources)} startup and agent modules.")


if __name__ == "__main__":
    main()
