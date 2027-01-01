//! TestPlatform + offscreen Metal. No NSApplication, native window or operating-system input.
//! The CLI must provide an isolated fixture library and a new capture directory.
use crate::desk::*;
use crate::protocol::ColorScheme;
use anyhow::{Context as _, Result, ensure};
use gpui::*;
use gpui_component::{ActiveTheme, ThemeMode};
use std::{
    path::{Path, PathBuf},
    time::Duration,
};

thread_local! {
    static CONTROLS: std::cell::RefCell<std::collections::HashMap<ElementId,Point<Pixels>>> = std::cell::RefCell::default();
}

pub fn register(button: Div, id: ElementId) -> Div {
    button.on_children_prepainted(move |children, _, _| {
        if let Some(bounds) = children.first() {
            CONTROLS.with_borrow_mut(|map| map.insert(id.clone(), bounds.center()));
        }
    })
}

async fn press(id: impl Into<ElementId>, cx: &mut AsyncWindowContext) -> Result<()> {
    let id = id.into();
    CONTROLS.with_borrow_mut(|map| map.clear());
    draw(cx)?;
    let point = CONTROLS
        .with_borrow(|map| map.get(&id).copied())
        .ok_or_else(|| anyhow::anyhow!("Control not drawn: {id:?}"))?;
    println!("click {id:?} {point:?}");
    click(point.x.into(), point.y.into(), cx).await
}

fn case() -> String {
    std::env::var("CLIP_NATIVE_QA_CASE").unwrap_or_default()
}

fn compact() -> bool {
    std::env::var_os("CLIP_NATIVE_QA").is_some()
        && matches!(
            case().as_str(),
            "compact"
                | "study-small"
                | "beside-small"
                | "models-small"
                | "feed-small"
                | "sequence-small"
                | "compare-small"
                | "browser-small"
                | "workbench-small"
        )
}

fn split_breakpoint() -> bool {
    case() == "layout-stress-980"
}

fn validate_root() {
    let root = PathBuf::from(
        std::env::var_os("SIFTARK_LIBRARY_ROOT")
            .or_else(|| std::env::var_os("CLIP_LIBRARY_ROOT"))
            .expect("test library required"),
    );
    assert!(root.is_absolute() && std::env::var_os("CLIP_NATIVE_SAMPLE_ROOT").is_none());
    let parent = root.parent().unwrap().canonicalize().unwrap();
    assert!(
        parent.starts_with(std::env::temp_dir().canonicalize().unwrap())
            || parent.starts_with(Path::new("/tmp").canonicalize().unwrap())
    );
    if case() == "posts" {
        assert!(!crate::bridge::sample_mode() && !root.is_symlink());
        assert_eq!(
            std::fs::read_to_string(root.join(".native-post-fixture")).unwrap(),
            "public-text-only\n"
        );
    } else if matches!(
        case().as_str(),
        "limits"
            | "reader"
            | "pictures"
            | "agent"
            | "models"
            | "models-small"
            | "appearance"
            | "beside"
            | "beside-small"
            | "paired"
            | "hint"
            | "long"
            | "feed"
            | "feed-small"
            | "browser"
            | "browser-small"
            | "workbench"
            | "workbench-small"
            | "layout-stress"
            | "layout-stress-980"
            | "batch"
    ) {
        assert!(!crate::bridge::sample_mode() && !root.is_symlink());
        assert_eq!(
            std::fs::read_to_string(root.join(match case().as_str() {
                "reader" | "pictures" | "paired" | "hint" | "long" => ".native-reader-fixture",
                "agent" | "beside" | "beside-small" | "models" | "models-small" =>
                    ".native-agent-fixture",
                "feed" | "feed-small" | "batch" => ".native-feed-fixture",
                "browser" | "browser-small" => ".native-browser-fixture",
                "workbench" | "workbench-small" | "layout-stress" | "layout-stress-980" =>
                    ".native-workbench-fixture",
                _ => ".native-settings-fixture",
            }))
            .unwrap(),
            "synthetic\n"
        );
    } else {
        assert!(crate::bridge::sample_mode() && !root.exists());
    }
}

#[cfg(target_os = "macos")]
pub fn run() -> Result<()> {
    use gpui_platform_apple::{AppleTextSystem, metal_renderer::MetalHeadlessRenderer};
    use std::{
        sync::{Arc, mpsc},
        time::Instant,
    };

    let path = PathBuf::from(
        std::env::var_os("CLIP_NATIVE_QA")
            .ok_or_else(|| anyhow::anyhow!("headless tests need a capture directory"))?,
    );
    ensure!(
        path.is_absolute() && !case().is_empty(),
        "test path and case required"
    );
    let parent = path
        .parent()
        .context("test capture directory")?
        .canonicalize()?;
    ensure!(
        parent.starts_with(std::env::temp_dir().canonicalize()?)
            || parent.starts_with(Path::new("/tmp").canonicalize()?),
        "artifacts require a temporary directory"
    );
    validate_root();
    std::fs::create_dir(&path)?;
    let mut test_app = HeadlessAppContext::with_platform(
        Arc::new(AppleTextSystem::new()),
        Arc::new(crate::assets::AppAssets),
        || Ok(Some(Box::new(MetalHeadlessRenderer::new()?))),
    );
    test_app.update(crate::initialize);
    let dimensions = if compact() {
        size(px(810.), px(590.))
    } else if split_breakpoint() {
        size(px(980.), px(680.))
    } else {
        size(px(1190.), px(800.))
    };
    let (tx, rx) = mpsc::channel();
    let window = test_app.open_window(dimensions, |window, cx| {
        let desk = cx.new(|cx| Desk::new(window, cx));
        let root = cx.new(|cx| gpui_component::Root::new(desk.clone(), window, cx));
        window
            .spawn(cx, async move |cx| {
                let result = match case().as_str() {
                    "reader" | "pictures" => test_reader(&desk, &path, cx).await,
                    "posts" => test_posts(&desk, &path, cx).await,
                    "workbench" | "workbench-small" => test_workbench(&desk, &path, cx).await,
                    "layout-stress" | "layout-stress-980" => {
                        test_layout_stress(&desk, &path, cx).await
                    }
                    "browser" | "browser-small" => collect::browser(&desk, &path, cx).await,
                    "compare" | "compare-small" => study::compare(&desk, &path, cx).await,
                    "long" => study::timebox(&desk, &path, cx).await,
                    "study" | "study-small" => study::run(&desk, &path, cx).await,
                    "batch" | "batch-demo" => collect::batch(&desk, &path, cx).await,
                    "feed" | "feed-small" | "feed-demo" => collect::feed(&desk, &path, cx).await,
                    "sequence" | "sequence-small" => study::read_sequence(&desk, &path, cx).await,
                    "intake" => test_intake(&desk, &path, cx).await,
                    "beside" | "beside-small" | "side-demo" | "paired" | "hint" => {
                        companion::run(&desk, &path, cx).await
                    }
                    "models" | "models-small" => models::run(&desk, &path, cx).await,
                    "agent" => test_agent(&desk, &path, cx).await,
                    "limits" => test_limits(&desk, &path, cx).await,
                    "appearance" => test_appearance(&desk, &path, cx).await,
                    "compact" => test_compact(&desk, &path, cx).await,
                    "sample" => test(&desk, &path, cx).await,
                    _ => Err(anyhow::anyhow!("unknown headless case")),
                };
                let _ = tx.send(result);
            })
            .detach();
        root
    })?;
    test_app.simulate_window_scale_factor_change(window.into(), 2.);
    println!(
        "HeadlessAppContext · TestPlatform · MetalHeadlessRenderer · {}",
        case()
    );
    // GPUI uses virtual time here. Pace it against wall time so the real private
    // stdio child can answer, including cancellation and delayed-response cases.
    let start = Instant::now();
    let mut previous = start;
    loop {
        test_app.run_until_parked();
        match rx.try_recv() {
            Ok(result) => {
                result?;
                println!("Offscreen regression passed");
                return Ok(());
            }
            Err(mpsc::TryRecvError::Empty) => {}
            Err(mpsc::TryRecvError::Disconnected) => anyhow::bail!("test stopped unexpectedly"),
        }
        ensure!(
            start.elapsed() < Duration::from_secs(120),
            "offscreen test timed out"
        );
        std::thread::sleep(Duration::from_millis(10));
        let now = Instant::now();
        test_app.advance_clock(now - previous);
        previous = now;
    }
}

#[cfg(not(target_os = "macos"))]
pub fn run() -> Result<()> {
    anyhow::bail!("the offscreen Metal test runner requires macOS")
}

// Hit testing and image capture use the same freshly drawn GPUI scene.
fn draw(cx: &mut AsyncWindowContext) -> Result<()> {
    cx.update(|window, app| {
        crate::ui::clear_audit();
        window.refresh();
        window.draw(app).clear(app);
    })
}
async fn frame(cx: &mut AsyncWindowContext, ms: u64) {
    cx.background_executor()
        .timer(Duration::from_millis(ms))
        .await;
}
async fn save(
    desk: &Entity<Desk>,
    path: &Path,
    key: &str,
    cx: &mut AsyncWindowContext,
) -> Result<()> {
    // Allow a slow worker to return under concurrent release builds. Still require
    // an actual loaded page for every screenshot and subsequent assertion.
    for _ in 0..200 {
        frame(cx, 80).await;
        if cx.update(|_, app| {
            let state = desk.read(app);
            !matches!(state.page, Page::Loading)
                && !matches!(state.split_article, SplitDetail::Loading)
                && !matches!(state.split_vault, SplitVault::Loading)
                && !state.busy()
                && !state.collecting()
        })? {
            break;
        }
    }
    frame(cx, 210).await;
    draw(cx)?;
    cx.update(|w, app| -> Result<()> {
        let state = desk.read(app);
        println!(
            "{key}  {:?}  panel={}  connected={}",
            state.route,
            state.panel.is_some(),
            state.connected
        );
        w.render_to_image()?.save(path.join(format!("{key}.png")))?;
        crate::ui::assert_layout_clean(w.viewport_size())
            .with_context(|| format!("layout audit failed at {key}"))?;
        ensure!(
            state.connected && !matches!(state.page, Page::Error(_) | Page::Loading),
            "view failed at {key}"
        );
        Ok(())
    })??;
    Ok(())
}
async fn click(x: f32, y: f32, cx: &mut AsyncWindowContext) -> Result<()> {
    draw(cx)?;
    let position = point(px(x), px(y));
    let modifiers = Modifiers::default();
    cx.update(|w, app| {
        w.dispatch_event(
            PlatformInput::MouseDown(MouseDownEvent {
                position,
                modifiers,
                button: MouseButton::Left,
                click_count: 1,
                first_mouse: false,
            }),
            app,
        );
    })?;
    // InteractiveText registers the release listener in the frame following mouse-down.
    frame(cx, 85).await;
    draw(cx)?;
    cx.update(|w, app| {
        w.dispatch_event(
            PlatformInput::MouseUp(MouseUpEvent {
                position,
                modifiers,
                button: MouseButton::Left,
                click_count: 1,
            }),
            app,
        );
    })
}
fn act(desk: &Entity<Desk>, a: Act, cx: &mut AsyncWindowContext) -> Result<()> {
    cx.update(|w, app| desk.update(app, |s, cx| s.act(a, w, cx)))
}
mod collect;
mod companion;
mod models;
mod study;
async fn test(desk: &Entity<Desk>, path: &Path, cx: &mut AsyncWindowContext) -> Result<()> {
    save(desk, path, "home", cx).await?;
    ensure!(
        cx.update(|_, app| desk.read(app).nav.total == 8)?,
        "use a fresh sample"
    );
    press(("chat", 0usize), cx).await?;
    save(desk, path, "chat", cx).await?;
    let first = cx
        .update(|_, app| match &desk.read(app).page {
            Page::Chat(c) => c.messages.last()?.sources.first()?.target.clone(),
            _ => None,
        })?
        .ok_or_else(|| anyhow::anyhow!("recent conversation did not open"))?;
    click(756., 198., cx).await?;
    save(desk, path, "quote", cx).await?;
    ensure!(cx.update(|_,app|matches!(&desk.read(app).page,Page::Article(a) if a.focus.is_some() && a.focus==first.doc))?);
    act(desk, Act::NoteAt(first.doc.clone()), cx)?;
    frame(cx, 200).await;
    cx.update(|w, app| {
        desk.read(app).note.clone().update(app, |s, cx| {
            s.set_value("这段可以放进下次的阅读实验。", w, cx)
        })
    })?;
    act(desk, Act::SaveNote, cx)?;
    save(desk, path, "notes", cx).await?;
    ensure!(
        cx.update(|_, app| matches!(&desk.read(app).page,Page::Article(a) if !a.notes.is_empty()))?
    );
    act(desk, Act::ClosePanel, cx)?;
    act(desk, Act::Theme, cx)?;
    save(desk, path, "dark-reader", cx).await?;
    press(("chat", 0usize), cx).await?;
    save(desk, path, "dark-chat", cx).await?;
    act(desk, Act::Theme, cx)?;
    let mut start = first.clone();
    start.doc = None;
    act(desk, Act::Locate(start), cx)?;
    save(desk, path, "brief", cx).await?;
    ensure!(
        cx.update(|_, app| matches!(&desk.read(app).page, Page::Article(a) if a.points.len()==3))?,
        "missing summary"
    );
    act(desk, Act::ToggleSummary, cx)?;
    save(desk, path, "summary", cx).await?;
    let anchor = cx
        .update(|_, app| match &desk.read(app).page {
            Page::Article(a) => Some(
                a.target(Some(
                    a.summary
                        .iter()
                        .find_map(|line| line.refs.first())?
                        .doc
                        .clone(),
                )),
            ),
            _ => None,
        })?
        .ok_or_else(|| anyhow::anyhow!("no anchor to read"))?;
    act(desk, Act::Locate(anchor.clone()), cx)?;
    save(desk, path, "summary-quote", cx).await?;
    ensure!(
        cx.update(
            |_, app| matches!(&desk.read(app).page, Page::Article(a) if a.focus==anchor.doc)
        )?,
        "summary anchor"
    );
    act(
        desk,
        Act::Command(
            "bookmark",
            serde_json::json!({"capture":anchor.capture,"doc":anchor.doc}),
        ),
        cx,
    )?;
    save(desk, path, "bookmark", cx).await?;
    ensure!(
        cx.update(
            |_, app| matches!(&desk.read(app).page, Page::Article(a) if a.bookmark==anchor.doc)
        )?,
        "bookmark"
    );
    act(desk, Act::OpenPanel(Panel::Export), cx)?;
    act(desk, Act::Export, cx)?;
    save(desk, path, "export", cx).await?;
    let file = cx
        .update(|_, app| desk.read(app).exported.clone())?
        .ok_or_else(|| anyhow::anyhow!("no export"))?;
    ensure!(
        std::fs::read_to_string(&file)?.contains("写作时") && file.with_extension("json").is_file()
    );
    act(desk, Act::ClosePanel, cx)?;
    cx.update(|w, app| w.dispatch_action(Box::new(crate::FindClips), app))?;
    frame(cx, 180).await;
    for key in ["树", "荫"] {
        cx.update(|w, app| {
            w.dispatch_keystroke(
                Keystroke {
                    modifiers: Modifiers::default(),
                    key: key.to_string(),
                    key_char: Some(key.to_owned()),
                },
                app,
            )
        })?;
    }
    frame(cx, 400).await;
    save(desk, path, "search", cx).await?;
    ensure!(
        cx.update(|_, app| matches!(&desk.read(app).page,Page::Hits(h) if !h.items.is_empty()))?,
        "search"
    );
    press(("result", 0usize), cx).await?;
    save(desk, path, "search-reading", cx).await?;
    ensure!(
        cx.update(|_, app| matches!(&desk.read(app).page,Page::Article(a) if a.focus.is_some()))?,
        "open result"
    );
    press(("topic", 0usize), cx).await?;
    save(desk, path, "topic", cx).await?;
    ensure!(
        cx.update(|_, app| matches!(&desk.read(app).page,Page::Shelf(l) if l.total==3))?,
        "topic filter"
    );
    press("collect", cx).await?;
    save(desk, path, "capture", cx).await?;
    ensure!(
        cx.update(|_, app| desk.read(app).route == Route::Capture)?,
        "capture"
    );
    act(desk, Act::Intent("site_entry"), cx)?;
    cx.update(|w, app| {
        desk.read(app).address.clone().update(app, |s, cx| {
            s.set_value("https://architecture.example/", w, cx)
        });
        desk.read(app)
            .purpose
            .clone()
            .update(app, |s, cx| s.set_value("下次写读书笔记时再看。", w, cx));
    })?;
    act(desk, Act::Capture, cx)?;
    save(desk, path, "registered", cx).await?;
    let rid = cx
        .update(|_, app| match &desk.read(app).page {
            Page::Article(a) if a.status == "registered" => Some(a.id.clone()),
            _ => None,
        })?
        .ok_or_else(|| anyhow::anyhow!("site registration failed"))?;
    act(desk, Act::OpenPanel(Panel::Details), cx)?;
    cx.update(|w, app| {
        desk.read(app)
            .title_input
            .clone()
            .update(app, |s, cx| s.set_value("建筑与生活", w, cx))
    })?;
    act(desk, Act::Metadata("title"), cx)?;
    save(desk, path, "renamed", cx).await?;
    cx.update(|w, app| {
        desk.read(app)
            .tag_input
            .clone()
            .update(app, |s, cx| s.set_value("灵感", w, cx))
    })?;
    act(desk, Act::Metadata("tag"), cx)?;
    save(desk, path, "tags", cx).await?;
    ensure!(cx.update(|_,app|matches!(&desk.read(app).page, Page::Article(a) if a.title=="建筑与生活" && a.tags==["灵感"]))?,"metadata");
    act(desk, Act::ClosePanel, cx)?;
    act(
        desk,
        Act::Command(
            "mark",
            serde_json::json!({"rid":rid,"field":"pin","enabled":true}),
        ),
        cx,
    )?;
    save(desk, path, "pinned", cx).await?;
    ensure!(
        cx.update(
            |_, app| matches!(&desk.read(app).page, Page::Article(a) if a.pinned)
                && desk.read(app).nav.total == 9
        )?,
        "pin"
    );
    ensure!(cx.update(|_,app|matches!(&desk.read(app).page,Page::Article(a) if !a.readable && a.docs.is_empty() && a.notes.len()==1))?, "personal note must not be an article");
    act(
        desk,
        Act::Go(Route::Search(
            "下次写读书笔记".into(),
            None,
            None,
            SearchMode::Keyword,
        )),
        cx,
    )?;
    save(desk, path, "find-note", cx).await?;
    ensure!(cx.update(|_,app|matches!(&desk.read(app).page,Page::Hits(h) if h.items.first().is_some_and(|t|t.note.is_some())))?,"note search");
    press(("result", 0usize), cx).await?;
    save(desk, path, "note-attribution", cx).await?;
    ensure!(
        cx.update(|_, app| desk.read(app).panel == Some(Panel::Notes)
            && desk.read(app).hit_note.is_some())?,
        "locate user note"
    );
    act(desk, Act::ClosePanel, cx)?;
    press("usage", cx).await?;
    save(desk, path, "usage", cx).await?;
    ensure!(
        cx.update(|_, app| matches!(desk.read(app).page, Page::Settings(_)))?,
        "usage"
    );
    press("activity", cx).await?;
    save(desk, path, "activity", cx).await?;
    ensure!(
        cx.update(|_, app| matches!(desk.read(app).page, Page::Activity(_)))?,
        "activity"
    );
    press("chat-history", cx).await?;
    save(desk, path, "history", cx).await?;
    ensure!(
        cx.update(|_, app| matches!(&desk.read(app).page,Page::History(h) if h.total==3))?,
        "history"
    );
    cx.update(|w, app| {
        desk.read(app).search.clone().update(app, |s, cx| {
            s.replace_text_in_range(None, "笔记入口", w, cx)
        })
    })?;
    frame(cx, 370).await;
    save(desk, path, "history-filter", cx).await?;
    ensure!(cx.update(|_,app|matches!(&desk.read(app).page,Page::History(h) if h.total==1 && h.items[0].excerpt.contains("笔记入口")))?,"history search");
    click(480., 222., cx).await?;
    save(desk, path, "history-open", cx).await?;
    ensure!(cx.update(|_,app|matches!(&desk.read(app).page, Page::Chat(c)
        if c.messages.last().and_then(|m|m.sources.first()).and_then(|s|s.target.as_ref())==Some(&first)))?, "history must retain source");
    click(756., 198., cx).await?;
    save(desk, path, "history-quote", cx).await?;
    ensure!(cx.update(|_,app|matches!(&desk.read(app).page,Page::Article(a) if a.focus.is_some() && a.focus==first.doc))?, "history quote target");
    act(desk, Act::Back, cx)?;
    save(desk, path, "history-return-chat", cx).await?;
    act(desk, Act::Back, cx)?;
    save(desk, path, "history-return-list", cx).await?;
    ensure!(
        cx.update(
            |_, app| matches!(&desk.read(app).page,Page::History(h) if h.total==1)
                && desk.read(app).search.read(app).value() == "笔记入口"
        )?,
        "restore history query"
    );
    Ok(())
}

async fn drop_files(files: Vec<PathBuf>, cx: &mut AsyncWindowContext) -> Result<()> {
    let position = point(px(515.), px(280.));
    let paths = ExternalPaths(files.into_iter().collect());
    for event in [
        FileDropEvent::Entered { position, paths },
        FileDropEvent::Pending { position },
        FileDropEvent::Submit { position },
        FileDropEvent::Ended,
    ] {
        draw(cx)?;
        cx.update(|w, app| {
            w.dispatch_event(PlatformInput::FileDrop(event), app);
        })?;
        frame(cx, 50).await;
    }
    Ok(())
}

async fn test_intake(desk: &Entity<Desk>, path: &Path, cx: &mut AsyncWindowContext) -> Result<()> {
    let source = path.join("步行路线.MD");
    std::fs::write(&source, "走到河岸时，向右进入松林。")?;
    let second = path.join("另一份文章.md");
    let link = "https://walk.example/guide";
    save(desk, path, "home", cx).await?;
    cx.update(|w, app| {
        desk.read(app)
            .composer
            .clone()
            .update(app, |s, cx| s.replace_text_in_range(None, link, w, cx))
    })?;
    save(desk, path, "url", cx).await?;
    click(1060., 752., cx).await?;
    save(desk, path, "prefilled", cx).await?;
    ensure!(
        cx.update(|_, app| {
            let d = desk.read(app);
            d.route == Route::Capture && d.address.read(app).value() == link && d.nav.total == 8
        })?,
        "new link must not auto-submit"
    );
    drop_files(vec![source.clone()], cx).await?;
    save(desk, path, "attachment", cx).await?;
    ensure!(
        cx.update(|_, app| desk.read(app).file.as_ref() == Some(&source))?,
        "drop into form"
    );
    drop_files(vec![second.clone()], cx).await?;
    save(desk, path, "replacement", cx).await?;
    ensure!(
        cx.update(|_, app| {
            let d = desk.read(app);
            d.file.as_ref() == Some(&source) && d.notice.is_some() && d.nav.total == 8
        })?,
        "overwrite"
    );
    act(desk, Act::Dismiss, cx)?;
    act(desk, Act::Capture, cx)?;
    save(desk, path, "imported", cx).await?;
    ensure!(cx.update(|_,app|matches!(&desk.read(app).page,Page::Article(a) if a.readable && !a.docs.is_empty() && desk.read(app).nav.total==9))?, "import");
    ensure!(std::fs::read_to_string(&source)? == "走到河岸时，向右进入松林。");
    act(desk, Act::Dismiss, cx)?;
    drop_files(vec![source.clone(), second], cx).await?;
    save(desk, path, "multiple", cx).await?;
    ensure!(
        cx.update(|_, app| {
            let d = desk.read(app);
            d.file.as_ref() == Some(&source) && d.drop_queue.len() == 1 && d.notice.is_some()
        })?,
        "multiple files"
    );
    act(desk, Act::Dismiss, cx)?;
    act(desk, Act::ClearFile, cx)?;
    cx.update(|_, app| desk.update(app, |d, _| d.drop_queue.clear()))?;
    drop_files(vec![source.clone()], cx).await?;
    save(desk, path, "dropped", cx).await?;
    ensure!(
        cx.update(|_, app| {
            let d = desk.read(app);
            d.route == Route::Capture && d.file.as_ref() == Some(&source)
        })?,
        "drop on reader"
    );
    act(desk, Act::Capture, cx)?;
    save(desk, path, "need-link", cx).await?;
    ensure!(
        cx.update(|_, app| {
            matches!(&desk.read(app).page, Page::Article(a) if a.readable && !a.docs.is_empty() && desk.read(app).nav.total == 10)
        })?,
        "local doc without url"
    );
    act(desk, Act::Dismiss, cx)?;
    act(desk, Act::ClearFile, cx)?;
    drop_files(vec![path.join("url.png")], cx).await?;
    cx.update(|w, app| {
        desk.read(app).purpose.clone().update(app, |s, cx| {
            s.replace_text_in_range(None, "漫步备忘", w, cx)
        })
    })?;
    save(desk, path, "photo-form", cx).await?;
    act(desk, Act::Capture, cx)?;
    save(desk, path, "photo", cx).await?;
    ensure!(cx.update(|_,app|matches!(&desk.read(app).page,Page::Article(a) if a.images.len()==1 && a.docs.is_empty() && !a.readable && a.notes.len()==1 && desk.read(app).nav.total==11))?, "local image");
    act(
        desk,
        Act::Go(Route::Search(
            "漫步备忘".into(),
            None,
            None,
            SearchMode::Keyword,
        )),
        cx,
    )?;
    save(desk, path, "photo-find", cx).await?;
    ensure!(cx.update(|_,app|matches!(&desk.read(app).page,Page::Hits(h) if h.items.len()==1 && h.items[0].note.is_some()))?, "note attribution");
    Ok(())
}

thread_local! {
    static RECOVERY: std::cell::Cell<Option<Bounds<Pixels>>> = const { std::cell::Cell::new(None) };
}

pub fn recovery_bounds(children: Vec<Bounds<Pixels>>, _: &mut Window, _: &mut App) {
    RECOVERY.set(children.first().copied());
}

async fn test_agent(desk: &Entity<Desk>, path: &Path, cx: &mut AsyncWindowContext) -> Result<()> {
    act(desk, Act::Go(Route::home()), cx)?;
    save(desk, path, "library", cx).await?;
    ensure!(cx.update(|_, app| desk.read(app).nav.total == 1 && desk.read(app).nav.ai_ready)?);
    press(("entry", 0usize), cx).await?;
    save(desk, path, "reading", cx).await?;
    let original = cx
        .update(|_, app| {
            desk.read(app)
                .active_article()
                .and_then(|a| a.capture.clone())
        })?
        .ok_or_else(|| anyhow::anyhow!("missing fixture article"))?;
    for (i, (question, frame_name, n)) in [
        ("树影有什么变化？", "answer", 2),
        ("走到石桥时做什么？", "followup", 4),
        ("先等一下。", "working", 5),
        ("还能从这一段看出什么？", "unverified", 6),
    ]
    .iter()
    .enumerate()
    {
        cx.update(|w, app| {
            desk.read(app).composer.clone().update(app, |input, cx| {
                input.replace_text_in_range(None, question, w, cx)
            })
        })?;
        press("send", cx).await?;
        for _ in 0..90 {
            frame(cx, 85).await;
            if cx.update(|_,app|matches!(&desk.read(app).page,Page::Chat(c) if c.messages.len()>=*n && c.active.as_ref().is_some_and(crate::protocol::Run::busy)==(i==2)))? {
                break;
            }
        }
        save(desk, path, frame_name, cx).await?;
        ensure!(cx.update(|_,app|matches!(&desk.read(app).page,Page::Chat(c) if c.messages.len()==*n && !c.messages.iter().any(|m|m.text.contains("999"))))?, "visible answers at {frame_name}");
        if i < 2 {
            ensure!(cx.update(|_,app|matches!(&desk.read(app).page,Page::Chat(c)
                if c.active.is_none() && c.messages.last().and_then(|m|m.sources.first()).and_then(|s|s.target.as_ref()).is_some_and(|t| t.capture.as_ref()==Some(&original) && t.doc.is_some())))?, "validated source at {frame_name}");
            if i == 0 {
                act(desk, Act::ShowSteps, cx)?;
                save(desk, path, "verification", cx).await?;
                ensure!(cx.update(|_,app|matches!(&desk.read(app).page,Page::Chat(c)
                    if c.events.iter().any(|e|e.label.contains("修正")) && c.events.iter().any(|e|e.label.contains("核对"))))?, "SDK feedback missing");
            }
        } else if i == 2 {
            press("stop", cx).await?;
            for _ in 0..45 {
                frame(cx, 85).await;
                if cx.update(|_,app|matches!(&desk.read(app).page,Page::Chat(c) if c.active.as_ref().is_some_and(|r|r.state=="cancelled")))? {
                    break;
                }
            }
            save(desk, path, "cancelled", cx).await?;
            ensure!(cx.update(|_,app|matches!(&desk.read(app).page,Page::Chat(c) if c.active.as_ref().is_some_and(|r|r.state=="cancelled")))?,"cancel");
        } else {
            ensure!(cx.update(|_,app|matches!(&desk.read(app).page,Page::Chat(c)
                if c.active.as_ref().is_some_and(|r|r.state=="failed" && r.label.contains("原文支持"))))?, "grounding failure");
        }
    }
    let session = cx.update(|_, app| match &desk.read(app).page {
        Page::Chat(c) => c.id.clone(),
        _ => unreachable!(),
    })?;
    let gap = cx.update(|_, app| {
        let scroll = &desk.read(app).scroll;
        scroll.max_offset().y + scroll.offset().y
    })?;
    ensure!(
        gap.abs() <= px(2.),
        "failed turn left the viewport {gap:?} above the end"
    );
    let recovery = RECOVERY
        .get()
        .ok_or_else(|| anyhow::anyhow!("missing recovery button"))?
        .center();
    println!("failure button center {recovery:?}, distance to bottom {gap:?}");
    click(recovery.x.into(), recovery.y.into(), cx).await?;
    save(desk, path, "recover-source", cx).await?;
    ensure!(cx.update(|_,app|matches!(&desk.read(app).page, Page::Article(a) if a.capture.as_ref()==Some(&original)))?, "failure source");
    act(desk, Act::Back, cx)?;
    save(desk, path, "return", cx).await?;
    // Follow a link in an older answer, then return to that answer rather than the footer.
    let reading_offset = cx.update(|_, app| {
        let scroll = &desk.read(app).scroll;
        let offset = point(px(0.), -scroll.max_offset().y / 2.);
        scroll.set_offset(offset);
        offset
    })?;
    ensure!(reading_offset.y < -px(10.));
    let source = cx.update(|_, app| match &desk.read(app).page {
        Page::Chat(c) => c.messages[1].sources[0].target.clone().unwrap(),
        _ => unreachable!(),
    })?;
    act(desk, Act::Locate(source), cx)?;
    save(desk, path, "older-source", cx).await?;
    act(desk, Act::Back, cx)?;
    save(desk, path, "return-position", cx).await?;
    let restored = cx.update(|_, app| desk.read(app).scroll.offset())?;
    ensure!(
        (restored.y - reading_offset.y).abs() <= px(2.),
        "scroll restoration {restored:?} expected {reading_offset:?}"
    );
    click(1097., 26., cx).await?;
    save(desk, path, "restart", cx).await?;
    ensure!(
        cx.update(
            |_, app| matches!(&desk.read(app).route, Route::Restart{session:id,..} if id==&session)
        )?,
        "restart"
    );
    act(desk, Act::Edit("只看新问题，树影怎么移动？".into()), cx)?;
    click(1060., 752., cx).await?;
    for _ in 0..65 {
        frame(cx, 85).await;
        if cx.update(|_,app|matches!(&desk.read(app).page,Page::Chat(c) if c.id != session && c.active.is_none()))? {
            break;
        }
    }
    save(desk, path, "same-source", cx).await?;
    ensure!(cx.update(|_,app|matches!(&desk.read(app).page, Page::Chat(c) if c.id!=session && c.messages.len()==2 &&
        c.messages.last().and_then(|m|m.sources.first()).and_then(|s|s.target.as_ref()).is_some_and(|t|t.capture.as_ref()==Some(&original))))?, "new conversation retains current source");
    Ok(())
}

async fn test_posts(desk: &Entity<Desk>, path: &Path, cx: &mut AsyncWindowContext) -> Result<()> {
    act(desk, Act::Go(Route::home()), cx)?;
    save(desk, path, "posts", cx).await?;
    let expected = cx
        .update(|_, app| {
            let state = desk.read(app);
            if let Page::Shelf(list) = &state.page
                && !state.nav.ai_ready
                && list.items.len() == 2
                && list.items.iter().all(|post| {
                    post.kind == "post"
                        && post.title.starts_with('@')
                        && !post.excerpt.is_empty()
                        && !post.title.contains(&post.excerpt)
                })
            {
                return Some(list.items[1].title.clone());
            }
            None
        })?
        .ok_or_else(|| anyhow::anyhow!("Use two public posts, no model, and separate bylines"))?;
    press(("entry", 1usize), cx).await?;
    save(desk, path, "post-detail", cx).await?;
    ensure!(
        cx.update(|_, app| {
            desk.read(app).active_article().is_some_and(|a| {
                a.post_author.as_ref() == Some(&expected)
                    && a.docs.len() == 1
                    && a.url.starts_with("https://x.com/")
                    && !a.url.contains('?')
                    && a.version_note
                        .as_ref()
                        .is_some_and(|n| n.contains("引用帖"))
            })
        })?,
        "Check the selected post's public text and clean permalink"
    );
    Ok(())
}

async fn test_reader(desk: &Entity<Desk>, path: &Path, cx: &mut AsyncWindowContext) -> Result<()> {
    act(desk, Act::Go(Route::home()), cx)?;
    save(desk, path, "library", cx).await?;
    ensure!(cx.update(|_, app| desk.read(app).nav.total == 1 && !desk.read(app).nav.ai_ready)?);
    press(("entry", 0usize), cx).await?;
    save(desk, path, "chinese", cx).await?;
    let anchor = cx
        .update(|_, app| {
            let state = desk.read(app);
            if let Some(a) = state.active_article()
                && !state.original
            {
                return a
                    .docs
                    .iter()
                    .find(|b| {
                        b.text.starts_with("A street")
                            && b.translated
                                .as_ref()
                                .is_some_and(|t| t.starts_with("商店还没"))
                    })
                    .map(|b| a.target(Some(b.id.clone())));
            }
            None
        })?
        .ok_or_else(|| anyhow::anyhow!("missing bilingual copy"))?;
    if case() == "pictures" {
        ensure!(cx.update(|_, app| {
            desk.read(app)
                .active_article()
                .is_some_and(|a| a.unplaced.is_empty() && a.docs[2].before.len() == 1)
        })?);
        save(desk, path, "bilingual-figure", cx).await?;
        press(("before", 0usize), cx).await?;
        save(desk, path, "picture-preview", cx).await?;
        ensure!(
            cx.update(|_, app| desk.read(app).preview.is_some())?,
            "picture was not opened"
        );
        act(desk, Act::Escape, cx)?;
        ensure!(cx.update(|_, app| desk.read(app).preview.is_none())?);
    }
    press("toggle-language", cx).await?;
    save(desk, path, "original", cx).await?;
    ensure!(cx.update(|_, app| desk.read(app).original)?);
    press("toggle-language", cx).await?;
    act(desk, Act::Locate(anchor.clone()), cx)?;
    save(desk, path, "source", cx).await?;
    ensure!(
        cx.update(|_, app| desk.read(app).original
            && desk
                .read(app)
                .active_article()
                .is_some_and(|a| a.focus == anchor.doc && a.capture == anchor.capture))?,
        "the citation must open on the source, even after reading a translation"
    );
    press("toggle-language", cx).await?;
    save(desk, path, "translated-source", cx).await?;
    ensure!(cx.update(|_, app| {
        !desk.read(app).original
            && desk
                .read(app)
                .active_article()
                .is_some_and(|a| a.focus == anchor.doc && a.capture == anchor.capture)
    })?);
    Ok(())
}

async fn test_workbench(
    desk: &Entity<Desk>,
    path: &Path,
    cx: &mut AsyncWindowContext,
) -> Result<()> {
    act(desk, Act::Go(Route::home()), cx)?;
    save(desk, path, "workbench-light", cx).await?;
    let (card_a, card_b, source_count) = cx.update(|_, app| -> Result<_> {
        let state = desk.read(app);
        let Page::Shelf(list) = &state.page else {
            anyhow::bail!("expected shelf");
        };
        ensure!(list.items.len() >= 5, "expected mixed platform items");
        Ok((
            list.items[0].id.clone(),
            list.items[1].id.clone(),
            state.nav.sources.len(),
        ))
    })??;
    ensure!(source_count >= 2, "expected multiple canonical sources");
    if compact() {
        press(("entry", 0usize), cx).await?;
        save(desk, path, "workbench-small-reader", cx).await?;
        ensure!(cx.update(|_, app| matches!(desk.read(app).page, Page::Article(_)))?);
        return Ok(());
    }
    let vault_enabled = cx.update(|_, app| desk.read(app).nav.features.vault_enabled)?;
    ensure!(cx.update(|_, app| {
        desk.read(app).active_article().is_some_and(|a| {
            a.id == card_a
                && a.source_kind == "x"
                && a.reply_count == 2
                && a.docs.iter().any(|b| b.x_role.as_deref() == Some("quote"))
        })
    })?);
    if vault_enabled {
        press("split-tab-vault", cx).await?;
        save(desk, path, "workbench-vault-thread", cx).await?;
        press(("vault-tab", 3usize), cx).await?;
        save(desk, path, "workbench-vault-storyboard", cx).await?;
        press(("vault-tab", 4usize), cx).await?;
        save(desk, path, "workbench-vault-repos", cx).await?;
        ensure!(cx.update(|_, app| {
            desk.read(app).active_vault().is_some_and(|v| {
                v.items
                    .iter()
                    .any(|r| r.kind == "repos" && !r.tags.is_empty())
            })
        })?);
        press("split-tab-reader", cx).await?;
    }
    // Rapid A -> B -> A card switching must settle cleanly on A.
    act(
        desk,
        Act::SelectCard(crate::protocol::Target::latest(&card_b)),
        cx,
    )?;
    act(
        desk,
        Act::SelectCard(crate::protocol::Target::latest(&card_a)),
        cx,
    )?;
    save(desk, path, "workbench-settled-a", cx).await?;
    ensure!(cx.update(|_, app| {
        desk.read(app)
            .active_article()
            .is_some_and(|a| a.id == card_a)
    })?);
    press(("source-chip", 0usize), cx).await?;
    save(desk, path, "workbench-filtered-x", cx).await?;
    let rich_id = cx.update(|_, app| -> Result<String> {
        let Page::Shelf(l) = &desk.read(app).page else {
            anyhow::bail!("expected shelf");
        };
        ensure!(l.items.len() == 2 && l.items.iter().all(|i| i.source_kind == "x"));
        let other = l
            .items
            .iter()
            .find(|i| i.id != card_a)
            .ok_or_else(|| anyhow::anyhow!("missing browser_x rich fixture"))?;
        Ok(other.id.clone())
    })??;
    act(
        desk,
        Act::SelectCard(crate::protocol::Target::latest(&rich_id)),
        cx,
    )?;
    save(desk, path, "workbench-rich-x", cx).await?;
    ensure!(cx.update(|_, app| {
        desk.read(app).active_article().is_some_and(|a| {
            a.id == rich_id
                && a.avatar.is_some()
                && a.reply_count == 1
                && !a.comments.is_empty()
                && a.docs.iter().any(|b| b.x_role.as_deref() == Some("quote"))
        })
    })?);
    act(
        desk,
        Act::SelectCard(crate::protocol::Target::latest(&card_a)),
        cx,
    )?;
    // Switching Shelf filter while a split article is still loading must never stall in Loading (B4).
    act(
        desk,
        Act::SelectCard(crate::protocol::Target::latest(&card_a)),
        cx,
    )?;
    act(desk, Act::Go(Route::home()), cx)?;
    save(desk, path, "workbench-b4-recovered", cx).await?;
    ensure!(cx.update(|_, app| {
        desk.read(app)
            .active_article()
            .is_some_and(|a| a.id == card_a)
    })?);
    // Locking ExportTarget::Capture must never widen to Topic when viewport shrinks (B2).
    // Locking an article draft must return None ask_scope when split_viewport flips false (B1).
    cx.update(|_, app| {
        desk.update(app, |s, _| {
            let cid = s.active_article().and_then(|a| a.capture.clone()).unwrap();
            s.export_target = Some(ExportTarget::Capture(cid.clone()));
            s.split_viewport = false;
            assert!(matches!(&s.export_target, Some(ExportTarget::Capture(x)) if x == &cid));
            assert!(s.ask_scope().is_none());
            s.split_viewport = true;
            s.export_target = None;
        });
    })?;
    // R6-B04: switching to an unreadable video in 3-pane split must strictly bind draft scope.
    cx.update(|w, app| {
        desk.update(app, |s, cx| {
            s.verify_r6_b04_draft_scope(&card_a, w, cx);
        });
    })?;
    press("source-chip-all", cx).await?;
    save(desk, path, "workbench-all-restored", cx).await?;
    act(desk, Act::OpenPanel(Panel::Notes), cx)?;
    save(desk, path, "workbench-notes-panel", cx).await?;
    act(desk, Act::ClosePanel, cx)?;
    act(desk, Act::SetTheme(ColorScheme::Dark), cx)?;
    save(desk, path, "workbench-dark", cx).await?;
    act(desk, Act::SetTheme(ColorScheme::Light), cx)?;
    act(desk, Act::Companion(None), cx)?;
    save(desk, path, "workbench-beside", cx).await?;
    ensure!(cx.update(|_, app| matches!(desk.read(app).route, Route::Beside(..)))?);
    act(desk, Act::CloseCompanion, cx)?;
    save(desk, path, "workbench-restored", cx).await?;
    ensure!(cx.update(|_, app| {
        matches!(desk.read(app).route, Route::Shelf(..))
            && desk
                .read(app)
                .active_article()
                .is_some_and(|a| a.id == card_a)
    })?);
    Ok(())
}

async fn test_layout_stress(
    desk: &Entity<Desk>,
    path: &Path,
    cx: &mut AsyncWindowContext,
) -> Result<()> {
    let check_gutter = |key: &str, dark: bool, cx: &mut AsyncWindowContext| -> Result<()> {
        cx.update(|w, app| -> Result<()> {
            crate::ui::clear_audit();
            w.refresh();
            w.draw(app).clear(app);
            crate::ui::assert_layout_clean(w.viewport_size())
                .with_context(|| format!("layout audit failed at {key}"))?;
            let nodes = crate::ui::snapshot_audit();
            let card = nodes
                .iter()
                .find(|n| n.name == "summary-card")
                .ok_or_else(|| anyhow::anyhow!("missing summary-card at {key}"))?;
            let rail = nodes
                .iter()
                .find(|n| n.name == "reader-rail")
                .ok_or_else(|| anyhow::anyhow!("missing reader-rail at {key}"))?;
            let image = w.render_to_image()?;
            image.save(path.join(format!("{key}.png")))?;
            let scale = w.scale_factor();
            let x0 = ((f32::from(card.bounds.right()) + 3.0) * scale).ceil() as u32;
            let x1 = ((f32::from(rail.bounds.left()) - 3.0) * scale)
                .floor()
                .min(image.width() as f32) as u32;
            let y0 =
                (f32::from(card.bounds.top().max(card.content_mask.top())) * scale).ceil() as u32;
            let y1 = (f32::from(card.bounds.bottom().min(card.content_mask.bottom())) * scale)
                .floor()
                .min(image.height() as f32) as u32;
            let (bg_r, bg_g, bg_b) = if dark {
                (0x1du8, 0x1du8, 0x20u8)
            } else {
                (0xffu8, 0xffu8, 0xffu8)
            };
            let mut non_bg = 0usize;
            let mut sampled = 0usize;
            for y in y0..y1 {
                for x in x0..x1 {
                    let px = image.get_pixel(x, y);
                    let dr = px[0].abs_diff(bg_r);
                    let dg = px[1].abs_diff(bg_g);
                    let db = px[2].abs_diff(bg_b);
                    sampled += 1;
                    if dr > 4 || dg > 4 || db > 4 {
                        non_bg += 1;
                    }
                }
            }
            ensure!(
                sampled > 0 && x1 > x0 && y1 > y0 && non_bg == 0,
                "pixel gutter violation at {key}: x=[{x0}..{x1}), y=[{y0}..{y1}), sampled={sampled}, non_bg={non_bg}"
            );
            println!("{key} pixel-gutter clean: x=[{x0}..{x1}) y=[{y0}..{y1}) sampled={sampled}");
            Ok(())
        })?
    };

    // Navigate to Shelf (split mode at >=980px) and select the summarized stress video entry.
    act(desk, Act::Go(Route::home()), cx)?;
    save(desk, path, "stress-initial", cx).await?;
    let stress_id = cx
        .update(|_, app| match &desk.read(app).page {
            Page::Shelf(l) => l
                .items
                .iter()
                .find(|e| e.summary)
                .or_else(|| l.items.iter().find(|e| e.kind == "video"))
                .or_else(|| l.items.first())
                .map(|e| e.id.clone()),
            _ => None,
        })?
        .ok_or_else(|| anyhow::anyhow!("missing layout stress entry"))?;
    act(
        desk,
        Act::SelectCard(crate::protocol::Target::latest(&stress_id)),
        cx,
    )?;
    save(desk, path, "stress-summary-light", cx).await?;
    ensure!(cx.update(|_, app| {
        desk.read(app)
            .active_article()
            .is_some_and(|a| a.points.len() == 5)
    })?);
    check_gutter("stress-summary-light", false, cx)?;

    // Scroll down to expose bullet 5 and verify the bottom half of the summary card gutter too.
    cx.update(|w, app| -> Result<()> {
        let card = crate::ui::snapshot_audit()
            .into_iter()
            .find(|n| n.name == "summary-card")
            .ok_or_else(|| anyhow::anyhow!("missing summary-card before scroll"))?;
        if card.bounds.bottom() > card.content_mask.bottom() {
            let handle = desk.read(app).detail_scroll.clone();
            let shift = card.bounds.bottom() - card.content_mask.bottom() + px(24.);
            handle.set_offset(point(px(0.), (handle.offset().y - shift).min(px(0.))));
            crate::ui::clear_audit();
            w.refresh();
            w.draw(app).clear(app);
        }
        Ok(())
    })??;
    check_gutter("stress-summary-scrolled-light", false, cx)?;

    // Scroll paragraph into view before hovering so the floating toolbar renders visibly on screen.
    let target_para = cx.update(|w, app| -> Result<Point<Pixels>> {
        let mut target = crate::ui::snapshot_audit()
            .into_iter()
            .filter(|n| n.name == "paragraph-box")
            .nth(1)
            .or_else(|| {
                crate::ui::snapshot_audit()
                    .into_iter()
                    .find(|n| n.name == "paragraph-box")
            })
            .ok_or_else(|| anyhow::anyhow!("missing paragraph-box"))?;
        if target.bounds.top() < target.content_mask.top() + px(24.)
            || target.bounds.bottom() > target.content_mask.bottom() - px(16.)
        {
            let handle = desk.read(app).detail_scroll.clone();
            let cur_y = handle.offset().y;
            let shift = target.bounds.top() - target.content_mask.top() - px(60.);
            handle.set_offset(point(px(0.), (cur_y - shift).min(px(0.))));
            crate::ui::clear_audit();
            w.refresh();
            w.draw(app).clear(app);
            target = crate::ui::snapshot_audit()
                .into_iter()
                .filter(|n| n.name == "paragraph-box")
                .nth(1)
                .or_else(|| {
                    crate::ui::snapshot_audit()
                        .into_iter()
                        .find(|n| n.name == "paragraph-box")
                })
                .ok_or_else(|| anyhow::anyhow!("missing paragraph-box after scroll"))?;
        }
        let center = target.bounds.center();
        ensure!(
            center.y >= target.content_mask.top() && center.y <= target.content_mask.bottom(),
            "paragraph-box center y={:.1} outside mask ({:.1}..{:.1})",
            f32::from(center.y),
            f32::from(target.content_mask.top()),
            f32::from(target.content_mask.bottom())
        );
        Ok(center)
    })??;
    cx.update(|w, app| {
        w.dispatch_event(
            PlatformInput::MouseMove(MouseMoveEvent {
                position: target_para,
                pressed_button: None,
                modifiers: Modifiers::default(),
            }),
            app,
        );
    })?;
    frame(cx, 120).await;
    save(desk, path, "stress-hover-light", cx).await?;
    let action_btn = cx.update(|_, _| -> Result<Point<Pixels>> {
        let nodes = crate::ui::snapshot_audit();
        let box_idx = nodes
            .iter()
            .enumerate()
            .filter(|(_, n)| n.name == "paragraph-box")
            .nth(1)
            .or_else(|| {
                nodes
                    .iter()
                    .enumerate()
                    .find(|(_, n)| n.name == "paragraph-box")
            })
            .map(|(i, _)| i)
            .ok_or_else(|| anyhow::anyhow!("missing hovered paragraph-box"))?;
        let tb_idx = nodes
            .iter()
            .enumerate()
            .find(|(_, n)| n.name == "paragraph-toolbar" && n.parent == Some(box_idx) && n.painted)
            .map(|(i, _)| i)
            .ok_or_else(|| anyhow::anyhow!("target paragraph toolbar not visible"))?;
        nodes
            .iter()
            .find(|n| n.name == "paragraph-toolbar-action" && n.parent == Some(tb_idx))
            .map(|n| n.bounds.center())
            .ok_or_else(|| anyhow::anyhow!("missing toolbar action button"))
    })??;
    // Move pointer to the toolbar button center and assert the SAME toolbar stays visible.
    cx.update(|w, app| {
        w.dispatch_event(
            PlatformInput::MouseMove(MouseMoveEvent {
                position: action_btn,
                pressed_button: None,
                modifiers: Modifiers::default(),
            }),
            app,
        );
    })?;
    frame(cx, 120).await;
    save(desk, path, "stress-hover-button-light", cx).await?;
    ensure!(cx.update(|_, _| {
        let nodes = crate::ui::snapshot_audit();
        let box_idx = nodes
            .iter()
            .enumerate()
            .filter(|(_, n)| n.name == "paragraph-box")
            .nth(1)
            .or_else(|| {
                nodes
                    .iter()
                    .enumerate()
                    .find(|(_, n)| n.name == "paragraph-box")
            })
            .map(|(i, _)| i);
        box_idx.is_some_and(|bi| {
            nodes
                .iter()
                .any(|n| n.name == "paragraph-toolbar" && n.parent == Some(bi) && n.painted)
        })
    })?);

    // Scroll back to top for dark mode gutter check.
    cx.update(|_, app| {
        desk.read(app)
            .detail_scroll
            .set_offset(point(px(0.), px(0.)))
    })?;
    act(desk, Act::SetTheme(ColorScheme::Dark), cx)?;
    save(desk, path, "stress-summary-dark", cx).await?;
    check_gutter("stress-summary-dark", true, cx)?;
    Ok(())
}

async fn test_limits(desk: &Entity<Desk>, path: &Path, cx: &mut AsyncWindowContext) -> Result<()> {
    save(desk, path, "fresh", cx).await?;
    ensure!(cx.update(|_, app| !desk.read(app).sample
        && !desk.read(app).nav.ai_ready
        && desk.read(app).nav.total == 0)?);
    act(desk, Act::Edit("请查找草稿".into()), cx)?;
    act(desk, Act::Submit, cx)?;
    save(desk, path, "missing-key", cx).await?;
    ensure!(cx.update(|_, app|matches!(&desk.read(app).page, Page::Settings(u) if u.summary.requests>0 && u.config.as_ref().is_some_and(|c| !c.has_key && !c.allowed)))?);
    act(desk, Act::Back, cx)?;
    save(desk, path, "draft", cx).await?;
    ensure!(
        cx.update(|_, app| desk.read(app).composer.read(app).value().as_ref() == "请查找草稿")?
    );
    act(desk, Act::Go(Route::Settings(30)), cx)?;
    save(desk, path, "connections", cx).await?;
    press("tab-usage", cx).await?;
    save(desk, path, "limits", cx).await?;
    let value = cx
        .update(|_, app| match &desk.read(app).page {
            Page::Settings(u) => u.config.as_ref().map(|c| c.limits),
            _ => None,
        })?
        .ok_or_else(|| anyhow::anyhow!("limits unavailable"))?;
    let edited = crate::protocol::Limits {
        max_model_calls: value.max_model_calls + 1,
        ..value
    };
    press(("plus", 0usize), cx).await?;
    save(desk, path, "changed", cx).await?;
    ensure!(
        cx.update(|_, app| desk.read(app).limit_edits == Some(edited))?,
        "change by clicking plus"
    );
    press("save-limits", cx).await?;
    save(desk, path, "saved", cx).await?;
    ensure!(cx.update(|_, app|matches!(&desk.read(app).page, Page::Settings(u) if u.config.as_ref().is_some_and(|c|c.limits==edited)))?);
    act(desk, Act::SetTheme(ColorScheme::Dark), cx)?;
    act(desk, Act::Go(Route::Settings(7)), cx)?;
    save(desk, path, "week", cx).await?;
    ensure!(
        cx.update(|_, app| matches!(&desk.read(app).page, Page::Settings(u) if u.trend.len()==7))?
    );
    Ok(())
}

async fn test_appearance(
    desk: &Entity<Desk>,
    path: &Path,
    cx: &mut AsyncWindowContext,
) -> Result<()> {
    save(desk, path, "reopened-in-dark", cx).await?;
    ensure!(
        cx.update(|_, app| desk.read(app).nav.theme == ColorScheme::Dark && app.theme().is_dark())?
    );
    act(desk, Act::Go(Route::Settings(30)), cx)?;
    save(desk, path, "preferences", cx).await?;
    cx.update(|_, app| desk.read(app).scroll.scroll_to_bottom())?;
    save(desk, path, "appearance", cx).await?;
    act(desk, Act::SetTheme(ColorScheme::Light), cx)?;
    save(desk, path, "light", cx).await?;
    ensure!(cx.update(
        |_, app| desk.read(app).nav.theme == ColorScheme::Light && !app.theme().is_dark()
    )?);
    act(desk, Act::SetTheme(ColorScheme::System), cx)?;
    save(desk, path, "system", cx).await?;
    ensure!(cx.update(
        |window, app| desk.read(app).nav.theme == ColorScheme::System
            && app.theme().mode == ThemeMode::from(window.appearance())
    )?);
    Ok(())
}

async fn test_compact(desk: &Entity<Desk>, path: &Path, cx: &mut AsyncWindowContext) -> Result<()> {
    save(desk, path, "compact-home", cx).await?;
    let id = cx.update(|_, app| desk.read(app).nav.chats[0].id.clone())?;
    act(desk, Act::Go(Route::Chat(id)), cx)?;
    save(desk, path, "compact-chat", cx).await?;
    let target = cx
        .update(|_, app| match &desk.read(app).page {
            Page::Chat(c) => c.messages.last()?.sources.first()?.target.clone(),
            _ => None,
        })?
        .ok_or_else(|| anyhow::anyhow!("reference missing"))?;
    act(desk, Act::Locate(target), cx)?;
    save(desk, path, "compact-read", cx).await?;
    act(desk, Act::OpenPanel(Panel::Notes), cx)?;
    save(desk, path, "compact-notes", cx).await?;
    act(desk, Act::Go(Route::Capture), cx)?;
    save(desk, path, "compact-capture", cx).await?;
    act(desk, Act::Go(Route::Settings(30)), cx)?;
    save(desk, path, "compact-settings", cx).await?;
    act(desk, Act::Go(Route::home()), cx)?;
    act(desk, Act::Edit("草地".into()), cx)?;
    act(desk, Act::Submit, cx)?;
    save(desk, path, "compact-search", cx).await?;
    ensure!(cx.update(|_, app| matches!(desk.read(app).page, Page::Hits(_)))?);
    Ok(())
}
