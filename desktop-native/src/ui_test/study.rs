use super::*;

pub(super) async fn run(
    desk: &Entity<Desk>,
    path: &Path,
    cx: &mut AsyncWindowContext,
) -> Result<()> {
    save(desk, path, "today", cx).await?;
    let first = cx
        .update(|_, app| match &desk.read(app).page {
            Page::Today(d) if d.review_count == 3 && d.readable == 8 => {
                d.picks.first().map(|a| a.title.clone())
            }
            _ => None,
        })?
        .ok_or_else(|| anyhow::anyhow!("No local selection"))?;
    press("five", cx).await?;
    save(desk, path, "five", cx).await?;
    ensure!(cx.update(|_, app| matches!(&desk.read(app).route, Route::Today(5, 0)))?);
    press("next-feature", cx).await?;
    save(desk, path, "changed", cx).await?;
    ensure!(cx.update(
        |_, app| matches!(&desk.read(app).page,Page::Today(day) if day.picks[0].title!=first)
    )?);
    press("start-reading", cx).await?;
    save(desk, path, "open", cx).await?;
    let paragraph = cx
        .update(|_, app| match &desk.read(app).page {
            Page::Article(a) => a
                .docs
                .iter()
                .find(|b| b.kind != "heading")
                .map(|b| a.target(Some(b.id.clone()))),
            _ => None,
        })?
        .ok_or_else(|| anyhow::anyhow!("Article missing"))?;
    act(desk, Act::Locate(paragraph.clone()), cx)?;
    save(desk, path, "paragraph", cx).await?;
    press(("collect-passage", 0usize), cx).await?;
    save(desk, path, "saved", cx).await?;
    ensure!(
        cx.update(|_, app| desk.read(app).nav.notebook_count == 4)?,
        "New quote missing"
    );
    press(("pin", 0usize), cx).await?;
    save(desk, path, "bookmarked", cx).await?;
    press("today", cx).await?;
    save(desk, path, "resume", cx).await?;
    ensure!(cx.update(|_,app|matches!(&desk.read(app).page,Page::Today(d) if d.resume.as_ref().is_some_and(|x|x.target==paragraph)))?);
    press("notebook", cx).await?;
    save(desk, path, "notebook", cx).await?;
    press("extract", cx).await?;
    save(desk, path, "extract", cx).await?;
    ensure!(cx.update(|_,app|matches!(&desk.read(app).page,Page::Notebook(n) if n.total==3 && n.items[0].target==paragraph))?);
    press(("review", 0usize), cx).await?;
    save(desk, path, "question", cx).await?;
    const ANSWER: &str = "我的理解是，换一条路才能看见新的细节。";
    cx.update(|w, app| {
        desk.read(app)
            .response
            .clone()
            .update(app, |i, cx| i.replace_text_in_range(None, ANSWER, w, cx))
    })?;
    press("show-original", cx).await?;
    save(desk, path, "revealed", cx).await?;
    ensure!(cx.update(|_, app| desk.read(app).revealed)?);
    press("review-source", cx).await?;
    save(desk, path, "located", cx).await?;
    ensure!(cx.update(
        |_, app| matches!(&desk.read(app).page,Page::Article(a) if a.focus==paragraph.doc)
    )?);
    press("back", cx).await?;
    save(desk, path, "restored", cx).await?;
    ensure!(cx.update(|_, app| {
        let d = desk.read(app);
        d.revealed && d.response.read(app).value().as_str() == ANSWER
    })?);
    press("save-answer", cx).await?;
    save(desk, path, "reflection", cx).await?;
    ensure!(
        cx.update(
            |_, app| matches!(&desk.read(app).page,Page::Review(r) if r.total==4)
                && desk.read(app).nav.notebook_count == 5
        )?,
        "practice annotation"
    );
    press("save-answer", cx).await?;
    save(desk, path, "reflection-again", cx).await?;
    ensure!(
        cx.update(|_, app| desk.read(app).nav.notebook_count == 5)?,
        "duplicate reflection"
    );
    press("next-review", cx).await?;
    save(desk, path, "next", cx).await?;
    ensure!(cx.update(|_, app| {
        let d = desk.read(app);
        !d.revealed && d.response.read(app).value().is_empty()
    })?);
    press("notebook", cx).await?;
    save(desk, path, "reset", cx).await?;
    cx.update(|w, app| {
        desk.read(app).search.clone().update(app, |i, cx| {
            i.replace_text_in_range(None, "下次打开", w, cx)
        })
    })?;
    frame(cx, 380).await;
    save(desk, path, "find-comment", cx).await?;
    ensure!(cx.update(|_, app| matches!(&desk.read(app).page,Page::Notebook(n) if n.total==1))?);
    act(desk, Act::SetTheme(ColorScheme::Dark), cx)?;
    save(desk, path, "dark-notes", cx).await?;
    press("today", cx).await?;
    save(desk, path, "dark-today", cx).await?;
    Ok(())
}

pub(super) async fn read_sequence(
    desk: &Entity<Desk>,
    path: &Path,
    cx: &mut AsyncWindowContext,
) -> Result<()> {
    save(desk, path, "daily", cx).await?;
    let targets = cx.update(|_, app| match &desk.read(app).page {
        Page::Today(day) => day.picks.iter().map(|a| a.start()).collect::<Vec<_>>(),
        _ => vec![],
    })?;
    ensure!(targets.len() == 4);
    press("start-reading", cx).await?;
    save(desk, path, "open", cx).await?;
    press("next-reading", cx).await?;
    save(desk, path, "peek", cx).await?;
    ensure!(cx.update(
        |_, app| matches!(&desk.read(app).page,Page::Article(a) if a.id==targets[1].id && !a.read)
    )?);
    press("prev-reading", cx).await?;
    save(desk, path, "back", cx).await?;
    ensure!(cx.update(
        |_, app| matches!(&desk.read(app).page,Page::Article(a) if a.id==targets[0].id && !a.read)
    )?);
    for (i, t) in targets.iter().enumerate() {
        ensure!(cx.update(|_,app|matches!(&desk.read(app).page,Page::Article(a) if a.id==t.id && a.capture==t.capture && !a.read))?,"today order changed");
        cx.update(|_, app| desk.read(app).scroll.scroll_to_bottom())?;
        frame(cx, 120).await;
        save(desk, path, &format!("end-{i}"), cx).await?;
        press("finish-reading", cx).await?;
        save(desk, path, &format!("moved-{i}"), cx).await?;
        ensure!(
            cx.update(|_, app| desk.read(app).nav.unread == 3 - i)?,
            "mark lost"
        );
    }
    ensure!(cx.update(|_,app|matches!(&desk.read(app).page,Page::Today(d) if d.readable==8 && d.picks.iter().all(|p|p.read)))?);
    Ok(())
}

pub(super) async fn compare(
    desk: &Entity<Desk>,
    path: &Path,
    cx: &mut AsyncWindowContext,
) -> Result<()> {
    save(desk, path, "home", cx).await?;
    press("notebook", cx).await?;
    save(desk, path, "list", cx).await?;
    press("comment", cx).await?;
    save(desk, path, "comment", cx).await?;
    press(("pair", 0usize), cx).await?;
    save(desk, path, "choose", cx).await?;
    let anchor = cx
        .update(|_, app| {
            desk.read(app)
                .first_passage
                .as_ref()
                .map(|p| p.target.clone())
        })?
        .ok_or_else(|| anyhow::anyhow!("no selected passage"))?;
    press("extract", cx).await?;
    save(desk, path, "more", cx).await?;
    press(("pair", 0usize), cx).await?;
    save(desk, path, "comparison", cx).await?;
    ensure!(cx.update(|_,app|matches!(&desk.read(app).page,Page::Compare(p) if p.left.target==anchor && !p.left.body.is_empty() && p.right.body.is_empty() && p.right.target!=anchor))?);
    press(("source-pair", 0usize), cx).await?;
    save(desk, path, "context", cx).await?;
    ensure!(cx.update(|_,app|matches!(&desk.read(app).page,Page::Article(a) if a.focus==anchor.doc && a.capture==anchor.capture))?);
    press("back", cx).await?;
    save(desk, path, "return", cx).await?;
    press("flip", cx).await?;
    act(desk, Act::SetTheme(ColorScheme::Dark), cx)?;
    save(desk, path, "swapped", cx).await?;
    ensure!(cx.update(
        |_, app| matches!(&desk.read(app).page,Page::Compare(p) if p.right.target==anchor)
    )?);
    Ok(())
}

pub(super) async fn timebox(
    desk: &Entity<Desk>,
    path: &Path,
    cx: &mut AsyncWindowContext,
) -> Result<()> {
    save(desk, path, "home", cx).await?;
    press("five", cx).await?;
    save(desk, path, "trial", cx).await?;
    let anchor = cx
        .update(|_, app| match &desk.read(app).page {
            Page::Today(day) if day.eligible == 0 && day.picks.is_empty() => {
                day.passage.as_ref().map(|p| p.target.clone())
            }
            _ => None,
        })?
        .ok_or_else(|| anyhow::anyhow!("missing long-form fallback"))?;
    press("start-reading", cx).await?;
    save(desk, path, "original", cx).await?;
    ensure!(cx.update(|_,app|matches!(&desk.read(app).page,Page::Article(a) if a.focus==anchor.doc && a.capture==anchor.capture && !a.read && a.next.is_some()))?);
    Ok(())
}
