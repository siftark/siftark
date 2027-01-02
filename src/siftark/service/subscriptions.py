"""A portable, library-owned OPML list. No passwords, items, cookies or automatic requests."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import urlsplit

from lxml import etree

from siftark.export.public_text import safe_text
from siftark.identity import is_file_link_url
from siftark.identity.public import public_link
from siftark.objects import atomic_write_bytes
from siftark.paths import default_secrets_dir as paths_default_secrets_dir
from siftark.policy.secrets import default_secrets_dir as active_secrets_dir

FILENAME = "siftark-subscriptions.opml"
MAX_SOURCES = 250
_LIMIT = 2 * 1024 * 1024


class SubscriptionError(ValueError):
    """Only report public instructions, even for invalid or inaccessible local files."""


def source(url: str, title: str) -> dict:
    if not public_link(url) or is_file_link_url(url) or "#" in url:
        raise SubscriptionError("只支持公开 RSS 或 Atom 地址，请移除登录参数或片段。")
    name = safe_text(" ".join(title.split()))[:100].strip() or urlsplit(url).hostname
    if not name or not all(c.isprintable() for c in name):
        raise SubscriptionError("订阅源标题无效，请检查后重试。")
    return {"title": name, "url": url}


def _encode(items: list[dict]) -> bytes:
    root = etree.Element("opml", version="2.0")
    etree.SubElement(etree.SubElement(root, "head"), "title").text = "Siftark Subscriptions"
    body = etree.SubElement(root, "body")
    for item in items:
        etree.SubElement(body, "outline", text=item["title"], type="rss", xmlUrl=item["url"])
    data = etree.tostring(root, xml_declaration=True, encoding="utf-8", pretty_print=True)
    if len(data) > _LIMIT or len(items) > MAX_SOURCES:
        raise SubscriptionError("订阅清单最多 250 个源、2 MiB。这次没有更改。")
    return data


def _read(path: Path) -> bytes:
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > _LIMIT:
            raise SubscriptionError("请选择 2 MiB 以内的普通 OPML 文件。")
        with path.open("rb") as file:
            data = file.read(_LIMIT + 1)
    except OSError:
        raise SubscriptionError("无法读取订阅清单，请检查文件是否可用。") from None
    if len(data) > _LIMIT:
        raise SubscriptionError("订阅文件超过 2 MiB。")
    return data


def _parse(data: bytes) -> tuple[list[dict], int]:
    parser = etree.XMLParser(
        resolve_entities=False, load_dtd=False, no_network=True, huge_tree=False, recover=False
    )
    try:
        root = etree.fromstring(data, parser=parser)
    except (etree.XMLSyntaxError, ValueError):
        raise SubscriptionError("无法识别 OPML 内容，原订阅清单保持不变。") from None
    if (
        root.tag != "opml"
        or root.getroottree().docinfo.doctype
        or (body := root.find("body")) is None
    ):
        raise SubscriptionError("只接受不含 DTD 的 OPML 订阅清单。")
    sources = []
    skipped = 0
    for entry in body.iter("outline"):
        url = None
        for attr_name, attr_val in entry.attrib.items():
            if attr_name.lower() == "xmlurl":
                url = attr_val
                break
        if url is None:
            continue
        try:
            sources.append(source(url.strip(), entry.get("title") or entry.get("text") or ""))
        except SubscriptionError:
            skipped += 1
        if len(sources) > MAX_SOURCES or skipped > 1000:
            raise SubscriptionError("清单过大，请每次导入不超过 250 个订阅。")
    return sources, skipped


def read_sources(root: Path) -> list[dict]:
    path = root / FILENAME
    if not path.exists() and not path.is_symlink():
        return []
    data = _read(path)
    sources, dropped = _parse(data)
    if dropped or len({s["url"] for s in sources}) != len(sources):
        raise SubscriptionError("本地订阅清单含无效或重复条目。请另存为 OPML 后重新导入。")
    return sources


def import_file(file: str) -> tuple[list[dict], int]:
    path = Path(file)
    if not path.is_absolute() or path.suffix.lower() != ".opml":
        raise SubscriptionError("请选择可访问的 OPML 文件。")
    resolved = path.resolve()
    confined_roots = (
        (Path.home() / ".secrets").resolve(),
        paths_default_secrets_dir().resolve(),
        active_secrets_dir().resolve(),
    )
    if any(resolved.is_relative_to(root) for root in confined_roots):
        raise SubscriptionError("请选择可访问的 OPML 文件。")
    return _parse(_read(path))


def update(service, additions: list[dict], *, remove: str | None = None) -> tuple[int, int]:
    """Serialize all clients using the existing catalog lock and backup pause window."""
    root = service.cfg.library_root
    with service.catalog_connection() as db:
        db.execute("BEGIN IMMEDIATE")
        current = read_sources(root)
        entries = {s["url"]: s for s in current if s["url"] != remove}
        for item in additions:
            entries.setdefault(item["url"], item)
        items = list(entries.values())
        if items != current:
            data = _encode(items)
            try:
                atomic_write_bytes(root / FILENAME, data)
            except OSError:
                raise SubscriptionError("无法保存订阅清单，请检查库目录权限。") from None
        return len(items) - len(current), len(items)
