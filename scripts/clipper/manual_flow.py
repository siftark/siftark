"""Use the real popup UI in an inactive target inside isolated Chromium.

The manual pass grants two intercepted fixture sites instead of pressing the
toolbar on someone's desktop. Automatic bookmarks use the unmodified manifest.
"""

import json
from contextlib import contextmanager

from chromium_flow import RESULT, URL, card, dbrows, pages, posts
from selenium.webdriver.support.ui import WebDriverWait


@contextmanager
def popup(driver):
    tools, connection = driver.start_devtools()
    original = connection.session_id
    target = connection.execute(tools.target.create_target(URL, background=True))
    session = connection.execute(tools.target.attach_to_target(target, flatten=True))
    connection.session_id = session

    def run(expression):
        value, error = connection.execute(
            tools.runtime.evaluate(expression, return_by_value=True, await_promise=True)
        )
        assert error is None, str(error)
        return value.value

    def shot(name):
        height = run("document.body.scrollHeight")
        assert height <= 600, height
        # Chromium does not paint inactive targets. Focus only the virtual tab
        # within this headless container, then return before submitting.
        original_window = driver.current_window_handle
        if str(target) not in driver.window_handles:
            print("No painted target for", name)
            return
        driver.switch_to.window(str(target))
        try:
            driver.find_element("tag name", "body").screenshot(str(RESULT / (name + ".png")))
        finally:
            driver.switch_to.window(original_window)

    try:
        WebDriverWait(driver, 12).until(
            lambda _: run("document.querySelector('#connection')?.textContent") == "本机已连接"
        )
        yield run, shot
    except Exception:
        print("Popup", run("document.body.innerText"))
        raise
    finally:
        connection.session_id = original
        connection.execute(tools.target.close_target(target))


def manual_flow(driver, results):
    wait = WebDriverWait(driver, 12, poll_frequency=0.2)
    article = "https://example.org/journal/7?utm_source=manual"
    pages[article] = """
    <!doctype html><html lang="zh-CN"><title>晚风、江水和城市的慢行路线</title>
    <nav>不收导航</nav>
    <div style="display:none"><article>隐藏的旧版本不应入库</article></div>
    <article>侧边推荐</article>
    <main><article><p>傍晚从运河边出发，沿着水面上的光走向城南。</p>
    <form><label>不收表单</label><input value="不要保存"></form>
    <p style="display:none">不收隐藏内容</p><p style="visibility:hidden">不收不可见内容</p>
    <aside>不收推广</aside><p id="passage">桥下的风吹开了书页。</p>
    <div contenteditable="true">不收输入框</div><footer>不收页脚</footer></article></main></html>
    """
    driver.get(article)
    with popup(driver) as (run, shot):
        assert run("document.getElementById('mode-page').getAttribute('aria-pressed')") == "true"
        assert not run("document.getElementById('sync').checked")
        results.append("a different browser profile cannot reclaim setup")
        run("document.getElementById('note').value='下次去南京，沿河走一段。'")
        run("document.getElementById('tags').value='城市，步行'")
        shot("page")
        run("document.getElementById('save').click()")
        wait.until(lambda _: dbrows("SELECT count(*) FROM resources")[0][0] == 1)
    assert dbrows("SELECT text FROM documents ORDER BY ord") == [
        ("傍晚从运河边出发，沿着水面上的光走向城南。",),
        ("桥下的风吹开了书页。",),
    ]
    assert dbrows("SELECT native_id FROM resources") == [("https://example.org/journal/7",)]
    assert {row[0] for row in dbrows("SELECT body FROM user_notes")} == {
        "浏览器剪藏",
        "城市",
        "步行",
        "下次去南京，沿河走一段。",
    }
    results.append("toolbar page · excludes hidden, controls, aside · private note and custom tags")
    driver.execute_script("getSelection().selectAllChildren(document.getElementById('passage'))")
    with popup(driver) as (run, shot):
        assert run("document.querySelector('[aria-pressed=true]').id") == "mode-selection"
        shot("selection")
        run("document.getElementById('save').click()")
        wait.until(
            lambda _: dbrows("SELECT count(*) FROM user_notes WHERE doc_id IS NOT NULL")[0][0]
        )
    assert dbrows("SELECT count(*) FROM captures") == [(1,)]
    results.append("selection anchored to an existing paragraph · no source replacement")

    link = "https://example.org/papers/review.pdf"
    pages[link] = "<title>论文附件</title><p>不应入库</p>"
    driver.get(link)
    with popup(driver) as (run, _):
        run("document.getElementById('mode-link').click(); document.getElementById('save').click()")
        wait.until(lambda _: dbrows("SELECT count(*) FROM resources")[0][0] == 2)
    assert dbrows("SELECT count(*) FROM artifacts") == [(1,)]
    assert dbrows("SELECT count(*) FROM resources WHERE save_intent='file_register'") == [(1,)]
    results.append("link only · file metadata without file body")

    bookmarks = "https://x.com/i/bookmarks"
    pages[bookmarks] = (
        "<title>书签 / X</title>"
        + card(201, marked=True)
        + card(202, marked=True)
        + card(203, marked=False)
        + card(204, marked=True)
    )
    driver.get(bookmarks)
    with popup(driver) as (run, shot):
        run("document.getElementById('scan').click()")
        wait.until(lambda _: run("document.querySelectorAll('#posts input').length") == 3)
        run("document.querySelectorAll('#posts input')[1].click()")
        shot("bookmarks")
        run("document.getElementById('import').click()")
        wait.until(lambda _: len(posts()) == 2)
        assert posts() == ["201", "204"]
    results.append("bookmarks preview · marked posts only · explicit subset imported")

    with popup(driver) as (run, _):
        run("document.getElementById('method').value='visible';"
            "document.getElementById('method').dispatchEvent(new Event('change'))")
        wait.until(lambda _: run("chrome.storage.local.get('visibleOnly').then(r=>r.visibleOnly)"))
        run("document.getElementById('scan').click()")
        wait.until(lambda _: run("document.querySelectorAll('#posts input').length") == 3)
        run("document.getElementById('import').click()")
        wait.until(lambda _: "202" in posts())
        wait.until(
            lambda _: not run("chrome.storage.local.get('queue').then(r => r.queue?.length || 0)")
        )
        assert dbrows("SELECT text FROM documents WHERE text LIKE '%202%'") == [
            ("阅读，整理与重新发现 · 202",)
        ]
        assert dbrows("SELECT count(*) FROM captures") == [(5,)]
    results.append("visible-only batch · duplicates merged · no unmarked neighbor")
    history = "https://x.com/i/history"
    pages[history] = (
        '<div role="tablist"><a role="tab" href="/i/history" aria-selected="true">书签</a></div>'
        '<h1 role="heading">书签</h1>' + card(201, marked=True)
    )
    driver.get(history)
    with popup(driver) as (run, _):
        wait.until(lambda _: run("!document.getElementById('scan').hidden"))
        run("document.getElementById('scan').click()")
        wait.until(lambda _: run("document.querySelectorAll('#posts input').length") == 1)
        driver.execute_script("document.querySelector('[role=tab]').textContent='喜欢'")
        run("document.getElementById('import').click()")
        wait.until(lambda _: "书签列表已变化" in run("document.getElementById('local').innerText"))
    with popup(driver) as (run, _):
        assert run("document.getElementById('scan').hidden")
    results.append("X History popup rechecks the active tab before saving a selection")
    address = "https://x.com/writer/status/999"
    rendered = card(999).replace(
        "发现 · 999",
        '发现 · 999<img alt="🌱"><span style="opacity:0">隐藏备份</span>'
        '<span role="button">显示更多</span><a href="/tag">#收藏</a>',
    )
    pages[address] = "<title>一篇文章 / X</title>" + rendered + card(333)
    driver.get(address)
    with popup(driver) as (run, shot):
        run("document.getElementById('mode-visible').click()")
        shot("visible")
        run("document.getElementById('save').click()")
        wait.until(lambda _: "999" in posts())
        wait.until(
            lambda _: not run("chrome.storage.local.get('queue').then(r => r.queue?.length || 0)")
        )
        state = run("chrome.storage.local.get(null)")
        assert "下次去南京" not in json.dumps(state, ensure_ascii=False)
    [text] = dbrows("SELECT text FROM documents WHERE text LIKE '%999%'")
    assert text[0] == "阅读，整理与重新发现 · 999🌱#收藏"
    assert not dbrows("SELECT * FROM documents WHERE text LIKE '%333%'")
    assert not dbrows("PRAGMA foreign_key_check")
    results.append("visible X post only · no neighboring posts or retained delivered text")

    driver.execute_script(
        "getSelection().selectAllChildren("
        "document.querySelector('#post-333 [data-testid=tweetText]'))"
    )
    with popup(driver) as (run, _):
        assert run("document.querySelector('[aria-pressed=true]').id") == "mode-selection"
        run("document.getElementById('save').click()")
        wait.until(lambda _: "333" in posts())
    assert dbrows(
        "SELECT r.native_id FROM resources r JOIN user_notes n USING(resource_id)"
        " WHERE n.kind='note' AND n.body LIKE '%333%' AND n.doc_id IS NOT NULL"
    ) == [("https://x.com/writer/status/333",)]
    results.append("selected reply · pinned to reply permalink, not the enclosing X page")
    driver.execute_script("getSelection().removeAllRanges()")
    with popup(driver) as (run, shot):
        assert run("document.getElementById('visit').href") == bookmarks
        run("document.getElementById('sync').click()")
        wait.until(lambda _: run("!document.getElementById('catch-row').hidden"))
        run("document.getElementById('catch-up').click()")
        wait.until(lambda _: run("chrome.storage.local.get('catchUp').then(r=>r.catchUp)"))
        run("document.getElementById('mode-visible').click()")
        shot("sync-on")
    results.append("both opt-ins on · X popup fits within 600 pixels")
