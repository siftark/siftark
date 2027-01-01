"""Disposable Chromium integration. Run only with run-browser.sh in network=none."""

import base64
import json
import os
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

# Check before importing drivers or exposing register()/browser() to other scripts.
# These are launch conditions, so they must also hold with python -O.
if (
    sys.platform != "linux"
    or not Path("/.dockerenv").is_file()
    or os.getenv("DISPLAY")
    or os.getenv("WAYLAND_DISPLAY")
    or {p.name for p in Path("/sys/class/net").iterdir()} != {"lo"}
    or Path.cwd() != Path("/app")
):
    raise SystemExit("Use scripts/clipper/run-browser.sh in an offline, display-free container.")
else:
    from selenium import webdriver
    from selenium.webdriver.chrome.options import Options
    from selenium.webdriver.chrome.service import Service
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support.ui import WebDriverWait

MANUAL = sys.argv[1:] == ["--manual"]
ENROLLED = sys.argv[1:] == ["--enrolled"]
ID = "lelolfnjjhaojeebbomcagliehhmninm"
URL = f"chrome-extension://{ID}/popup.html"
APP = Path("/app")
ROOT = Path("/tmp/manual" if MANUAL else "/tmp/library")
PROFILE = Path("/tmp/second" if MANUAL else "/tmp/browser")
if ENROLLED:
    ROOT = Path("/tmp/enrolled")
    PROFILE = Path("/tmp/prepared")
RESULT = Path("/tmp/result")
EXT = APP / "browser-extension"
DB = ROOT / "catalog.sqlite"
pages = {}


def register():
    exe = Path("/tmp/browser-host")
    exe.write_text(
        f"#!/bin/sh\nexport CLIP_LIBRARY_ROOT={ROOT}\n"
        'exec /app/.venv/bin/python -IBu /app/scripts/clipper/test_host.py "$@" '
        "2>>/tmp/result/host.log\n"
    )
    exe.chmod(0o700)
    host = {
        "name": "app.siftark.clipper",
        "description": "Disposable test host",
        "path": str(exe),
        "type": "stdio",
        "allowed_origins": [f"chrome-extension://{ID}/"],
    }
    for path in (PROFILE, Path.home() / ".config/chromium"):
        target = path / "NativeMessagingHosts" / (host["name"] + ".json")
        target.parent.mkdir(exist_ok=True, parents=True)
        target.write_text(json.dumps(host))
    return exe


def browser():
    options = Options()
    options.binary_location = "/usr/bin/chromium"
    for arg in (
        "--headless=new",
        "--no-sandbox",
        "--disable-gpu",
        "--disable-background-networking",
        "--no-first-run",
        "--disable-component-update",
        "--disable-sync",
        "--no-default-browser-check",
        "--user-data-dir=" + str(PROFILE),
        "--load-extension=" + str(EXT),
        "--disable-extensions-except=" + str(EXT),
        "--window-size=1024,810",
        "--lang=zh-CN",
    ):
        options.add_argument(arg)
    options.add_experimental_option("excludeSwitches", ["disable-extensions"])
    if MANUAL:
        options.add_experimental_option("enableExtensionTargets", True)
    driver = webdriver.Chrome(options=options, service=Service("/usr/bin/chromedriver"))
    driver.set_page_load_timeout(15)
    tools, connection = driver.start_devtools()
    fetch = tools.fetch

    def fulfill(event):
        if event.request.url in pages:
            print("intercepted", event.request.url)
        body = pages.get(event.request.url, "<title>Fixture</title>")
        connection.execute(
            fetch.fulfill_request(
                request_id=event.request_id,
                response_code=200,
                response_headers=[fetch.HeaderEntry("Content-Type", "text/html;charset=utf-8")],
                body=base64.b64encode(body.encode()).decode(),
            )
        )

    connection.add_callback(fetch.RequestPaused, fulfill)
    connection.execute(
        fetch.enable(
            patterns=[
                # Only main documents are fixtures. A late favicon callback must not
                # compete with popup commands on Selenium's shared CDP connection.
                fetch.RequestPattern(
                    url_pattern=pattern, resource_type=tools.network.ResourceType.DOCUMENT
                )
                for pattern in ("https://x.com/*", "https://example.org/*")
            ]
        )
    )
    return driver


def card(number, *, marked=False, behavior="save"):
    name = "removeBookmark" if marked else "bookmark"
    return f"""
    <article data-testid="tweet" id="post-{number}">
      <a role="link" href="/writer/status/{number}?s=20"><time>12:00</time></a>
      <div data-testid="tweetText">阅读，整理与重新发现 · {number}</div>
      <div role="link"><a href="/other/status/987"><time>上周</time></a></div>
      <button data-testid="{name}" data-behavior="{behavior}">
        <span id="button-{number}">书签 {number}</span>
      </button>
    </article>"""


def timeline():
    return (
        """<!doctype html><meta charset="utf-8"><title>X / 首页</title>
        <style>article{padding:6px; border:1px solid #ddd;}[role=link]{display:inline}</style>
        <main>"""
        + "".join(
            [
                card(100),
                card(101),
                card(102, behavior="fail"),
                card(103, behavior="revert"),
                card(104, behavior="reuse"),
                card(105),
                card(106),
                card(107),
                card(999),
            ]
        )
        + """</main><script>
        document.addEventListener("click", event => {
          const button = event.target.closest("button");
          if (!button || button.dataset.behavior === "fail") return;
          if (button.dataset.testid === "removeBookmark") {
            button.dataset.testid = "bookmark";
            return;
          }
          const changed = button.cloneNode(true);
          changed.dataset.testid = "removeBookmark";
          button.replaceWith(changed);
          if (button.dataset.behavior === "revert")
            setTimeout(() => changed.dataset.testid = "bookmark", 410);
          if (button.dataset.behavior === "reuse")
            changed.closest("article").querySelector("a").href = "/wrong/status/111";
        });
        </script>"""
    )


def dbrows(sql):
    with closing(sqlite3.connect(DB)) as db:
        return db.execute(sql).fetchall()


def posts():
    return [
        url.rsplit("/", 1)[1]
        for (url,) in dbrows(
            "SELECT native_id FROM resources "
            "WHERE native_id LIKE 'https://x.com/%' ORDER BY native_id"
        )
    ]


def visible(driver, name):
    return driver.find_element(By.ID, name)


def click(driver, name):
    visible(driver, name).click()


def switch(driver, enabled):
    driver.get(URL)
    wait = WebDriverWait(driver, 12)
    wait.until(lambda d: visible(d, "connection").text != "连接中")
    assert visible(driver, "connection").text == "本机已连接", driver.find_element(
        By.TAG_NAME, "body"
    ).text
    wait.until(lambda d: visible(d, "sync").is_enabled())
    if visible(driver, "sync").is_selected() != enabled:
        click(driver, "sync")
        wait.until(
            lambda d: (
                d.execute_async_script(
                    "const done=arguments[0];"
                    "chrome.storage.local.get('enabled').then(r=>done(r.enabled))"
                )
                == enabled
            )
        )


def snapshot(driver, name):
    driver.find_element(By.TAG_NAME, "body").screenshot(str(RESULT / (name + ".png")))


def flow(driver, exe, results):
    home = "https://x.com/home"
    pages[home] = timeline()
    wait = WebDriverWait(driver, 14, poll_frequency=0.2)
    driver.get(URL)
    wait.until(lambda d: visible(d, "sync").is_enabled())
    assert not visible(driver, "sync").is_selected()
    switch(driver, False)
    results.append("Chrome Native Messaging handshake · default off")
    driver.get(home)
    click(driver, "button-100")
    time.sleep(2.4)
    assert not posts()
    switch(driver, True)
    driver.get(home)
    driver.execute_script('document.getElementById("button-100").click()')
    for post in (102, 103, 104, 105, 105, 101):
        click(driver, f"button-{post}")
    wait.until(lambda _: "101" in posts())
    assert posts() == ["101"], posts()
    assert dbrows("SELECT text,origin FROM documents") == [("公开正文 101", "source")]
    assert dbrows("SELECT body FROM user_notes ORDER BY body") == [("X 书签",), ("浏览器剪藏",)]
    results.append("real trusted click · replaced button · exact outer post only")
    results.append("off, synthetic, failure, rollback, recycled card and immediate undo ignored")
    click(driver, "button-101")
    time.sleep(0.25)
    assert posts() == ["101"]
    click(driver, "button-101")
    click(driver, "button-999")
    wait.until(lambda _: "999" in posts())
    assert posts() == ["101", "999"]
    assert dbrows("SELECT count(*) FROM captures") == [(2,)]
    results.append("unbookmark retained · duplicate merged · unavailable post link only")
    exe.chmod(0o600)
    click(driver, "button-106")
    time.sleep(3)
    # Keep the timeline loaded while changing the extension, as in daily use.
    timeline_tab = driver.current_window_handle
    driver.switch_to.new_window("tab")
    driver.get(URL)
    wait.until(lambda d: visible(d, "retry").is_displayed())
    assert "106" not in posts()
    snapshot(driver, "offline")
    click(driver, "sync")
    wait.until(lambda d: "已暂停" in visible(d, "status").text)
    exe.chmod(0o700)
    assert not visible(driver, "retry").is_displayed()
    assert "106" not in posts()
    click(driver, "sync")
    wait.until(lambda _: "106" in posts())
    wait.until(lambda d: not visible(d, "retry").is_displayed())
    assert dbrows("SELECT DISTINCT kind FROM jobs") == [("index",)]
    assert not dbrows("PRAGMA foreign_key_check")
    results.append("native host offline · persistent queue · pause / resume · local index only")
    from selenium.webdriver.support.ui import Select

    Select(visible(driver, "method")).select_by_value("visible")
    wait.until(
        lambda d: d.execute_async_script(
            "const done=arguments[0];"
            "chrome.storage.local.get('visibleOnly').then(r=>done(r.visibleOnly))"
        )
    )
    assert not visible(driver, "catch-up").is_selected()
    click(driver, "catch-up")
    wait.until(
        lambda d: d.execute_async_script(
            "const done=arguments[0];chrome.storage.local.get('catchUp').then(r=>done(r.catchUp))"
        )
    )
    snapshot(driver, "automatic")
    settings_tab = driver.current_window_handle
    driver.switch_to.window(timeline_tab)
    click(driver, "button-107")
    wait.until(lambda _: "107" in posts())
    assert dbrows("SELECT text FROM documents WHERE text LIKE '%107%'") == [
        ("阅读，整理与重新发现 · 107",)
    ]
    assert dbrows("SELECT count(*) FROM captures WHERE missing LIKE '%browser_visible_post%'") == [
        (1,)
    ]
    results.append("opt-in bookmark text · exact rendered post, no public embed fallback")
    # Simulate a bookmark made elsewhere. Only the marked cards in the primary
    # feed survive two samples on X's bookmarks route. Never scroll the page.
    feed = (
        card(301, marked=True)
        + card(302)
        + '<aside>' + card(303, marked=True) + "</aside>"
        + card(304, marked=True)
        + '<div hidden>' + card(305, marked=True) + "</div>"
    )
    driver.execute_script(
        "document.querySelector('main').innerHTML=arguments[0];"
        "history.pushState({}, '', '/i/bookmarks');", feed
    )
    time.sleep(1.25)
    click(driver, "button-304")
    wait.until(lambda _: "301" in posts())
    assert dbrows("SELECT text FROM documents WHERE text LIKE '%301%'") == [
        ("阅读，整理与重新发现 · 301",)
    ]
    # The host may still be draining the queue. Read the final state before
    # checking that no other card was ever sent.
    driver.switch_to.window(settings_tab)
    wait.until(
        lambda d: d.execute_async_script(
            "const done=arguments[0];chrome.storage.local.get(['batch','queue'])"
            ".then(r=>done(r.batch?.done===1 && r.batch.total===1 && !r.queue?.length))"
        )
    )
    assert not set(posts()) & {"302", "303", "304", "305"}
    results.append("opt-in catch-up · SPA bookmark page · ignores sidebar, hidden and removed")
    click(driver, "sync")
    wait.until(lambda d: not visible(d, "catch-row").is_displayed())
    snapshot(driver, "connected")
    return results


def main():
    if not DB.is_file() or PROFILE.exists():
        raise SystemExit("Expected a fixture catalog and an unused browser profile.")
    exe = register()
    report = {
        "display": False,
        "network": "none",
        "fixture": "synthetic X DOM and oEmbed",
        "chrome": "",
        "passed": [],
    }
    test = flow
    output = "result.json"
    if ENROLLED:
        sys.modules["chromium_flow"] = sys.modules[__name__]
        from enrolled_flow import enrolled_flow

        test = enrolled_flow
        output = "enrolled.json"
    if MANUAL:
        sys.modules["chromium_flow"] = sys.modules[__name__]
        from manual_flow import manual_flow

        test = manual_flow
        output = "manual.json"
        # Only the last, throwaway profile grants the fake websites. Browser tests
        # cannot click the physical toolbar and should never send OS key presses.
        manifest = EXT / "manifest.json"
        config = json.loads(manifest.read_text())
        config["host_permissions"] = ["https://example.org/*", "https://x.com/*"]
        report["fixture_permissions"] = config["host_permissions"]
        manifest.write_text(json.dumps(config))
    driver = browser()
    report["chrome"] = driver.capabilities["browserVersion"]
    try:
        if MANUAL:
            test(driver, report["passed"])
        else:
            test(driver, exe, report["passed"])
    except Exception:
        print("final data ids", posts(), "pids", Path("/sys/fs/cgroup/pids.events").read_text())
        print(driver.current_url, driver.find_element(By.TAG_NAME, "body").text[:400])
        print("database", posts(), "browser", driver.get_log("browser")[-5:])
        driver.save_screenshot(str(RESULT / "failure.png"))
        driver.get(URL)
        print(
            "state",
            driver.execute_async_script(
                "const done=arguments[0]; chrome.storage.local.get(['last','enabled']).then(done)"
            ),
        )
        raise
    finally:
        driver.quit()
        (RESULT / output).write_text(json.dumps(report, ensure_ascii=False, indent=2))
    print(report)


if __name__ == "__main__":
    main()
