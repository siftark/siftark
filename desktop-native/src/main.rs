mod assets;
mod bridge;
mod desk;
mod i18n;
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
            let initial_locale = bridge::initial_locale();
            cx.set_menus(i18n::app_menus(initial_locale));
            let dimensions = size(px(1190.), px(800.));
            let bounds = Bounds::centered(None, dimensions, cx);
            cx.open_window(
                WindowOptions {
                    window_bounds: Some(WindowBounds::Windowed(bounds)),
                    window_min_size: Some(size(px(810.), px(590.))),
                    titlebar: Some(TitlebarOptions {
                        title: Some(i18n::window_title(initial_locale).into()),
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
