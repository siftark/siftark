mod assets;
mod bridge;
mod desk;
mod image_cache;
mod player;
mod protocol;
mod ui;
#[cfg(feature = "ui-test")]
mod ui_test;

#[cfg(not(feature = "ui-test"))]
use desk::Desk;
use gpui::*;

actions!(
    library,
    [
        Quit,
        CloseOrQuit,
        FindClips,
        ChatHistory,
        AddClip,
        Back,
        Forward,
        Refresh,
        Escape,
        Library,
        Today,
        Notebook,
        FeedInbox,
        BrowserClips,
        OpenActivity,
        OpenSettings,
        AddBatch,
        ToggleSidebar,
        NewChat
    ]
);

fn initialize(cx: &mut App) {
    gpui_component::init(cx);
    ui::prepare_cover(cx);
    cx.bind_keys([
        KeyBinding::new("cmd-q", Quit, None),
        KeyBinding::new("cmd-w", CloseOrQuit, None),
        KeyBinding::new("cmd-k", FindClips, None),
        KeyBinding::new("cmd-shift-k", ChatHistory, None),
        KeyBinding::new("escape", Escape, None),
        KeyBinding::new("cmd-f", FindClips, None),
        KeyBinding::new("cmd-n", AddClip, None),
        KeyBinding::new("cmd-[", Back, None),
        KeyBinding::new("cmd-]", Forward, None),
        KeyBinding::new("cmd-r", Refresh, None),
        KeyBinding::new("cmd-1", Today, None),
        KeyBinding::new("cmd-2", Library, None),
        KeyBinding::new("cmd-3", Notebook, None),
        KeyBinding::new("cmd-4", FeedInbox, None),
        KeyBinding::new("cmd-5", BrowserClips, None),
        KeyBinding::new("cmd-shift-a", OpenActivity, None),
        KeyBinding::new("cmd-,", OpenSettings, None),
        KeyBinding::new("cmd-shift-b", AddBatch, None),
        KeyBinding::new("cmd-b", ToggleSidebar, None),
        KeyBinding::new("cmd-shift-n", NewChat, None),
    ]);
}

#[cfg(feature = "ui-test")]
fn main() -> anyhow::Result<()> {
    ui_test::run()
}

#[cfg(not(feature = "ui-test"))]
fn main() {
    // A test pointing at the wrong artifact must never open a real window.
    if std::env::vars_os().any(|(k, _)| k.to_string_lossy().starts_with("CLIP_NATIVE_QA")) {
        eprintln!("UI tests require the headless ui-test build.");
        std::process::exit(2);
    }
    gpui_platform::application()
        .with_assets(assets::AppAssets)
        .run(|cx| {
            initialize(cx);
            cx.on_action(|_: &Quit, cx| cx.quit());
            cx.on_window_closed(|cx, _| {
                if cx.windows().is_empty() {
                    cx.quit()
                }
            })
            .detach();
            cx.set_menus([
                Menu {
                    disabled: false,
                    name: "纸燕".into(),
                    items: vec![
                        MenuItem::action("AI 与用量…", OpenSettings),
                        MenuItem::action("退出纸燕", Quit),
                    ],
                },
                Menu {
                    disabled: false,
                    name: "资料".into(),
                    items: vec![
                        MenuItem::action("新建收藏", AddClip),
                        MenuItem::action("批量收藏", AddBatch),
                        MenuItem::action("新对话", NewChat),
                        MenuItem::action("全部对话", ChatHistory),
                        MenuItem::action("搜索收藏", FindClips),
                        MenuItem::action("今日选读", Today),
                        MenuItem::action("全部收藏", Library),
                        MenuItem::action("摘录本", Notebook),
                        MenuItem::action("订阅收件", FeedInbox),
                        MenuItem::action("浏览器剪藏", BrowserClips),
                        MenuItem::action("整理进度", OpenActivity),
                    ],
                },
                Menu {
                    disabled: false,
                    name: "显示".into(),
                    items: vec![
                        MenuItem::action("后退", Back),
                        MenuItem::action("前进", Forward),
                        MenuItem::action("显示或隐藏侧栏", ToggleSidebar),
                        MenuItem::action("刷新", Refresh),
                    ],
                },
            ]);
            let dimensions = size(px(1190.), px(800.));
            let bounds = Bounds::centered(None, dimensions, cx);
            cx.open_window(
                WindowOptions {
                    window_bounds: Some(WindowBounds::Windowed(bounds)),
                    window_min_size: Some(size(px(810.), px(590.))),
                    titlebar: Some(TitlebarOptions {
                        title: Some("纸燕 · Siftark".into()),
                        appears_transparent: true,
                        traffic_light_position: Some(point(px(17.), px(19.))),
                    }),
                    ..Default::default()
                },
                |window, cx| {
                    let desk = cx.new(|cx| Desk::new(window, cx));
                    cx.new(|cx| gpui_component::Root::new(desk, window, cx))
                },
            )
            .detach_and_log_err(cx);
            cx.activate(true);
        });
}
