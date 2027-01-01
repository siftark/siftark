"""Install only the selected Chromium browser's per-user Native Messaging manifest."""

from __future__ import annotations

import json
import os
import plistlib
import shutil
import sys
import tempfile
from dataclasses import dataclass
from filecmp import cmp
from pathlib import Path

from siftark.desktop.bookmark_setup import (
    CORE_BROWSERS,
    Client,
    browser_clients,
    safe_plugin_browser_clients,
)
from siftark.desktop.native_host import (
    HOST_NAME,
    active_host_name,
    active_origin,
    is_valid_host_name,
)
from siftark.plugins import BrowserClientSpec
from siftark.service.backup import BackupWindowTimeout
from siftark.service.config import LibraryConfig, default_config

CLIENT_DIRS: dict[str, str] = {spec.id: spec.app_support_relpath for spec in CORE_BROWSERS}
LAUNCHERS: dict[str, str] = {spec.id: spec.launcher_name for spec in CORE_BROWSERS}

BUNDLE_ID = "app.siftark.desktop"


def _app_support_root() -> Path:
    return Path.home() / "Library/Application Support"


def _client_spec(client: Client) -> BrowserClientSpec:
    specs = browser_clients()
    if client not in specs:
        raise RegistrationError(f"不支持的浏览器类型：{client}")
    return specs[client]


def preferred_client() -> Client:
    """Pick the preferred installed Chromium browser (plugin preferred first, then OSS)."""
    support = _app_support_root()
    for spec in safe_plugin_browser_clients():
        if spec.preferred and (support / spec.app_support_relpath).is_dir():
            return spec.id
    for spec in CORE_BROWSERS:
        if (support / spec.app_support_relpath).is_dir():
            return spec.id
    return "chrome"


def available_browser_options() -> list[dict[str, str]]:
    """Return ordered browser options ``[{id, name}]`` for the desktop UI selector."""
    support = _app_support_root()
    plugin_specs = safe_plugin_browser_clients()
    ordered: list[BrowserClientSpec] = []
    seen: set[str] = set()
    for spec in plugin_specs:
        if spec.preferred and (support / spec.app_support_relpath).is_dir():
            ordered.append(spec)
            seen.add(spec.id)
    for spec in CORE_BROWSERS:
        if spec.id not in seen:
            ordered.append(spec)
            seen.add(spec.id)
    for spec in plugin_specs:
        if spec.id not in seen:
            ordered.append(spec)
            seen.add(spec.id)
    return [{"id": spec.id, "name": spec.display_name} for spec in ordered]


class RegistrationError(Exception):
    """A safe, user-facing setup error."""


@dataclass(frozen=True, slots=True)
class BrowserLink:
    host: Path
    extension: Path
    manifest: Path
    client: Client = "chrome"
    launcher_name: str = "host"
    host_name: str = HOST_NAME

    @property
    def expected(self) -> dict:
        return {
            "name": self.host_name,
            "description": "Siftark Native Messaging Host",
            "path": str(self.host),
            "type": "stdio",
            "allowed_origins": [active_origin()],
        }

    def same_extension(self) -> bool:
        """Never direct a browser into the signed .app or a mismatched unpacked folder."""
        source = self.host.parent / "extension"
        if self.extension.is_symlink() or not self.extension.is_dir():
            return False
        expected_files: set[Path] = set()
        try:
            for file in source.rglob("*"):
                rel = file.relative_to(source)
                other = self.extension / rel
                if file.is_symlink() or other.is_symlink():
                    return False
                if file.is_file():
                    expected_files.add(rel)
                    if not other.is_file() or not cmp(file, other, shallow=False):
                        return False
            for file in self.extension.rglob("*"):
                if file.is_symlink():
                    return False
                if file.is_file():
                    rel = file.relative_to(self.extension)
                    if rel.name == ".DS_Store":
                        continue
                    if rel not in expected_files:
                        return False
        except OSError:
            return False
        return True

    def state(self) -> str:
        if self.manifest.is_symlink() or self.manifest.parent.is_symlink():
            return "conflict"
        try:
            if self.manifest.stat().st_size > 8192 or not self.manifest.is_file():
                return "conflict"
            current = json.loads(self.manifest.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return "available"
        except (OSError, ValueError):
            return "conflict"
        if current == self.expected:
            return "registered" if self.same_extension() else "available"
        if isinstance(current, dict):
            path = current.get("path")
            if (
                isinstance(path, str)
                and path.endswith(f".app/Contents/Resources/browser/{self.launcher_name}")
                and current == {**self.expected, "path": path}
            ):
                return "moved"
        return "conflict"

    def register(self, *, reconnect: bool = False) -> None:
        state = self.state()
        if state == "registered":
            return
        if state != "available" and not (state == "moved" and reconnect):
            raise RegistrationError("已存在其他接收程序配置，未覆盖。")
        if not self.extension.exists() and not self.extension.is_symlink():
            shutil.copytree(self.host.parent / "extension", self.extension)
        if not self.same_extension():
            raise RegistrationError("现有扩展目录与安装包不一致，未覆盖。请使用新版随附的扩展。")
        if self.state() == "registered":
            return
        directory = self.manifest.parent
        directory.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=directory, prefix=".siftark-", delete=False
        ) as output:
            scratch = Path(output.name)
            json.dump(self.expected, output, ensure_ascii=False, indent=2)
        try:
            if state == "moved" and self.state() == state:
                os.replace(scratch, self.manifest)
            else:
                # The first installation is always create-only, including racing installers.
                os.link(scratch, self.manifest)
        finally:
            scratch.unlink(missing_ok=True)
        if self.state() != "registered":
            raise RegistrationError("未能核对浏览器接收程序，请重新连接。")


def _resolve_bundle_host_name(info: object) -> str | None:
    """Validate running bundle Info.plist and return its Native Messaging host name.

    Accepts official ``app.siftark.desktop`` bundles (falling back to ``HOST_NAME`` when
    ``SiftarkNativeHost`` is omitted) as well as custom ``--bundle-id`` / ``--host-name``
    builds that declare a validated ``SiftarkNativeHost`` in ``Info.plist``.
    """
    if not isinstance(info, dict):
        return None
    bundle_id = info.get("CFBundleIdentifier")
    if isinstance(bundle_id, str) and bundle_id.endswith(".demo"):
        return None
    raw_host = info.get("SiftarkNativeHost")
    if raw_host is not None:
        return str(raw_host) if is_valid_host_name(raw_host) else None
    if bundle_id == BUNDLE_ID:
        return HOST_NAME
    return None


def installed_link(
    cfg: LibraryConfig, *, sample: bool = False, client: Client = "chrome"
) -> BrowserLink | None:
    del cfg  # Any user-configured non-sample library root is supported.
    if sample or sys.platform != "darwin":
        return None
    specs = browser_clients()
    spec = specs.get(client)
    if spec is None:
        return None
    executable = Path(sys.executable).resolve()
    if executable.parent.parent.name != "runtime":
        return None
    resources = executable.parents[2]
    try:
        info = plistlib.loads((resources.parent / "Info.plist").read_bytes())
    except (OSError, plistlib.InvalidFileException):
        return None
    host_name = _resolve_bundle_host_name(info)
    if host_name is None:
        return None
    browser_dir = resources / "browser"
    launcher = spec.launcher_name
    host = browser_dir / launcher
    extension = browser_dir / "extension"
    if (
        not host.is_file()
        or not os.access(host, os.X_OK)
        or not (extension / "manifest.json").is_file()
    ):
        return None
    support = _app_support_root()
    folder = support / spec.app_support_relpath / "NativeMessagingHosts"
    manifest = folder / f"{host_name}.json"
    beside = resources.parents[2] / "Siftark Clipper"
    shipped = BrowserLink(host, beside, manifest, client, launcher, host_name)
    if shipped.same_extension():
        return shipped
    version = info.get("CFBundleShortVersionString") or "0.1.1"
    app_dir = "Siftark" if host_name == HOST_NAME else host_name
    unpacked = support / app_dir / spec.display_name / version / "Siftark Clipper"
    return BrowserLink(host, unpacked, manifest, client, launcher, host_name)


def register_local(
    cfg: LibraryConfig,
    *,
    sample: bool = False,
    reconnect: bool = False,
    client: Client = "chrome",
) -> dict:
    spec = _client_spec(client)
    link = installed_link(cfg, sample=sample, client=client)
    if not link:
        raise RegistrationError(f"请使用正式版 Siftark 应用连接 {spec.display_name}。")
    try:
        link.register(reconnect=reconnect)
    except OSError as exc:
        raise RegistrationError(
            f"无法写入本机 {spec.display_name} 配置，请检查用户目录权限。"
        ) from exc
    return {"message": f"本机接收程序已登记。请在 {spec.display_name} 中加载 Siftark 扩展。"}


def _manifest_looks_registered(manifest: Path, host_name: str, launcher_name: str) -> bool:
    if manifest.is_symlink() or manifest.parent.is_symlink():
        return False
    try:
        st = manifest.stat()
        if not manifest.is_file() or st.st_size > 8192:
            return False
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    if data.get("name") != host_name or data.get("type") != "stdio":
        return False
    path = data.get("path")
    if not isinstance(path, str) or not path or not path.endswith(f"/{launcher_name}"):
        return False
    origins = data.get("allowed_origins")
    return isinstance(origins, list) and active_origin() in origins


def browser_host_status(host_name: str | None = None) -> dict[str, str]:
    """Read-only summary of Native Messaging manifests across all registered browsers."""
    resolved_host = (
        host_name if (host_name and is_valid_host_name(host_name)) else active_host_name()
    )
    support = _app_support_root()
    statuses: dict[str, str] = {}
    for spec in browser_clients().values():
        manifest = (
            support / spec.app_support_relpath / "NativeMessagingHosts" / f"{resolved_host}.json"
        )
        if manifest.is_symlink() or manifest.exists():
            statuses[spec.id] = (
                "registered"
                if _manifest_looks_registered(manifest, resolved_host, spec.launcher_name)
                else "conflict"
            )
        elif (support / spec.app_support_relpath).is_dir():
            statuses[spec.id] = "detected"
        else:
            statuses[spec.id] = "not_installed"
    return statuses


if __name__ == "__main__":
    argv = sys.argv[1:]
    if len(argv) == 2 and argv[0] == "--register":
        try:
            print(register_local(default_config(), client=argv[1])["message"])
        except RegistrationError as error:
            raise SystemExit(str(error)) from None
    elif argv == ["--register-chrome"]:
        try:
            print(register_local(default_config(), client="chrome")["message"])
        except RegistrationError as error:
            raise SystemExit(str(error)) from None
    elif argv and argv[0] == "--prepare-x-bookmarks" and len(argv) in (1, 2):
        from siftark.desktop.bookmark_setup import prepare

        target: Client = argv[1] if len(argv) == 2 else "chrome"
        try:
            spec = _client_spec(target)
        except RegistrationError as error:
            raise SystemExit(str(error)) from None
        link = installed_link(default_config(), client=target)
        if not link or link.state() != "registered":
            raise SystemExit(f"请先登记正式版 Siftark 的 {spec.display_name} 接收程序。")
        try:
            prepare(target)
        except (ValueError, OSError, BackupWindowTimeout):
            raise SystemExit("未更改本机已有设置，请直接在扩展中检查开关。") from None
        print("等待首次加载扩展。加载后将开启自动收录和补收，只保存链接和页面可见文字。")
    else:
        allowed = "|".join(browser_clients())
        raise SystemExit(f"用法：--register <{allowed}> 或 --prepare-x-bookmarks [浏览器 ID]")
