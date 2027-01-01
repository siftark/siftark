use super::*;

pub(super) async fn run(
    desk: &Entity<Desk>,
    path: &Path,
    cx: &mut AsyncWindowContext,
) -> Result<()> {
    let small = case() == "models-small";
    save(desk, path, "home", cx).await?;
    press("start-reading", cx).await?;
    save(desk, path, "reading", cx).await?;
    if small {
        press("open-companion", cx).await?;
        save(desk, path, "beside", cx).await?;
    }
    act(desk, Act::Edit("清晨的树影有什么变化？".into()), cx)?;
    press("model-info", cx).await?;
    save(desk, path, "initial-picker", cx).await?;
    press("manage-ai", cx).await?;
    save(desk, path, "original", cx).await?;
    press("add-provider", cx).await?;
    cx.update(|w, app| {
        let Some(Editor::Provider { name, url, key, .. }) = &desk.read(app).ai.editor else {
            panic!("no provider editor")
        };
        for (field, text) in [
            (name.clone(), "研读网关"),
            (url.clone(), "https://reader.example/v1"),
            (key.clone(), "synthetic-placeholder"),
        ] {
            field.update(app, |f, cx| f.set_value(text, w, cx));
        }
    })?;
    save(desk, path, "provider-form", cx).await?;
    press("save-editor", cx).await?;
    save(desk, path, "saved-provider", cx).await?;
    ensure!(
        cx.update(|_, app| desk.read(app).book().providers.len() == 2)?,
        "new provider missing"
    );
    press("add-model", cx).await?;
    cx.update(|w, app| {
        let Some(Editor::Model { name, model, .. }) = &desk.read(app).ai.editor else {
            panic!("no model form")
        };
        for (field, text) in [
            (
                name.clone(),
                if small {
                    "Research Pro · 适合长文阅读与资料整理的模型（加长显示名）"
                } else {
                    "Research Pro"
                },
            ),
            (model.clone(), "library/research-pro:2"),
        ] {
            field.update(app, |f, cx| f.set_value(text, w, cx));
        }
    })?;
    press("reasoning", cx).await?;
    save(desk, path, "model-form", cx).await?;
    cx.update(|_, app| desk.read(app).scroll.scroll_to_bottom())?;
    frame(cx, 120).await;
    press("save-editor", cx).await?;
    save(desk, path, "saved-model", cx).await?;
    ensure!(
        cx.update(|_, app| desk
            .read(app)
            .supplier()
            .is_some_and(|s| s.models.len() == 1 && s.has_key))?,
        "new model missing"
    );
    cx.update(|_, app| desk.read(app).scroll.scroll_to_bottom())?;
    frame(cx, 120).await;
    press(("test-model", 0usize), cx).await?;
    save(desk, path, "before-probe", cx).await?;
    press("save-editor", cx).await?;
    save(desk, path, "tested", cx).await?;
    ensure!(
        cx.update(|_, app| desk
            .read(app)
            .notice
            .as_ref()
            .is_some_and(|s| s.contains("成功")))?,
        "probe failed"
    );
    press("tab-rules", cx).await?;
    press("web", cx).await?;
    save(desk, path, "rules", cx).await?;
    ensure!(cx.update(|_, app| !desk.read(app).book().web)?);
    press("back", cx).await?;
    save(desk, path, "restored", cx).await?;
    ensure!(cx.update(|_, app| desk.read(app).composer.read(app).value().contains("树影"))?);
    press("model-info", cx).await?;
    press(("choose-model", 1usize), cx).await?;
    press(("effort", 3usize), cx).await?;
    save(desk, path, "picker", cx).await?;
    ensure!(cx.update(|_, app| desk.read(app).choice().effort == "high")?);
    press("close-options", cx).await?;
    press("chat-scope", cx).await?;
    save(desk, path, "scope", cx).await?;
    press("close-options", cx).await?;
    press("chat-context", cx).await?;
    save(desk, path, "context", cx).await?;
    press("close-options", cx).await?;
    press("chat-rights", cx).await?;
    if cx.update(|_, app| desk.read(app).nav.features.vault_enabled)? {
        press("x-vault", cx).await?;
        ensure!(cx.update(|_, app| desk.read(app).ai.x_vault)?);
    }
    press("notes", cx).await?;
    save(desk, path, "rights", cx).await?;
    press("close-options", cx).await?;
    press("send", cx).await?;
    save(desk, path, "confirm", cx).await?;
    press("back-draft", cx).await?;
    ensure!(cx.update(|_, app| desk.read(app).composer.read(app).value().contains("树影"))?);
    press("send", cx).await?;
    press("grant-once", cx).await?;
    for _ in 0..100 {
        frame(cx, 100).await;
        if cx.update(|_, app| {
            desk.read(app)
                .current_chat()
                .is_some_and(|c| c.messages.len() == 2)
        })? {
            break;
        }
    }
    save(desk, path, "answer", cx).await?;
    ensure!(
        cx.update(|_, app| {
            let d = desk.read(app);
            d.choice().effort == "high"
                && !d.ai.notes
                && !d.ai.x_vault
                && !d.web
                && !d.ai.calc
                && matches!(d.route, Route::Beside(..)) == small
                && d.current_chat().is_some_and(|c| {
                    c.messages.len() == 2
                        && c.messages[1]
                            .model_name
                            .as_ref()
                            .is_some_and(|s| s.contains("Research Pro"))
                        && !c.messages[1].sources.is_empty()
                })
        })?,
        "typed answer with source, model and reset grants"
    );
    act(desk, Act::SetTheme(ColorScheme::Dark), cx)?;
    save(desk, path, "dark", cx).await?;
    press("model-info", cx).await?;
    save(desk, path, "dark-picker", cx).await?;
    Ok(())
}
