"""Unmodified extension, opt-in prepared before this throwaway profile is created."""

import json
import time
from pathlib import Path

from chromium_flow import URL, card, click, dbrows, pages, posts, timeline, visible
from selenium.webdriver.support.ui import WebDriverWait

HISTORY = "https://x.com/i/history"
TABS = """
<main><h2 role="heading">历史</h2><div role="tablist">
<a role="tab" aria-selected="true" href="/i/history">书签</a>
<a role="tab" aria-selected="false" href="/i/history/likes">喜欢</a></div>
<h1 role="heading">书签</h1>"""
ARTICLE = """
<section data-testid="twitterArticleReadView">
<div data-testid="twitter-article-title">重新整理一张旧地图</div>
<div data-testid="twitterArticleRichTextView">
<div data-testid="longformRichTextComponent" contenteditable="false">
<div data-block="true">沿着河流往北。</div>
<div data-block="true"><div data-testid="User-Name">不收作者操作区</div></div>
<div data-block="true"><article data-testid="tweet">
<a href="/stranger/status/465"><time>3:09</time></a>
<div data-testid="tweetText">嵌入帖不能成为正文</div></article></div>
<div data-block="true" hidden>隐藏段落</div>
<div data-block="true"><div data-testid="longformRichTextComponent">
<div data-block="true">内嵌文章内容</div></div></div>
<div data-block="true">从石桥回家。<span role="button">操作</span></div>
</div></div></section>"""


def expanded(number, body):
    return card(number, marked=True).replace(
        f'<div data-testid="tweetText">阅读，整理与重新发现 · {number}</div>', body
    )


def enrolled_flow(driver, exe, results):
    wait = WebDriverWait(driver, 14, poll_frequency=0.2)
    receipt = Path.home() / "Library/Application Support/Siftark/Chrome/x-bookmarks-setup.json"
    driver.get(URL)
    wait.until(lambda d: visible(d, "connection").text == "本机已连接")
    wait.until(lambda _: json.loads(receipt.read_text())["state"] == "confirmed")
    assert visible(driver, "sync").is_selected()
    assert visible(driver, "catch-up").is_selected()
    assert visible(driver, "method").get_attribute("value") == "visible"
    assert len(driver.window_handles) == 1
    results.append("fresh install claims once and confirms both switches with visible text")

    home = "https://x.com/home"
    pages[home] = timeline()
    driver.get(home)
    click(driver, "button-101")
    wait.until(lambda _: "101" in posts())
    assert dbrows("SELECT text FROM documents") == [("阅读，整理与重新发现 · 101",)]
    results.append("verified click reaches the local library without touching settings")

    cover = '<div data-testid="article-cover-image">仅预览</div>'
    pages[HISTORY] = (
        TABS + card(411, marked=True) + card(412) + expanded(413, cover)
        + "<aside>" + card(414, marked=True) + "</aside></main>"
    )
    driver.get(HISTORY)
    wait.until(lambda _: "413" in posts())
    assert posts() == ["101", "411", "413"]
    assert dbrows("SELECT count(*) FROM captures WHERE coverage_mode='metadata_only'") == [(1,)]
    assert not dbrows("SELECT text FROM documents WHERE text LIKE '%预览%'")
    results.append("X History bookmarks import once and leave a preview as link only")

    for name, tabs in (
        ("liked", TABS.replace("书签", "喜欢")),
        ("stale heading", TABS.replace(">书签</h1>", ">喜欢</h1>")),
        ("different tab", TABS.replace('href="/i/history"', 'href="/i/history/likes"')),
    ):
        pages[HISTORY] = tabs + card(419, marked=True) + "</main>"
        driver.get(HISTORY)
        time.sleep(2.8)
        assert "419" not in posts(), name
    results.append("likes, mismatched heading and other tab rejected even with bookmarked posts")

    for number in (499, 413):
        detail = f"https://x.com/writer/status/{number}"
        pages[detail] = expanded(number, ARTICLE) + card(415, marked=True)
        driver.get(detail)
        if number == 499:
            time.sleep(3.2)
            assert "499" not in posts()
    wait.until(lambda _: dbrows("SELECT count(*) FROM captures")[0][0] == 4)
    assert posts() == ["101", "411", "413"]
    assert dbrows(
        "SELECT d.text FROM documents d JOIN captures c USING(capture_id) "
        "JOIN resources r USING(resource_id) WHERE native_id LIKE '%/413' ORDER BY d.ord"
    ) == [("重新整理一张旧地图",), ("沿着河流往北。",), ("从石桥回家。",)]
    assert not dbrows("PRAGMA foreign_key_check")
    assert not dbrows("SELECT * FROM llm_requests")
    results.append("only the missing article is filled, without replies, embeds or controls")

    driver.get(URL)
    wait.until(lambda d: visible(d, "sync").is_enabled())
    click(driver, "sync")
    wait.until(lambda d: not visible(d, "sync").is_selected()
               and not visible(d, "catch-row").is_displayed())
    driver.refresh()
    wait.until(lambda d: visible(d, "connection").text == "本机已连接")
    assert not visible(driver, "sync").is_selected()
    results.append("manual opt-out survives reconnect")
