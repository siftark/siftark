use super::*;

async fn wait_turn(
    desk: &Entity<Desk>,
    count: usize,
    busy: bool,
    cx: &mut AsyncWindowContext,
) -> Result<()> {
    for _ in 0..120 {
        if cx.update(|_,app|matches!(&desk.read(app).page,Page::Article(a) if a.chat.as_ref().is_some_and(|c|c.messages.len()==count && c.active.as_ref().is_some_and(crate::protocol::Run::busy)==busy)))? { return Ok(()) }
        frame(cx, 100).await;
    }
    anyhow::bail!("Side conversation did not reach {count} messages")
}

pub(super) async fn run(
    desk: &Entity<Desk>,
    path: &Path,
    cx: &mut AsyncWindowContext,
) -> Result<()> {
    save(desk, path, "first", cx).await?;
    let demo = case() == "side-demo";
    if demo {
        let key = cx
            .update(|_, app| {
                desk.read(app)
                    .nav
                    .chats
                    .iter()
                    .find(|c| c.title.contains("打扰"))
                    .map(|c| c.id.clone())
            })?
            .unwrap();
        act(desk, Act::Go(Route::Chat(key)), cx)?;
        save(desk, path, "example", cx).await?;
        let source = cx
            .update(|_, app| match &desk.read(app).page {
                Page::Chat(c) => c.messages.last()?.sources.first()?.target.clone(),
                _ => None,
            })?
            .unwrap();
        act(desk, Act::Locate(source), cx)?;
    } else {
        press("start-reading", cx).await?;
    }
    save(desk, path, "open", cx).await?;
    let anchor = cx
        .update(|_, app| match &desk.read(app).page {
            Page::Article(a) => a
                .docs
                .iter()
                .find(|block| block.kind != "heading")
                .map(|b| a.target(Some(b.id.clone()))),
            _ => None,
        })?
        .ok_or_else(|| anyhow::anyhow!("Missing source"))?;
    if case() == "paired" {
        press("parallel-text", cx).await?;
        save(desk, path, "paired", cx).await?;
        ensure!(cx.update(|_, app| desk.read(app).parallel)?);
        press("open-companion", cx).await?;
        save(desk, path, "with-chat", cx).await?;
        ensure!(cx.update(|_, app| desk.read(app).parallel)?);
        press(("prompt", 0usize), cx).await?;
        save(desk, path, "composed", cx).await?;
        press("send", cx).await?;
        save(desk, path, "missing-model", cx).await?;
        ensure!(cx.update(|_, app| matches!(desk.read(app).route, Route::Settings(_)))?);
        press("back", cx).await?;
        save(desk, path, "draft-back", cx).await?;
        ensure!(cx.update(|_, app| {
            desk.read(app)
                .composer
                .read(app)
                .value()
                .contains("主要观点")
        })?);
        return Ok(());
    }
    act(desk, Act::Locate(anchor.clone()), cx)?;
    save(desk, path, "focus", cx).await?;
    if case() == "hint" {
        press(("collect-passage", 0usize), cx).await?;
        save(desk, path, "saved", cx).await?;
        press("notebook", cx).await?;
        save(desk, path, "notebook", cx).await?;
        press("extract", cx).await?;
        save(desk, path, "extract", cx).await?;
        press(("review", 0usize), cx).await?;
        save(desk, path, "practice", cx).await?;
        ensure!(cx.update(|_, app| {
            let d = desk.read(app);
            !d.review_hint
                && !d.revealed
                && matches!(&d.page, Page::Review(r)
                if r.hint.as_ref().is_some_and(|s|s.contains("商店还没开门")))
        })?);
        const ANSWER: &str = "我记得开店前可以听见自行车。";
        cx.update(|w, app| {
            desk.read(app)
                .response
                .clone()
                .update(app, |i, cx| i.replace_text_in_range(None, ANSWER, w, cx))
        })?;
        press("hint", cx).await?;
        save(desk, path, "translated-hint", cx).await?;
        ensure!(cx.update(|_, app| desk.read(app).review_hint && !desk.read(app).revealed)?);
        press("show-original", cx).await?;
        save(desk, path, "verified", cx).await?;
        press("ask-review", cx).await?;
        save(desk, path, "review-companion", cx).await?;
        ensure!(cx.update(|_, app| {
            let d = desk.read(app);
            let content = d.composer.read(app).value();
            matches!(&d.page, Page::Article(a) if a.focus==anchor.doc && a.chat.is_none())
                && matches!(d.route, Route::Beside(..))
                && content.contains("A street sounds")
                && !content.contains(ANSWER)
                && !content.contains("商店还没开门")
                && !d.web
        })?);
        let custom = "How did the author listen?";
        cx.update(|w, app| {
            desk.read(app)
                .composer
                .clone()
                .update(app, |i, cx| i.set_value(custom, w, cx))
        })?;
        press("back", cx).await?;
        save(desk, path, "return", cx).await?;
        ensure!(cx.update(|_, app| {
            let d = desk.read(app);
            d.review_hint && d.revealed && d.response.read(app).value().as_str() == ANSWER
        })?);
        press("ask-review", cx).await?;
        save(desk, path, "preserved", cx).await?;
        ensure!(cx.update(|_, app| desk.read(app).composer.read(app).value().as_str() == custom)?);
        return Ok(());
    }
    if demo {
        press("open-companion", cx).await?;
        save(desk, path, "chooser", cx).await?;
        press(("thread", 0usize), cx).await?;
        save(desk, path, "side-chat", cx).await?;
        ensure!(cx.update(|_,app|matches!(&desk.read(app).page,Page::Article(a) if a.chat.as_ref().is_some_and(|c|c.messages.len()==2)))?);
        act(desk, Act::SetTheme(ColorScheme::Dark), cx)?;
        save(desk, path, "dark-side", cx).await?;
        press("close-companion", cx).await?;
        save(desk, path, "close", cx).await?;
        return Ok(());
    }
    press(("ask-passage", 0usize), cx).await?;
    save(desk, path, "draft", cx).await?;
    ensure!(cx.update(|_, app| {
        let d = desk.read(app);
        matches!(&d.page,Page::Article(a) if a.chat.is_none())
            && matches!(d.route, Route::Beside(..))
            && d.composer.read(app).value().contains("树影")
            && !d.web
    })?);
    press("send", cx).await?;
    wait_turn(desk, 2, false, cx).await?;
    save(desk, path, "answered", cx).await?;
    let set = |text: &str, cx: &mut AsyncWindowContext| {
        cx.update(|w, app| {
            desk.read(app)
                .composer
                .clone()
                .update(app, |i, cx| i.set_value(text.to_owned(), w, cx))
        })
    };
    set("走到石桥时做什么？", cx)?;
    press("source-1-0", cx).await?;
    save(desk, path, "citation", cx).await?;
    ensure!(cx.update(|_, app| {
        let d = desk.read(app);
        matches!(&d.page,Page::Article(a) if a.focus==anchor.doc && a.chat.is_some())
            && d.composer.read(app).value().as_str() == "走到石桥时做什么？"
    })?);
    press("send", cx).await?;
    wait_turn(desk, 4, false, cx).await?;
    save(desk, path, "followup", cx).await?;
    set("先等一下。", cx)?;
    press("send", cx).await?;
    wait_turn(desk, 5, true, cx).await?;
    save(desk, path, "busy", cx).await?;
    press("stop", cx).await?;
    wait_turn(desk, 5, false, cx).await?;
    save(desk, path, "cancelled", cx).await?;
    ensure!(cx.update(|_,app|matches!(&desk.read(app).page,Page::Article(a) if a.chat.as_ref().is_some_and(|c|c.active.as_ref().is_some_and(|r|r.state=="cancelled"))))?);
    press("retry-question", cx).await?;
    save(desk, path, "edit", cx).await?;
    ensure!(
        cx.update(|_, app| desk.read(app).composer.read(app).value().as_str() == "先等一下。")?
    );
    press("open-thread", cx).await?;
    save(desk, path, "full-thread", cx).await?;
    ensure!(cx.update(|_, app| matches!(desk.read(app).page, Page::Chat(_)))?);
    Ok(())
}
