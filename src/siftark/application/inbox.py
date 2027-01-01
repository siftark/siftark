"""Explicit feed preview, subscription management and OPML import."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

from pydantic import Field

from siftark.application.collection import CollectionError, check_links
from siftark.application.workspace import Workspace
from siftark.policy import NetworkGuard
from siftark.service import subscriptions as lists

EXAMPLE = "https://journal.example/feed.xml"


def _example_feed() -> dict:
    return {
        "title": "城市来信 · 示例",
        "skipped": 0,
        "items": [
            {
                "url": "https://journal.example/tide",
                "title": "在潮水退去以后",
                "summary": "河岸边小小的石阶，记录着水位每天的变化。",
                "date": "",
            },
            {
                "url": "https://journal.example/clock",
                "title": "把钟放在书桌背后",
                "summary": "时间从视线里移开后，阅读的节奏会发生什么变化？",
                "date": "",
            },
        ],
    }


Address = Annotated[str, Field(max_length=4096)]


def subscriptions(workspace: Workspace) -> dict:
    root = workspace.service.cfg.library_root
    sources = lists.read_sources(root)
    return {"sources": sources, "path": str(root / lists.FILENAME) if sources else None}


def preview_feed(workspace: Workspace, url: Address) -> dict:
    from siftark.adapters.web.syndication import FeedError, read_index

    if workspace.sample:
        if url != EXAMPLE:
            raise CollectionError("体验库只演示内置订阅，不读取外部目录。")
        feed = _example_feed()
    else:
        service = workspace.service
        lists.source(url, "")
        try:
            feed = read_index(url, NetworkGuard(service.policy), service.transport)
        except FeedError as exc:
            raise CollectionError(str(exc)) from None
    items = feed["items"]
    rows = check_links(workspace, [item["url"] for item in items])
    feed["items"] = [
        {**item, **row}
        for item, row in zip(items, rows, strict=True)
        if row["status"] not in ("invalid", "duplicate", "removed")
    ]
    feed["skipped"] += len(items) - len(feed["items"])
    feed.update(url=url, fetched=datetime.now().strftime("%m-%d %H:%M"))
    return feed


def follow_feed(
    workspace: Workspace, url: Address, title: Annotated[str, Field(max_length=300)], follow: bool
) -> dict:
    feed = lists.source(url, title)
    if workspace.sample and url != EXAMPLE:
        raise CollectionError("体验库只演示内置订阅，不读取外部目录。")
    if follow:
        count, _ = lists.update(workspace.service, [feed])
        message = "已订阅。点刷新时才会查看新文章。" if count else "已在订阅中。"
    else:
        lists.update(workspace.service, [], remove=url)
        message = "已移出订阅。已收藏的文章仍然保留。"
    return {**subscriptions(workspace), "message": message}


def import_feeds(workspace: Workspace, file: str) -> dict:
    if workspace.sample:
        raise CollectionError("请在完整版中导入个人订阅清单。")
    items, skipped = lists.import_file(file)
    if not items:
        raise CollectionError("清单里没有可用的公开订阅。原清单未更改。")
    count, _ = lists.update(workspace.service, items)
    return {
        **subscriptions(workspace),
        "message": (
            f"新增 {count} 个订阅，重复 {len(items) - count} 个，跳过 {skipped} 个。未联网。"
        ),
    }
