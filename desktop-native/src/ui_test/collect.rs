use super::*;
use crate::protocol::Check;

const SOURCE: &str = "https://weekly.example/feed";

pub(super) async fn feed(
    desk: &Entity<Desk>,
    path: &Path,
    cx: &mut AsyncWindowContext,
) -> Result<()> {
    save(desk, path, "start", cx).await?;
    let sample = cx.update(|_, app| desk.read(app).sample)?;
    press("inbox", cx).await?;
    save(desk, path, "inbox", cx).await?;
    ensure!(cx.update(
        |_, app| matches!(&desk.read(app).page,Page::Inbox(list) if list.sources.is_empty())
    )?);
    let url = if sample {
        press("try-feed", cx).await?;
        "https://journal.example/feed.xml"
    } else {
        cx.update(|w, app| {
            desk.read(app)
                .collect
                .source
                .clone()
                .update(app, |i, cx| i.set_value(SOURCE, w, cx))
        })?;
        press("preview-feed", cx).await?;
        SOURCE
    };
    save(desk, path, "preview", cx).await?;
    ensure!(
        cx.update(|_, app| desk
            .read(app)
            .collect
            .feed(url)
            .is_some_and(|f| f.items.len() == if sample { 2 } else { 4 }))?,
        "preview did not load"
    );
    press("follow-feed", cx).await?;
    save(desk, path, "followed", cx).await?;
    ensure!(cx.update(
        |_, app| matches!(&desk.read(app).page,Page::Inbox(list) if list.sources.len()==1)
    )?);
    press(("save-article", 0usize), cx).await?;
    save(desk, path, "saved", cx).await?;
    ensure!(cx.update(|_, app| {
        desk.read(app).collect.feed(url).unwrap().items[0]
            .id
            .is_some()
    })?);
    press(("view-clip", 0usize), cx).await?;
    save(desk, path, "article", cx).await?;
    ensure!(cx.update(|_,app|matches!(&desk.read(app).page,Page::Article(a) if if sample {!a.readable}else{a.readable&&a.docs.iter().any(|b|b.text.contains("台阶"))}))?,"saved source");
    press("back", cx).await?;
    save(desk, path, "back-inbox", cx).await?;
    press("feed-refresh", cx).await?;
    save(desk, path, "refreshed", cx).await?;
    ensure!(cx.update(
        |_, app| desk.read(app).collect.feed(url).unwrap().items[0].status == Check::Saved
    )?);
    press("unseen", cx).await?;
    act(desk, Act::SetTheme(ColorScheme::Dark), cx)?;
    save(desk, path, "unseen-dark", cx).await?;
    press("feed-list", cx).await?;
    save(desk, path, "sources", cx).await?;
    press(("open-feed", 0usize), cx).await?;
    save(desk, path, "cached", cx).await?;
    press("remove-feed", cx).await?;
    save(desk, path, "remove", cx).await?;
    press("confirm-remove", cx).await?;
    save(desk, path, "removed", cx).await?;
    ensure!(cx.update(|_, app| {
        matches!(&desk.read(app).page,Page::Inbox(list) if list.sources.is_empty())
            && desk.read(app).collect.feed(url).unwrap().items[0]
                .id
                .is_some()
    })?);
    if !sample {
        let file = path.join("sources.opml");
        std::fs::write(
            &file,
            r#"<opml version="2.0"><body>
            <outline xmlUrl="https://weekly.example/feed" text="周末读本"/>
            <outline xmlUrl="https://weekly.example/feed" text="同一份订阅"/>
            <outline xmlUrl="https://paper.example/atom" text="纸页与装帧"/>
            <outline xmlUrl="https://studio.example/history" text="远处来信"/>
            </body></opml>"#,
        )?;
        drop_files(vec![file], cx).await?;
        save(desk, path, "imported", cx).await?;
        ensure!(cx.update(|_, app| {
            matches!(&desk.read(app).page,Page::Inbox(list) if list.sources.len()==3)
                && desk
                    .read(app)
                    .notice
                    .as_ref()
                    .is_some_and(|s| s.contains("重复 1"))
        })?);
        merged(desk, path, cx).await?;
        act(
            desk,
            Act::Go(Route::Inbox(Some("https://weekly.example/broken".into()))),
            cx,
        )?;
        save(desk, path, "offline", cx).await?;
        press("feed-refresh", cx).await?;
        save(desk, path, "outage", cx).await?;
        ensure!(cx.update(|_, app| {
            desk.read(app)
                .notice
                .as_ref()
                .is_some_and(|s| s.contains("503"))
        })?);
    }
    Ok(())
}

async fn merged(desk: &Entity<Desk>, path: &Path, cx: &mut AsyncWindowContext) -> Result<()> {
    act(desk, Act::SetTheme(ColorScheme::Light), cx)?;
    press("digest", cx).await?;
    save(desk, path, "digest", cx).await?;
    ensure!(cx.update(|_, app| matches!(desk.read(app).route, Route::Updates(0)))?);
    press("refresh-group", cx).await?;
    frame(cx, 100).await;
    press("stop-group", cx).await?;
    save(desk, path, "digest-stop", cx).await?;
    ensure!(
        cx.update(|_, app| {
            let state = desk.read(app);
            state.collect.updates.stopping
                && state.collect.feed("https://paper.example/atom").is_none()
        })?,
        "interrupted check must not read the next source"
    );
    press("refresh-group", cx).await?;
    save(desk, path, "digest-partial", cx).await?;
    ensure!(
        cx.update(|_, app| {
            let d = desk.read(app);
            let Page::Inbox(list) = &d.page else {
                return false;
            };
            let stories = d.collect.stories(&list.sources);
            stories.len() == 5
                && stories[0].item.title.contains("装订")
                && stories[1].source.url == SOURCE
                && d.collect.updates.errors.len() == 1
        })?,
        "combine, deduplicate by source identity and keep successful feeds"
    );
    press("retry-group", cx).await?;
    save(desk, path, "digest-retry", cx).await?;
    ensure!(
        cx.update(|_, app| {
            let d = desk.read(app);
            let Page::Inbox(list) = &d.page else {
                return false;
            };
            d.collect.stories(&list.sources).len() == 6
                && d.collect.updates.errors.is_empty()
                && d.collect.updates.total == 1
        })?,
        "only one failed source should be retried"
    );
    if cx.update(|_, app| desk.read(app).collect.unseen_only)? {
        press("unseen", cx).await?;
    }
    press(("save-article", 0usize), cx).await?;
    save(desk, path, "digest-saved", cx).await?;
    ensure!(
        cx.update(|_, app| {
            let d = desk.read(app);
            let Page::Inbox(list) = &d.page else {
                return false;
            };
            d.collect.stories(&list.sources)[0].item.status == Check::Saved
        })?,
        "saved wrong feed article"
    );
    press(("view-clip", 0usize), cx).await?;
    save(desk, path, "digest-read", cx).await?;
    ensure!(
        cx.update(|_, app| matches!(&desk.read(app).page,Page::Article(a)
        if a.title.contains("装订") && a.readable))?
    );
    press("back", cx).await?;
    save(desk, path, "digest-back", cx).await?;
    ensure!(cx.update(|_, app| matches!(desk.read(app).route, Route::Updates(0)))?);
    press(("source", 0usize), cx).await?;
    save(desk, path, "digest-source", cx).await?;
    ensure!(cx.update(|_,app|matches!(&desk.read(app).route,Route::Inbox(Some(url)) if url=="https://paper.example/atom"))?);
    let dir = PathBuf::from(
        std::env::var_os("SIFTARK_LIBRARY_ROOT")
            .or_else(|| std::env::var_os("CLIP_LIBRARY_ROOT"))
            .unwrap(),
    );
    let trace = std::fs::read_to_string(dir.join("requests.txt"))?;
    ensure!(
        trace.lines().eq([
            "GET /feed",
            "GET /river",
            "GET /feed",
            "GET /feed", // interrupted check
            "GET /feed",
            "GET /atom",
            "GET /history", // full group
            "GET /history", // only the failed source
            "GET /binding"
        ]),
        "unexpected automatic fetch or retry {trace}"
    );
    Ok(())
}

pub(super) async fn batch(
    desk: &Entity<Desk>,
    path: &Path,
    cx: &mut AsyncWindowContext,
) -> Result<()> {
    save(desk, path, "start", cx).await?;
    let sample = cx.update(|_, app| desk.read(app).sample)?;
    const LINKS: &str = "https://weekly.example/river\nhttps://weekly.example/books\nhttps://weekly.example/map.pdf\nhttps://weekly.example/river?utm_source=reader\nhttps://weekly.example/saved\nhttp://127.0.0.1/\nhttps://weekly.example/outage";
    if sample {
        act(desk, Act::Go(Route::Capture), cx)?;
        save(desk, path, "single", cx).await?;
        press("intake-mode", cx).await?;
        save(desk, path, "editor", cx).await?;
        cx.update(|w, app| {
            desk.read(app)
                .collect
                .lines
                .clone()
                .update(app, |i, cx| i.set_value(LINKS, w, cx))
        })?;
        press("plan", cx).await?;
    } else {
        cx.update(|w, app| {
            desk.read(app)
                .composer
                .clone()
                .update(app, |i, cx| i.replace_text_in_range(None, LINKS, w, cx))
        })?;
        save(desk, path, "multi", cx).await?;
        press("send", cx).await?;
    }
    save(desk, path, "plan", cx).await?;
    ensure!(
        cx.update(|_, app| {
            let c = &desk.read(app).collect;
            c.rows.len() == 7
                && c.selected() == if sample { 5 } else { 4 }
                && c.rows[3].status == Check::Duplicate
                && c.rows[5].status == Check::Invalid
        })?,
        "wrong plan"
    );
    press(("choose-link", 1usize), cx).await?;
    save(desk, path, "deselected", cx).await?;
    ensure!(cx.update(|_, app| !desk.read(app).collect.rows[1].selected)?);
    press("select-all", cx).await?;
    press("batch-save", cx).await?;
    if !sample {
        frame(cx, 110).await;
        press("pause", cx).await?;
        save(desk, path, "paused", cx).await?;
        ensure!(
            cx.update(|_, app| {
                let c = &desk.read(app).collect;
                c.rows[0].id.is_some() && c.rows[1].id.is_none() && c.selected() == 3
            })?,
            "pause did not stop remaining items"
        );
        press("batch-save", cx).await?;
    }
    save(desk, path, "done", cx).await?;
    ensure!(
        cx.update(|_, app| desk
            .read(app)
            .collect
            .rows
            .iter()
            .filter(|row| row.id.is_some())
            .count()
            == 5)?,
        "results missing"
    );
    if !sample {
        ensure!(cx.update(|_, app| {
            let row = &desk.read(app).collect.rows[6];
            row.status == Check::Attention
                && row.result.as_ref().is_some_and(|s| s.contains("打开记录"))
        })?);
    }
    press(("view-clip", 0usize), cx).await?;
    save(desk, path, "article", cx).await?;
    ensure!(cx.update(|_, app| matches!(&desk.read(app).page, Page::Article(_)))?);
    press("back", cx).await?;
    save(desk, path, "results", cx).await?;
    press("edit-lines", cx).await?;
    save(desk, path, "edit", cx).await?;
    ensure!(cx.update(|_, app| desk.read(app).collect.lines.read(app).value().as_str() == LINKS)?);
    press("plan", cx).await?;
    save(desk, path, "rechecked", cx).await?;
    ensure!(cx.update(|_, app| desk.read(app).collect.selected() == 0)?);
    if !sample {
        ensure!(cx.update(|_, app| desk.read(app).collect.rows[6].status == Check::Attention)?);
    }
    press("clear-batch", cx).await?;
    save(desk, path, "fresh", cx).await?;
    ensure!(cx.update(|_, app| desk.read(app).collect.lines.read(app).value().is_empty())?);
    Ok(())
}

pub(super) async fn browser(
    desk: &Entity<Desk>,
    path: &Path,
    cx: &mut AsyncWindowContext,
) -> Result<()> {
    save(desk, path, "start", cx).await?;
    press("browser", cx).await?;
    save(desk, path, "clips", cx).await?;
    ensure!(
        cx.update(|_, app| matches!(&desk.read(app).page, Page::Browser(i)
        if i.counts.all==5 && i.counts.bookmarks==2 && i.counts.waiting==1
        && i.list.items.len()==5 && i.extension.is_none()))?
    );
    let vault_enabled = cx.update(|_, app| desk.read(app).nav.features.vault_enabled)?;
    if vault_enabled {
        press("vault-status", cx).await?;
        save(desk, path, "vault-status", cx).await?;
        ensure!(
            cx.update(|_, app| matches!(&desk.read(app).page, Page::Vault(v) if v.items.len()==2))?
        );
        press("back", cx).await?;
        save(desk, path, "vault-back", cx).await?;
    }
    press("bookmarks", cx).await?;
    save(desk, path, "bookmarks", cx).await?;
    ensure!(
        cx.update(|_, app| matches!(&desk.read(app).page, Page::Browser(i)
        if i.list.items.len()==2 && i.list.items[0].bookmark))?
    );
    press(("browser-item", 0usize), cx).await?;
    save(desk, path, "post", cx).await?;
    ensure!(
        cx.update(|_, app| matches!(&desk.read(app).page, Page::Article(a)
        if a.readable && a.docs.iter().any(|b|b.text.contains("清晨的潮线"))))?
    );
    if vault_enabled {
        press("vault-detail", cx).await?;
        save(desk, path, "vault-detail", cx).await?;
        ensure!(cx.update(|_,app|matches!(&desk.read(app).page, Page::Vault(v) if v.items.iter().any(|i|i.detail.contains("浅滩"))))?);
        press(("vault-tab", 2usize), cx).await?;
        save(desk, path, "vault-transcript", cx).await?;
        ensure!(cx.update(|_,app|matches!(&desk.read(app).page, Page::Vault(v) if v.items.iter().any(|i|i.detail.contains("潮水"))))?);
        for _ in 0..3 {
            press("back", cx).await?;
            frame(cx, 250).await;
        }
    } else {
        press("back", cx).await?;
        frame(cx, 250).await;
    }
    save(desk, path, "back", cx).await?;
    press("waiting", cx).await?;
    save(desk, path, "waiting", cx).await?;
    press(("browser-item", 0usize), cx).await?;
    save(desk, path, "missing", cx).await?;
    ensure!(
        cx.update(|_, app| matches!(&desk.read(app).page, Page::Article(a)
        if !a.readable && a.status=="needs_content"))?
    );
    press("browser", cx).await?;
    act(desk, Act::SetTheme(ColorScheme::Dark), cx)?;
    save(desk, path, "dark", cx).await?;
    press("browser-setup", cx).await?;
    let (first_client, second_client) = cx.update(|_, app| -> Result<(String, String)> {
        let Page::Browser(i) = &desk.read(app).page else {
            anyhow::bail!("expected browser page");
        };
        ensure!(i.clients.len() >= 2, "expected at least 2 browser options");
        Ok((i.clients[0].id.clone(), i.clients[1].id.clone()))
    })??;
    press(("browser-client", 0usize), cx).await?;
    save(desk, path, "browser-client-0", cx).await?;
    ensure!(
        cx.update(|_, app| matches!(&desk.read(app).page, Page::Browser(i)
        if i.client == first_client && i.state == "development"))?
    );
    press(("browser-client", 1usize), cx).await?;
    save(desk, path, "browser-client-1", cx).await?;
    ensure!(
        cx.update(|_, app| matches!(&desk.read(app).page, Page::Browser(i)
        if i.client == second_client && i.state == "development" && i.extension.is_none()))?
    );
    press(("browser-client", 0usize), cx).await?;
    save(desk, path, "browser-client-back", cx).await?;
    ensure!(
        cx.update(|_, app| matches!(&desk.read(app).page, Page::Browser(i)
        if i.client == first_client && i.counts.bookmarks == 2))?
    );
    // Presentation-only state. No Finder, clipboard, installation or desktop access.
    cx.update(|_, app| {
        desk.update(app, |d, cx| {
            if let Page::Browser(i) = &mut d.page {
                i.state = "registered".into();
                i.bookmark_setup = Some("pending".into());
            }
            cx.notify();
        })
    })?;
    save(desk, path, "setup-fixture", cx).await?;
    cx.update(|_, app| {
        desk.update(app, |d, cx| {
            if let Page::Browser(i) = &mut d.page {
                i.bookmark_setup = Some("confirmed".into());
            }
            cx.notify();
        })
    })?;
    save(desk, path, "browser-confirmed-fixture", cx).await?;
    Ok(())
}
