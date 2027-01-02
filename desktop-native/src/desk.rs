use crate::bridge::{Bridge, Reply};
use crate::i18n::{self, UiLocale};
use crate::protocol::*;
use gpui::*;
use gpui_component::{
    ActiveTheme, Theme, ThemeMode,
    input::{InputEvent, InputState, TextareaState},
};
use serde_json::{Value, json};
use std::{
    cell::RefCell,
    collections::{HashMap, HashSet, VecDeque},
    path::PathBuf,
    rc::Rc,
    time::{Duration, SystemTime, UNIX_EPOCH},
};

mod route;
pub use route::*;
mod collection;
use collection::Delivery;
pub use collection::{Collect, Collection, Job};
mod ai;
pub use ai::*;
mod commands;
pub(crate) use commands::is_allowed_external_url;
mod companion;
mod intake;
mod navigation;
mod reading;
mod replies;
mod updates;
pub use reading::{FirstPassage, ReadingSet};

const MAX_SWR_PAGE_CACHE: usize = 5;
const MAX_SPLIT_ARTICLE_CACHE: usize = 8;

#[derive(Clone, Debug, PartialEq, Eq)]
pub(super) struct SwrPageKey {
    route: Route,
    locale: UiLocale,
    shelf_unread: bool,
    shelf_pinned: bool,
    shelf_tag: Option<String>,
    shelf_sort: &'static str,
    shelf_order: &'static str,
    activity_filter: ActivityFilter,
}

struct SwrPageEntry {
    key: SwrPageKey,
    cursor: String,
    data: Value,
}

#[derive(Clone, Debug, PartialEq, Eq)]
struct SplitCacheKey {
    rid: String,
    capture: Option<String>,
    doc: Option<String>,
    cursor: Option<String>,
    locale: UiLocale,
}

struct SplitCacheEntry {
    key: SplitCacheKey,
    cursor: String,
    data: Value,
}

#[derive(Clone)]
pub(super) enum OptimisticRollback {
    None,
    Mark {
        rid: String,
        field: &'static str,
        prev_enabled: bool,
        prev_nav_unread: usize,
        prev_nav_pinned: usize,
    },
    Bookmark {
        capture: String,
        prev_bookmark: Option<String>,
    },
    RemoveTag {
        rid: String,
        tag: String,
        prev_index: Option<usize>,
    },
}

#[derive(Clone)]
enum Pending {
    Nav,
    CheckUpdates,
    Theme {
        prev: ColorScheme,
        target: ColorScheme,
    },
    SetLanguage {
        prev: UiLocale,
        target: UiLocale,
    },
    Load,
    SplitArticle {
        rid: String,
        capture: Option<String>,
        doc: Option<String>,
        cursor: Option<String>,
        req_id: u64,
    },
    SplitVault {
        rid: String,
        capture: Option<String>,
        kind: String,
        req_id: u64,
    },
    PollCompanion,
    ReadThrough(u64, Route),
    Change(&'static str, u64, OptimisticRollback),
    Ask(u64, String, String),
    Capture(u64),
    Deliver(Delivery),
    TxSettings,
    TxProbe,
    TxSave,
    TxEndpointSave,
    SearchSettings,
    SearchSettingsSave,
    OpenSampleVault,
    SetLibraryRoot(PathBuf),
    McpConfig,
    EmbeddingStatus,
    EmbeddingPoll,
    DownloadEmbeddings,
    CancelEmbeddings,
    ReindexEmbeddings,
    BackupCreate,
    BackupVerify,
    BackupRestore,
}

#[derive(Default)]
struct ReviewDraft {
    text: String,
    revealed: bool,
    hint: bool,
}

struct SplitReturn {
    route: Route,
    target: Target,
    cursor: Option<String>,
    pinned_version: bool,
    stream_offset: Point<Pixels>,
    detail_offset: Point<Pixels>,
}

pub struct Desk {
    bridge: Bridge,
    pending: HashMap<u64, Pending>,
    current: u64,
    detail_req: u64,
    vault_req: u64,
    lang_req: u64,
    epoch: u64,
    pub locale: UiLocale,
    pub nav: Nav,
    pub route: Route,
    pub page: Page,
    pub split_selected: Option<Target>,
    pub split_cursor: Option<String>,
    pub split_article: SplitDetail,
    pub split_tab: SplitTab,
    pub split_vault: SplitVault,
    pub split_viewport: bool,
    pub split_pinned_version: bool,
    pub detail_scroll: ScrollHandle,
    pub ask_list_scope: bool,
    pub export_target: Option<ExportTarget>,
    note_capture: Option<String>,
    details_for: Option<String>,
    split_return: Option<SplitReturn>,
    resume_detail_scroll: Option<Point<Pixels>>,
    pub past: Vec<(Route, Point<Pixels>)>,
    pub future: Vec<(Route, Point<Pixels>)>,
    pub sidebar: bool,
    pub panel: Option<Panel>,
    pub search: Entity<InputState>,
    pub address: Entity<InputState>,
    pub purpose: Entity<InputState>,
    pub collect: Collection,
    pub reading: Option<ReadingSet>,
    pub first_passage: Option<FirstPassage>,
    pub new_topic: Entity<InputState>,
    pub topic_rename_input: Entity<InputState>,
    pub renaming_topic_id: Option<String>,
    pub title_input: Entity<InputState>,
    pub tag_input: Entity<InputState>,
    pub exported: Option<PathBuf>,
    pub note: Entity<TextareaState>,
    pub note_edit: Entity<TextareaState>,
    pub editing_note_id: Option<String>,
    pub response: Entity<TextareaState>,
    pub revealed: bool,
    pub review_hint: bool,
    review_drafts: HashMap<String, ReviewDraft>,
    pub note_at: Option<String>,
    pub hit_note: Option<String>,
    pub composer: Entity<TextareaState>,
    pub file: Option<PathBuf>,
    pub drop_queue: Vec<PathBuf>,
    pub intent: &'static str,
    pub web: bool,
    pub ai: AiState,
    pub pending_ai_tab: Option<AiTab>,
    pub tx_settings: Option<TranscriptionSettings>,
    pub tx_probe: Option<LocalAsrProbe>,
    pub tx_dirty: bool,
    pub tx_endpoint_input: Entity<InputState>,
    pub tx_key_input: Entity<InputState>,
    pub search_settings: Option<SearchSettings>,
    pub search_provider: String,
    pub search_url_input: Entity<InputState>,
    pub search_key_input: Entity<InputState>,
    pub mcp_config: Option<McpConfig>,
    pub mcp_client: String,
    pub embedding_status: Option<EmbeddingStatus>,
    pub hf_endpoint_input: Entity<InputState>,
    pub downloading_embeddings: bool,
    pub sample_partial_error: bool,
    pub in_session_sample: bool,
    pub action_keep_audio: HashSet<String>,
    pub usage_currency: String,
    pub usage_timezone: String,
    pub editing_price: Option<(String, String, String)>,
    pub price_input: Entity<InputState>,
    pub price_output: Entity<InputState>,
    pub price_cache: Entity<InputState>,
    pub backup_status: Option<String>,
    pub last_backup_dir: Option<PathBuf>,
    pub upgrade_target: Option<UpgradeTarget>,
    pub upgrading_vault: bool,
    pub shelf_unread: bool,
    pub shelf_pinned: bool,
    pub shelf_tag: Option<String>,
    pub shelf_sort: &'static str,
    pub shelf_order: &'static str,
    pub search_platform: Option<String>,
    pub search_read_status: Option<&'static str>,
    pub search_tag: Option<String>,
    pub activity_filter: ActivityFilter,
    pub video_desc_expanded_for: Option<String>,
    update_cursor: String,
    pub removed_resources: Vec<(String, String)>,
    pub last_focus: Option<Value>,
    pub steps: bool,
    pub limit_edits: Option<Limits>,
    pub expanded: bool,
    pub original: bool,
    pub last_original_mode: bool,
    pub parallel: bool,
    pub chat_scroll: ScrollHandle,
    pub preview: Option<Figure>,
    pub unplaced: bool,
    pub player: Rc<RefCell<crate::player::PlayerController>>,
    pub notice: Option<String>,
    translation_notice_active: bool,
    pub connected: bool,
    pub show_connection: bool,
    pub scroll: ScrollHandle,
    pub focus: FocusHandle,
    pub sample: bool,
    pub image_cache: Entity<crate::image_cache::BoundedLruImageCache>,
    window_active: bool,
    page_cache: VecDeque<SwrPageEntry>,
    split_cache: VecDeque<SplitCacheEntry>,
    _subscriptions: Vec<Subscription>,
    bridge_task: Option<Task<()>>,
    poll: Option<Task<()>>,
    nav_poll: Option<Task<()>>,
    embedding_poll: Option<Task<()>>,
    debounce: Option<Task<()>>,
    card_step_debounce: Option<Task<()>>,
    drafts: HashMap<String, String>,
    draft_key: String,
    note_drafts: HashMap<(String, Option<String>), String>,
    resume_scroll: Option<Point<Pixels>>,
}

impl Desk {
    #[inline(always)]
    pub const fn t(&self, zh: &'static str, en: &'static str) -> &'static str {
        i18n::t(self.locale, zh, en)
    }

    pub fn new(window: &mut Window, cx: &mut Context<Self>) -> Self {
        let sample = crate::bridge::sample_mode();
        let locale = crate::bridge::initial_locale();
        let (bridge, replies) = Bridge::connect(locale);
        Self::build(bridge, replies, sample, locale, true, window, cx)
    }

    #[cfg(all(test, feature = "ui-test"))]
    pub(crate) fn new_detached(window: &mut Window, cx: &mut Context<Self>) -> Self {
        let (bridge, replies) = Bridge::disconnected();
        Self::build(bridge, replies, true, UiLocale::ZhCn, false, window, cx)
    }

    fn composer_placeholder(locale: UiLocale, sample: bool) -> &'static str {
        if sample {
            i18n::t(
                locale,
                "搜体验库原文和笔记，问答示例见左侧最近对话…",
                "Search sample texts & notes; see Recent Chats for Q&A examples…",
            )
        } else {
            i18n::t(locale, "向纸燕提问…", "Ask Siftark…")
        }
    }

    pub(super) fn search_placeholder(locale: UiLocale, route: &Route) -> &'static str {
        if matches!(route, Route::History(..)) {
            i18n::t(
                locale,
                "搜索问题、回答和资料范围",
                "Search questions, answers, and scopes",
            )
        } else if matches!(route, Route::Notebook(..)) {
            i18n::t(
                locale,
                "搜索摘录、笔记或文章标题",
                "Search clippings, notes, or titles",
            )
        } else {
            i18n::t(
                locale,
                "搜索标题、正文和笔记",
                "Search titles, content, and notes",
            )
        }
    }

    fn build(
        bridge: Bridge,
        replies: async_channel::Receiver<Reply>,
        sample: bool,
        locale: UiLocale,
        connect_on_start: bool,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) -> Self {
        let focus = cx.focus_handle();
        focus.focus(window, cx);
        let input = |hint: &'static str, window: &mut Window, cx: &mut Context<Self>| {
            cx.new(|cx| InputState::new(window, cx).placeholder(hint))
        };
        let search = input(
            i18n::t(
                locale,
                "搜索标题、正文和笔记",
                "Search titles, content, and notes",
            ),
            window,
            cx,
        );
        let address = input(
            i18n::t(locale, "粘贴链接或分享文字", "Paste a link or shared text"),
            window,
            cx,
        );
        let source = input(
            i18n::t(
                locale,
                "粘贴公开 RSS 或 Atom 地址",
                "Paste a public RSS or Atom feed URL",
            ),
            window,
            cx,
        );
        let lines = cx.new(|cx| {
            TextareaState::new(window, cx).placeholder(i18n::t(
                locale,
                "每行一条链接，最多 20 条…",
                "One URL per line, up to 20…",
            ))
        });
        let purpose = input(
            i18n::t(
                locale,
                "为什么收藏它？（选填）",
                "Why save this? (optional)",
            ),
            window,
            cx,
        );
        let new_topic = input(i18n::t(locale, "新专题名称", "New topic name"), window, cx);
        let topic_rename_input = input(i18n::t(locale, "输入新名称", "Enter new name"), window, cx);
        let title_input = input(i18n::t(locale, "自定义标题", "Custom title"), window, cx);
        let tag_input = input(i18n::t(locale, "新标签", "New tag"), window, cx);
        let note = cx.new(|cx| {
            TextareaState::new(window, cx).placeholder(i18n::t(
                locale,
                "记下你的想法…",
                "Write down your thoughts…",
            ))
        });
        let note_edit = cx.new(|cx| {
            TextareaState::new(window, cx).placeholder(i18n::t(
                locale,
                "编辑笔记内容…",
                "Edit note…",
            ))
        });
        let response = cx.new(|cx| {
            TextareaState::new(window, cx).placeholder(i18n::t(
                locale,
                "用自己的话写下你记得的意思…",
                "Write what you recall in your own words…",
            ))
        });
        let tx_endpoint_input = input("http://127.0.0.1:8000/v1", window, cx);
        let tx_key_input = cx.new(|cx| {
            InputState::new(window, cx)
                .placeholder(i18n::t(locale, "可选 API Key", "Optional API Key"))
                .masked(true)
        });
        let search_url_input = input("https://searx.example.com", window, cx);
        let search_key_input = cx.new(|cx| {
            InputState::new(window, cx)
                .placeholder(i18n::t(
                    locale,
                    "API Key（留空保留已有或用环境变量）",
                    "API Key (leave blank to keep existing or use env var)",
                ))
                .masked(true)
        });
        let hf_endpoint_input = input(
            i18n::t(
                locale,
                "可选镜像（例如 https://hf-mirror.com）",
                "Optional mirror (e.g. https://hf-mirror.com)",
            ),
            window,
            cx,
        );
        let price_input = input(i18n::t(locale, "输入/百万", "Input / 1M"), window, cx);
        let price_output = input(i18n::t(locale, "输出/百万", "Output / 1M"), window, cx);
        let price_cache = input(i18n::t(locale, "缓存/百万", "Cache / 1M"), window, cx);
        let composer = cx.new(|cx| {
            TextareaState::new(window, cx)
                .submit_on_enter(true)
                .placeholder(Self::composer_placeholder(locale, sample))
                .auto_grow(1, 5)
        });
        let subscriptions = vec![
            cx.observe_window_activation(window, |s, w, cx| {
                // Browser extensions and background jobs write while the window is behind another app.
                // Pause timers while occluded/inactive; refresh immediately upon activation.
                let active = w.is_window_active();
                s.window_active = active;
                if active {
                    if !s.sample && s.connected {
                        if !s.busy() {
                            s.silent_refresh_current();
                        }
                        s.schedule_nav_poll(cx);
                    }
                } else {
                    s.nav_poll = None;
                    s.poll = None;
                }
            }),
            cx.observe_window_appearance(window, |s, w, cx| {
                if s.nav.theme == ColorScheme::System {
                    Theme::sync_system_appearance(Some(w), cx);
                }
            }),
            cx.subscribe_in(
                &search,
                window,
                |this: &mut Self, field, event: &InputEvent, _, cx| {
                    if !matches!(
                        this.route,
                        Route::Search(..) | Route::History(..) | Route::Notebook(..)
                    ) {
                        return;
                    }
                    match event {
                        InputEvent::Change => {
                            let query = field.read(cx).value().trim().to_owned();
                            this.debounce = Some(cx.spawn(async move |this, cx| {
                                cx.background_executor()
                                    .timer(Duration::from_millis(200))
                                    .await;
                                let _ = this.update(cx, |s, cx| s.query(query, cx));
                            }));
                        }
                        InputEvent::PressEnter { .. } => {
                            this.debounce = None;
                            this.query(field.read(cx).value().trim().to_owned(), cx);
                        }
                        _ => {}
                    }
                },
            ),
            cx.subscribe_in(&composer, window, |s, _, event: &InputEvent, w, cx| {
                if let InputEvent::PressEnter { shift: false, .. } = event {
                    s.act(Act::Submit, w, cx)
                }
                if matches!(event, InputEvent::Change) {
                    cx.notify()
                }
            }),
            cx.subscribe_in(&new_topic, window, |s, _, event: &InputEvent, w, cx| {
                if matches!(event, InputEvent::PressEnter { .. }) {
                    s.act(Act::AddTopic(None), w, cx)
                }
            }),
            cx.subscribe_in(
                &topic_rename_input,
                window,
                |s, _, event: &InputEvent, w, cx| {
                    if matches!(event, InputEvent::PressEnter { .. }) {
                        s.act(Act::SaveRenameTopic, w, cx)
                    }
                },
            ),
            cx.subscribe_in(&title_input, window, |s, _, event: &InputEvent, w, cx| {
                if matches!(event, InputEvent::PressEnter { .. }) {
                    s.act(Act::Metadata("title"), w, cx)
                }
            }),
            cx.subscribe_in(&tag_input, window, |s, _, event: &InputEvent, w, cx| {
                if matches!(event, InputEvent::PressEnter { .. }) {
                    s.act(Act::Metadata("tag"), w, cx)
                }
            }),
            cx.subscribe_in(&source, window, |s, _, event: &InputEvent, w, cx| {
                if matches!(event, InputEvent::PressEnter { .. }) {
                    s.act(Act::Collect(Collect::Preview), w, cx)
                }
            }),
            cx.subscribe_in(&address, window, |s, _, event: &InputEvent, w, cx| {
                if matches!(event, InputEvent::PressEnter { .. }) {
                    s.act(Act::Capture, w, cx)
                }
            }),
        ];
        let bridge_task = if connect_on_start {
            Some(Self::spawn_bridge_reader(replies, window, cx))
        } else {
            drop(replies);
            None
        };
        let image_cache = crate::image_cache::BoundedLruImageCache::new(cx);
        let nav = Nav {
            ui_language: locale,
            ..Nav::default()
        };
        let mut s = Self {
            bridge,
            pending: HashMap::new(),
            current: 0,
            detail_req: 0,
            vault_req: 0,
            lang_req: 0,
            epoch: 0,
            locale,
            nav,
            route: Route::Today(0, 0),
            page: Page::Loading,
            split_selected: None,
            split_cursor: None,
            split_article: SplitDetail::Idle,
            split_tab: SplitTab::Reader,
            split_vault: SplitVault::Idle,
            split_viewport: false,
            split_pinned_version: false,
            detail_scroll: ScrollHandle::new(),
            ask_list_scope: false,
            export_target: None,
            note_capture: None,
            details_for: None,
            split_return: None,
            resume_detail_scroll: None,
            past: vec![],
            future: vec![],
            sidebar: true,
            panel: None,
            search,
            address,
            purpose,
            collect: Collection::new(lines, source),
            reading: None,
            first_passage: None,
            new_topic,
            topic_rename_input,
            renaming_topic_id: None,
            note,
            note_edit,
            editing_note_id: None,
            response,
            revealed: false,
            review_hint: false,
            review_drafts: HashMap::new(),
            title_input,
            tag_input,
            exported: None,
            note_drafts: HashMap::new(),
            resume_scroll: None,
            note_at: None,
            hit_note: None,
            composer,
            file: None,
            drop_queue: vec![],
            intent: if sample { "site_entry" } else { "page" },
            web: false,
            ai: AiState::default(),
            pending_ai_tab: None,
            tx_settings: None,
            tx_probe: None,
            tx_dirty: false,
            tx_endpoint_input,
            tx_key_input,
            search_settings: None,
            search_provider: String::new(),
            search_url_input,
            search_key_input,
            mcp_config: None,
            mcp_client: "claude_desktop".into(),
            embedding_status: None,
            hf_endpoint_input,
            downloading_embeddings: false,
            sample_partial_error: false,
            in_session_sample: false,
            action_keep_audio: HashSet::new(),
            usage_currency: "USD".into(),
            usage_timezone: String::new(),
            editing_price: None,
            price_input,
            price_output,
            price_cache,
            backup_status: None,
            last_backup_dir: None,
            upgrade_target: None,
            upgrading_vault: false,
            shelf_unread: false,
            shelf_pinned: false,
            shelf_tag: None,
            shelf_sort: "created",
            shelf_order: "desc",
            search_platform: None,
            search_read_status: None,
            search_tag: None,
            activity_filter: ActivityFilter::Active,
            video_desc_expanded_for: None,
            update_cursor: String::new(),
            removed_resources: vec![],
            last_focus: None,
            steps: false,
            limit_edits: None,
            expanded: false,
            original: false,
            last_original_mode: false,
            parallel: false,
            chat_scroll: ScrollHandle::new(),
            preview: None,
            unplaced: false,
            player: Rc::new(RefCell::new(crate::player::PlayerController::default())),
            notice: None,
            translation_notice_active: false,
            connected: true,
            show_connection: false,
            scroll: ScrollHandle::new(),
            focus,
            sample,
            image_cache,
            window_active: true,
            page_cache: VecDeque::new(),
            split_cache: VecDeque::new(),
            _subscriptions: subscriptions,
            bridge_task,
            poll: None,
            nav_poll: None,
            embedding_poll: None,
            debounce: None,
            card_step_debounce: None,
            drafts: HashMap::new(),
            draft_key: "topic/".into(),
        };
        if connect_on_start {
            s.refresh_nav();
            s.load();
            s.schedule_nav_poll(cx);
        }
        s
    }

    pub(super) fn sync_input_placeholders(&self, window: &mut Window, cx: &mut Context<Self>) {
        let locale = self.locale;
        let search_hint = Self::search_placeholder(locale, &self.route);
        self.search
            .update(cx, |i, cx| i.set_placeholder(search_hint, window, cx));
        self.address.update(cx, |i, cx| {
            i.set_placeholder(
                i18n::t(locale, "粘贴链接或分享文字", "Paste a link or shared text"),
                window,
                cx,
            )
        });
        self.collect.source.update(cx, |i, cx| {
            i.set_placeholder(
                i18n::t(
                    locale,
                    "粘贴公开 RSS 或 Atom 地址",
                    "Paste a public RSS or Atom feed URL",
                ),
                window,
                cx,
            )
        });
        self.collect.lines.update(cx, |i, cx| {
            i.set_placeholder(
                i18n::t(
                    locale,
                    "每行一条链接，最多 20 条…",
                    "One URL per line, up to 20…",
                ),
                window,
                cx,
            )
        });
        self.purpose.update(cx, |i, cx| {
            i.set_placeholder(
                i18n::t(
                    locale,
                    "为什么收藏它？（选填）",
                    "Why save this? (optional)",
                ),
                window,
                cx,
            )
        });
        self.new_topic.update(cx, |i, cx| {
            i.set_placeholder(i18n::t(locale, "新专题名称", "New topic name"), window, cx)
        });
        self.topic_rename_input.update(cx, |i, cx| {
            i.set_placeholder(i18n::t(locale, "输入新名称", "Enter new name"), window, cx)
        });
        self.title_input.update(cx, |i, cx| {
            i.set_placeholder(i18n::t(locale, "自定义标题", "Custom title"), window, cx)
        });
        self.tag_input.update(cx, |i, cx| {
            i.set_placeholder(i18n::t(locale, "新标签", "New tag"), window, cx)
        });
        self.note.update(cx, |i, cx| {
            i.set_placeholder(
                i18n::t(locale, "记下你的想法…", "Write down your thoughts…"),
                window,
                cx,
            )
        });
        self.note_edit.update(cx, |i, cx| {
            i.set_placeholder(i18n::t(locale, "编辑笔记内容…", "Edit note…"), window, cx)
        });
        self.response.update(cx, |i, cx| {
            i.set_placeholder(
                i18n::t(
                    locale,
                    "用自己的话写下你记得的意思…",
                    "Write what you recall in your own words…",
                ),
                window,
                cx,
            )
        });
        self.tx_key_input.update(cx, |i, cx| {
            i.set_placeholder(
                i18n::t(locale, "可选 API Key", "Optional API Key"),
                window,
                cx,
            )
        });
        self.search_key_input.update(cx, |i, cx| {
            i.set_placeholder(
                i18n::t(
                    locale,
                    "API Key（留空保留已有或用环境变量）",
                    "API Key (leave blank to keep existing or use env var)",
                ),
                window,
                cx,
            )
        });
        self.hf_endpoint_input.update(cx, |i, cx| {
            i.set_placeholder(
                i18n::t(
                    locale,
                    "可选镜像（例如 https://hf-mirror.com）",
                    "Optional mirror (e.g. https://hf-mirror.com)",
                ),
                window,
                cx,
            )
        });
        self.price_input.update(cx, |i, cx| {
            i.set_placeholder(i18n::t(locale, "输入/百万", "Input / 1M"), window, cx)
        });
        self.price_output.update(cx, |i, cx| {
            i.set_placeholder(i18n::t(locale, "输出/百万", "Output / 1M"), window, cx)
        });
        self.price_cache.update(cx, |i, cx| {
            i.set_placeholder(i18n::t(locale, "缓存/百万", "Cache / 1M"), window, cx)
        });
        self.composer.update(cx, |i, cx| {
            i.set_placeholder(Self::composer_placeholder(locale, self.sample), window, cx)
        });
        match &self.ai.editor {
            Some(Editor::Provider { name, key, .. }) => {
                name.update(cx, |i, cx| {
                    i.set_placeholder(
                        i18n::t(locale, "例如  我的模型服务", "e.g. My Model Provider"),
                        window,
                        cx,
                    )
                });
                key.update(cx, |i, cx| {
                    i.set_placeholder(
                        i18n::t(
                            locale,
                            "只保存在这台电脑（本地回环服务可留空）",
                            "Stored locally only (leave blank for loopback)",
                        ),
                        window,
                        cx,
                    )
                });
            }
            Some(Editor::Model {
                name,
                model,
                context,
                output,
                ..
            }) => {
                name.update(cx, |i, cx| {
                    i.set_placeholder(
                        i18n::t(
                            locale,
                            "显示名称（留空使用 ID）",
                            "Display name (defaults to ID)",
                        ),
                        window,
                        cx,
                    )
                });
                model.update(cx, |i, cx| {
                    i.set_placeholder(
                        i18n::t(locale, "供应商提供的完整模型 ID", "Full provider model ID"),
                        window,
                        cx,
                    )
                });
                context.update(cx, |i, cx| {
                    i.set_placeholder(i18n::t(locale, "上下文", "Context"), window, cx)
                });
                output.update(cx, |i, cx| {
                    i.set_placeholder(i18n::t(locale, "最大输出", "Max output"), window, cx)
                });
            }
            _ => {}
        }
    }

    pub fn apply_locale(&mut self, locale: UiLocale, window: &mut Window, cx: &mut Context<Self>) {
        self.locale = locale;
        self.nav.ui_language = locale;
        self.bridge.set_locale(locale);
        cx.set_menus(i18n::app_menus(locale));
        window.set_window_title(i18n::window_title(locale));
        self.sync_input_placeholders(window, cx);
        self.invalidate_caches();
    }

    pub(super) fn invalidate_caches(&mut self) {
        self.page_cache.clear();
        self.split_cache.clear();
    }

    pub(super) fn evict_split_article(&mut self, rid: &str) {
        self.split_cache.retain(|entry| entry.key.rid != rid);
    }

    pub(super) fn swr_key_for(&self, route: &Route) -> Option<SwrPageKey> {
        if !route.is_swr_cacheable() {
            return None;
        }
        Some(SwrPageKey {
            route: route.clone(),
            locale: self.locale,
            shelf_unread: if matches!(route, Route::Shelf(..)) {
                self.shelf_unread
            } else {
                false
            },
            shelf_pinned: if matches!(route, Route::Shelf(..)) {
                self.shelf_pinned
            } else {
                false
            },
            shelf_tag: if matches!(route, Route::Shelf(..)) {
                self.shelf_tag.clone()
            } else {
                None
            },
            shelf_sort: if matches!(route, Route::Shelf(..)) {
                self.shelf_sort
            } else {
                "created"
            },
            shelf_order: if matches!(route, Route::Shelf(..)) {
                self.shelf_order
            } else {
                "desc"
            },
            activity_filter: if matches!(route, Route::Activity(_)) {
                self.activity_filter
            } else {
                ActivityFilter::Active
            },
        })
    }

    pub(super) fn lookup_swr_page(&mut self, route: &Route) -> Option<Page> {
        let key = self.swr_key_for(route)?;
        let pos = self
            .page_cache
            .iter()
            .position(|entry| entry.key == key && entry.cursor == self.update_cursor)?;
        let entry = self.page_cache.remove(pos)?;
        let parsed = Page::parse(route, entry.data.clone()).ok();
        self.page_cache.push_back(entry);
        parsed
    }

    pub(super) fn remember_swr_page(&mut self, route: &Route, data: Value) {
        let Some(key) = self.swr_key_for(route) else {
            return;
        };
        self.page_cache.retain(|entry| entry.key != key);
        self.page_cache.push_back(SwrPageEntry {
            key,
            cursor: self.update_cursor.clone(),
            data,
        });
        while self.page_cache.len() > MAX_SWR_PAGE_CACHE {
            self.page_cache.pop_front();
        }
    }

    fn split_cache_key(&self, target: &Target, cursor: &Option<String>) -> SplitCacheKey {
        SplitCacheKey {
            rid: target.id.clone(),
            capture: target.capture.clone(),
            doc: target.doc.clone(),
            cursor: cursor.clone(),
            locale: self.locale,
        }
    }

    pub(super) fn has_cached_split_article(
        &self,
        target: &Target,
        cursor: &Option<String>,
    ) -> bool {
        let key = self.split_cache_key(target, cursor);
        self.split_cache
            .iter()
            .any(|entry| entry.key == key && entry.cursor == self.update_cursor)
    }

    pub(super) fn lookup_split_article(
        &mut self,
        target: &Target,
        cursor: &Option<String>,
    ) -> Option<Article> {
        let key = self.split_cache_key(target, cursor);
        let pos = self
            .split_cache
            .iter()
            .position(|entry| entry.key == key && entry.cursor == self.update_cursor)?;
        let entry = self.split_cache.remove(pos)?;
        let parsed = serde_json::from_value::<Article>(entry.data.clone()).ok();
        self.split_cache.push_back(entry);
        parsed
    }

    pub(super) fn remember_split_article(
        &mut self,
        target: &Target,
        cursor: &Option<String>,
        data: Value,
    ) {
        let key = self.split_cache_key(target, cursor);
        self.split_cache.retain(|entry| entry.key != key);
        self.split_cache.push_back(SplitCacheEntry {
            key,
            cursor: self.update_cursor.clone(),
            data,
        });
        while self.split_cache.len() > MAX_SPLIT_ARTICLE_CACHE {
            self.split_cache.pop_front();
        }
    }

    fn spawn_bridge_reader(
        replies: async_channel::Receiver<Reply>,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) -> Task<()> {
        cx.spawn_in(window, async move |this, cx| {
            while let Ok(reply) = replies.recv().await {
                if this
                    .update_in(cx, |s, window, cx| s.receive(reply, window, cx))
                    .is_err()
                {
                    return;
                }
            }
            let _ = this.update_in(cx, |s, _, cx| {
                s.connected = false;
                s.pending.clear();
                if !matches!(s.page, Page::Error(_)) {
                    let base = s.t(
                        "本机服务已退出，请重新打开纸燕。未完成的操作不会自动重发。",
                        "Local service exited unexpectedly. Please reopen Siftark. Unfinished actions will not be retried automatically.",
                    );
                    let msg = match s.bridge.stderr_summary() {
                        Some(tail) => format!("{base}\n\n{tail}"),
                        None => base.to_owned(),
                    };
                    s.page = Page::Error(msg);
                }
                cx.notify();
            });
        })
    }

    pub(super) fn reconnect_bridge(
        &mut self,
        sample: bool,
        root_override: Option<PathBuf>,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        self.poll = None;
        self.nav_poll = None;
        self.embedding_poll = None;
        self.debounce = None;
        self.card_step_debounce = None;
        self.bridge_task = None;
        self.pending.clear();
        self.invalidate_caches();
        self.player.borrow_mut().stop();
        let (bridge, replies) = Bridge::connect_with(sample, root_override, self.locale);
        self.bridge = bridge;
        self.bridge_task = Some(Self::spawn_bridge_reader(replies, window, cx));
        self.sample = sample;
        self.connected = true;
        self.nav = Nav {
            ui_language: self.locale,
            ..Nav::default()
        };
        self.panel = None;
        self.preview = None;
        self.exported = None;
        self.export_target = None;
        self.file = None;
        self.drop_queue.clear();
        self.details_for = None;
        self.note_at = None;
        self.note_capture = None;
        self.hit_note = None;
        self.editing_note_id = None;
        self.renaming_topic_id = None;
        self.editing_price = None;
        self.drafts.clear();
        self.note_drafts.clear();
        self.review_drafts.clear();
        self.action_keep_audio.clear();
        self.removed_resources.clear();
        self.backup_status = None;
        self.last_backup_dir = None;
        self.upgrade_target = None;
        self.upgrading_vault = false;
        self.last_focus = None;
        self.sample_partial_error = false;
        self.translation_notice_active = false;
        self.ai.editor = None;
        self.ai.reset_turn();
        self.ai.clear_choices();
        self.ai.tab = AiTab::Models;
        self.mcp_config = None;
        self.embedding_status = None;
        self.downloading_embeddings = false;
        self.tx_settings = None;
        self.tx_probe = None;
        self.tx_dirty = false;
        self.search_settings = None;
        self.shelf_unread = false;
        self.shelf_pinned = false;
        self.shelf_tag = None;
        self.search_platform = None;
        self.search_read_status = None;
        self.search_tag = None;
        self.activity_filter = ActivityFilter::Active;
        self.video_desc_expanded_for = None;
        self.update_cursor.clear();
        self.past.clear();
        self.future.clear();
        self.clear_split();
        for field in [
            &self.address,
            &self.purpose,
            &self.new_topic,
            &self.topic_rename_input,
            &self.title_input,
            &self.tag_input,
        ] {
            field.update(cx, |input, cx| input.set_value("", window, cx));
        }
        self.note
            .update(cx, |input, cx| input.set_value("", window, cx));
        self.note_edit
            .update(cx, |input, cx| input.set_value("", window, cx));
        self.response
            .update(cx, |input, cx| input.set_value("", window, cx));
        self.composer.update(cx, |input, cx| {
            input.set_placeholder(Self::composer_placeholder(self.locale, sample), window, cx);
            input.set_value("", window, cx);
        });
        self.intent = if sample { "site_entry" } else { "page" };
        self.refresh_nav();
        self.show(Route::Today(0, 0), window, cx);
        self.schedule_nav_poll(cx);
    }

    pub(super) fn has_active_work(&self) -> bool {
        if self.nav.active_tasks_count > 0 {
            return true;
        }
        let article_active = |a: &Article| {
            matches!(a.status.as_str(), "working" | "waiting")
                || (self.nav.ai_ready && matches!(a.translation, Some(Translation::Queued)))
                || a.stage_progress.as_ref().is_some_and(|sp| {
                    matches!(
                        sp.status.as_str(),
                        "working" | "waiting" | "running" | "queued"
                    )
                })
                || a.transcription
                    .as_ref()
                    .and_then(|t| t.action.as_ref())
                    .is_some_and(|act| {
                        matches!(act.state.as_str(), "confirmed" | "queued" | "running")
                    })
                || a.chat.as_ref().is_some_and(Self::chat_needs_poll)
        };
        match &self.page {
            Page::Activity(l) => {
                l.items.iter().any(|item| {
                    matches!(
                        item.status.as_str(),
                        "working" | "waiting" | "running" | "queued"
                    )
                }) || l
                    .actions
                    .iter()
                    .any(|act| matches!(act.state.as_str(), "confirmed" | "queued" | "running"))
            }
            Page::Article(a) => article_active(a),
            Page::Shelf(l) => {
                l.items.iter().any(|e| {
                    matches!(
                        e.status.as_str(),
                        "working" | "waiting" | "running" | "queued"
                    )
                }) || matches!(&self.split_article, SplitDetail::Ready(a) if article_active(a))
            }
            Page::Chat(c) => Self::chat_needs_poll(c),
            _ => false,
        }
    }

    pub(super) fn silent_refresh_current(&mut self) {
        if self.sample || !self.connected || self.busy() {
            return;
        }
        self.refresh_nav();
        let load_in_flight = self
            .pending
            .values()
            .any(|p| matches!(p, Pending::Load | Pending::PollCompanion));
        if !load_in_flight
            && matches!(
                self.page,
                Page::Browser(_)
                    | Page::Shelf(_)
                    | Page::Notebook(_)
                    | Page::Activity(_)
                    | Page::Article(_)
                    | Page::Chat(_)
            )
        {
            self.load();
        }
        let split_in_flight = self
            .pending
            .values()
            .any(|p| matches!(p, Pending::SplitArticle { .. }));
        if !split_in_flight && matches!(self.page, Page::Shelf(_)) && self.split_selected.is_some()
        {
            self.reload_split_article();
        }
    }

    pub(super) fn article_focus_payload(article: &Article) -> Option<Value> {
        article.capture.as_ref().map(|cid| {
            json!({
                "resource_id": article.id,
                "capture_id": cid,
                "source": "reader",
            })
        })
    }

    pub(super) fn record_article_focus(&mut self, article: &Article) {
        if let Some(payload) = Self::article_focus_payload(article) {
            self.last_focus = Some(payload);
        }
    }

    pub fn is_video_desc_expanded(&self, id: &str, capture: Option<&str>) -> bool {
        let key = format!("{id}/{}", capture.unwrap_or(""));
        self.video_desc_expanded_for.as_deref() == Some(key.as_str())
    }

    pub(super) fn schedule_nav_poll(&mut self, cx: &mut Context<Self>) {
        if self.sample || !self.window_active {
            self.nav_poll = None;
            return;
        }
        // Consolidate timers: when an active per-view poll is already running at 900ms,
        // keep update probing gentler so two timers never stack back-to-back.
        let wait = if self.poll.is_some() {
            Duration::from_millis(2500)
        } else if self.has_active_work() {
            Duration::from_millis(900)
        } else {
            Duration::from_millis(2000)
        };
        self.nav_poll = Some(cx.spawn(async move |this, cx| {
            cx.background_executor().timer(wait).await;
            let _ = this.update(cx, |s, cx| {
                if !s.window_active || s.sample {
                    s.nav_poll = None;
                    return;
                }
                if s.connected && !s.busy() {
                    let already_checking = s
                        .pending
                        .values()
                        .any(|p| matches!(p, Pending::CheckUpdates));
                    if !already_checking {
                        s.request(
                            "check_updates",
                            json!({"cursor": s.update_cursor}),
                            Pending::CheckUpdates,
                        );
                    }
                }
                s.schedule_nav_poll(cx);
            });
        }));
    }

    pub(super) fn schedule_embedding_poll(&mut self, cx: &mut Context<Self>) {
        self.embedding_poll = Some(cx.spawn(async move |this, cx| {
            cx.background_executor()
                .timer(Duration::from_millis(900))
                .await;
            let _ = this.update(cx, |s, _| {
                if s.connected && !s.sample {
                    s.request("embedding_status", json!({}), Pending::EmbeddingPoll);
                }
            });
        }));
    }

    fn request(&mut self, op: &str, args: Value, kind: Pending) -> u64 {
        match self.bridge.send(op, args) {
            Ok(id) => {
                self.pending.insert(id, kind);
                id
            }
            Err(e) => {
                self.notice = Some(e.to_string());
                0
            }
        }
    }
    pub fn draft_scope_matches(&self, key: &str) -> bool {
        self.draft_key == key
    }
    pub fn player_overlay_blocked(&self) -> bool {
        self.sample
            || self.panel.is_some()
            || self.preview.is_some()
            || self.ai.menu.is_some()
            || self.ai.editor.is_some()
            || (self.show_connection && matches!(self.route, Route::Browser(..)))
    }
    pub fn article_draft_locked(&self) -> bool {
        !self.ask_list_scope && self.draft_key.starts_with("article/")
    }
    pub fn active_article(&self) -> Option<&Article> {
        match &self.page {
            Page::Article(a) => Some(a.as_ref()),
            Page::Shelf(_) if self.split_viewport => match &self.split_article {
                SplitDetail::Ready(a) => Some(a.as_ref()),
                _ => None,
            },
            _ => None,
        }
    }
    pub fn active_vault(&self) -> Option<&VaultPage> {
        match &self.page {
            Page::Vault(v) => Some(v),
            Page::Shelf(_) => match &self.split_vault {
                SplitVault::Ready(v) => Some(v),
                _ => None,
            },
            _ => None,
        }
    }
    pub fn ask_scope(&self) -> Option<AskScope> {
        match &self.page {
            Page::Article(a) => {
                if let Some(chat) = &a.chat {
                    Some(AskScope::Session(chat.id.clone()))
                } else {
                    a.capture.as_ref().map(|cid| AskScope::Capture {
                        rid: a.id.clone(),
                        capture: cid.clone(),
                    })
                }
            }
            Page::Chat(chat) => Some(AskScope::Session(chat.id.clone())),
            Page::Shelf(_) => {
                if self.ask_list_scope {
                    return if let Some(topic) = self.route.topic() {
                        Some(AskScope::Topic(topic.to_owned()))
                    } else {
                        Some(AskScope::Library)
                    };
                }
                if self.split_viewport {
                    return match &self.split_article {
                        SplitDetail::Ready(a) => {
                            let cid = a.capture.as_ref()?;
                            if self.draft_key == Self::article_scope(&a.id, cid) {
                                Some(AskScope::Capture {
                                    rid: a.id.clone(),
                                    capture: cid.clone(),
                                })
                            } else {
                                None
                            }
                        }
                        _ => None,
                    };
                }
                if self.draft_key.starts_with("article/") {
                    // Never silently widen an in-progress article draft to topic/library scope.
                    return None;
                }
                if let Some(topic) = self.route.topic() {
                    Some(AskScope::Topic(topic.to_owned()))
                } else {
                    Some(AskScope::Library)
                }
            }
            Page::Today(_) | Page::Hits(_) => {
                if let Some(topic) = self.route.topic() {
                    Some(AskScope::Topic(topic.to_owned()))
                } else {
                    Some(AskScope::Library)
                }
            }
            Page::Static => match &self.route {
                Route::NewChat => Some(AskScope::Library),
                Route::Restart { session, .. } => Some(AskScope::Session(session.clone())),
                _ => None,
            },
            _ => None,
        }
    }
    pub(super) fn clear_split(&mut self) {
        self.card_step_debounce = None;
        self.split_selected = None;
        self.split_cursor = None;
        self.split_article = SplitDetail::Idle;
        self.split_tab = SplitTab::Reader;
        self.split_vault = SplitVault::Idle;
        self.split_pinned_version = false;
        self.detail_req = 0;
        self.vault_req = 0;
        self.resume_detail_scroll = None;
        self.detail_scroll = ScrollHandle::new();
    }
    pub(super) fn open_split_article(
        &mut self,
        target: Target,
        cursor: Option<String>,
        keep_scroll: bool,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        if let Some(cached) = self.lookup_split_article(&target, &cursor) {
            self.detail_req = 0;
            self.split_selected = Some(target);
            self.split_cursor = cursor;
            if !keep_scroll {
                self.detail_scroll = ScrollHandle::new();
            }
            let again = self.apply_split_article_ready(cached, window, cx);
            if again && self.window_active {
                self.poll = Some(cx.spawn(async move |this, cx| {
                    cx.background_executor()
                        .timer(Duration::from_millis(900))
                        .await;
                    let _ = this.update(cx, |s, _| {
                        if s.window_active && matches!(s.page, Page::Shelf(_)) {
                            s.reload_split_article();
                        }
                    });
                }));
            }
            return;
        }
        self.load_split_article(target, cursor, keep_scroll, false);
    }
    pub(super) fn load_split_article(
        &mut self,
        target: Target,
        cursor: Option<String>,
        keep_scroll: bool,
        silent_refresh: bool,
    ) {
        let req_id = self.request(
            "article",
            json!({
                "rid": target.id,
                "capture": target.capture,
                "doc": target.doc,
                "cursor": cursor,
            }),
            Pending::SplitArticle {
                rid: target.id.clone(),
                capture: target.capture.clone(),
                doc: target.doc.clone(),
                cursor: cursor.clone(),
                req_id: 0,
            },
        );
        if req_id != 0 {
            if let Some(Pending::SplitArticle { req_id: slot, .. }) = self.pending.get_mut(&req_id)
            {
                *slot = req_id;
            }
            self.detail_req = req_id;
        }
        self.split_selected = Some(target.clone());
        self.split_cursor = cursor;
        if !keep_scroll {
            self.detail_scroll = ScrollHandle::new();
        }
        // Keep the currently rendered article and inline WKWebView alive during 900ms polls.
        if !silent_refresh || !matches!(self.split_article, SplitDetail::Ready(_)) {
            self.split_article = SplitDetail::Loading;
        }
    }
    pub(super) fn reload_split_article(&mut self) {
        if let Some(target) = self.split_selected.clone() {
            let cursor = self.split_cursor.clone();
            self.load_split_article(target, cursor, true, true);
        }
    }
    pub(super) fn load_split_vault(&mut self, kind: String, cursor: Option<String>) {
        let Some((rid, capture)) = self
            .active_article()
            .map(|a| (a.id.clone(), a.capture.clone()))
        else {
            return;
        };
        let req_id = self.request(
            "vault_page",
            json!({
                "rid": rid,
                "capture": capture,
                "kind": kind,
                "cursor": cursor,
                "focus": Option::<String>::None,
            }),
            Pending::SplitVault {
                rid,
                capture,
                kind: kind.clone(),
                req_id: 0,
            },
        );
        if req_id != 0 {
            if let Some(Pending::SplitVault { req_id: slot, .. }) = self.pending.get_mut(&req_id) {
                *slot = req_id;
            }
            self.vault_req = req_id;
        }
        self.split_tab = SplitTab::Vault(kind);
        self.split_vault = SplitVault::Loading;
    }
    pub fn busy(&self) -> bool {
        self.pending.values().any(|p| {
            matches!(
                p,
                Pending::Ask(..)
                    | Pending::Capture(_)
                    | Pending::Change(..)
                    | Pending::Theme { .. }
                    | Pending::ReadThrough(..)
            )
        })
    }
    fn refresh_nav(&mut self) {
        self.request("navigation", json!({}), Pending::Nav);
    }
    fn load(&mut self) {
        self.poll = None;
        self.current = 0;
        if let Some((op, mut args)) = self.route.request() {
            match &self.route {
                Route::Shelf(..) => {
                    if let Some(obj) = args.as_object_mut() {
                        if self.shelf_unread {
                            obj.insert("unread_only".into(), json!(true));
                        }
                        if self.shelf_pinned {
                            obj.insert("pinned_only".into(), json!(true));
                        }
                        if let Some(tag) = &self.shelf_tag {
                            obj.insert("tag".into(), json!(tag));
                        }
                        obj.insert("sort".into(), json!(self.shelf_sort));
                        obj.insert("order".into(), json!(self.shelf_order));
                    }
                }
                Route::Search(q, ..) if !q.is_empty() => {
                    if let Some(obj) = args.as_object_mut() {
                        if let Some(plat) = &self.search_platform {
                            obj.insert("platform".into(), json!(plat));
                        }
                        if let Some(rs) = self.search_read_status {
                            obj.insert("read_status".into(), json!(rs));
                        }
                        if let Some(tag) = &self.search_tag {
                            obj.insert("tag".into(), json!(tag));
                        }
                    }
                }
                Route::Activity(_) => {
                    if let Some(obj) = args.as_object_mut() {
                        obj.insert("filter".into(), json!(self.activity_filter.as_str()));
                    }
                }
                Route::Settings(_) => {
                    if let Some(obj) = args.as_object_mut() {
                        obj.insert("currency".into(), json!(self.usage_currency));
                        if !self.usage_timezone.is_empty() {
                            obj.insert("timezone".into(), json!(self.usage_timezone));
                        }
                    }
                }
                _ => {}
            }
            self.current = self.request(op, args, Pending::Load);
        } else {
            self.page = Page::Static
        }
    }
    #[cfg(feature = "ui-test")]
    pub(crate) fn verify_r6_b04_draft_scope(
        &mut self,
        card_a: &str,
        w: &mut Window,
        cx: &mut Context<Self>,
    ) {
        let orig_cid = self
            .active_article()
            .and_then(|a| a.capture.clone())
            .unwrap();
        let orig_scope = Self::article_scope(card_a, &orig_cid);
        assert!(matches!(&self.page, Page::Shelf(list) if !list.items.is_empty()));
        let orig_page = std::mem::replace(&mut self.page, Page::Loading);
        let orig_split_article = std::mem::replace(&mut self.split_article, SplitDetail::Idle);
        let orig_split_selected = self.split_selected.take();
        let orig_draft_key = std::mem::replace(&mut self.draft_key, orig_scope.clone());
        let orig_drafts = std::mem::take(&mut self.drafts);
        let orig_ask_list_scope = self.ask_list_scope;
        let orig_composer = self.composer.read(cx).value().to_string();
        let orig_detail_req = self.detail_req;
        let orig_current = self.current;
        let orig_note_capture = self.note_capture.clone();
        let orig_note_at = self.note_at.clone();
        let orig_note_drafts = std::mem::take(&mut self.note_drafts);
        let orig_last_focus = self.last_focus.take();
        let orig_poll = self.poll.take();
        let orig_pending = std::mem::take(&mut self.pending);
        self.ask_list_scope = false;
        self.split_viewport = true;
        self.composer
            .update(cx, |i, cx| i.set_value("draft-for-A", w, cx));

        let video_json = json!({
            "id": "r6-b04-video-b",
            "translation": null,
            "title": "无正文视频 B",
            "post_author": null,
            "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "platform": "youtube",
            "capture": "r6-b04-cap-b-v1",
            "read": false,
            "pinned": false,
            "status": "awaiting_deep_read",
            "action": "",
            "message": "",
            "label": "",
            "readable": false,
            "overview": "",
            "points": [],
            "summary": [],
            "summary_clipped": false,
            "docs": [],
            "next": null,
            "total": 0,
            "focus": null,
            "version_note": null,
            "bookmark": null,
            "versions": [],
            "images": [],
            "unplaced": [],
            "topics": [],
            "tags": [],
            "notes": [],
            "threads": [],
            "chat": null
        });
        let video_b: Article = serde_json::from_value(video_json.clone()).unwrap();
        // Case 1: mismatched draft_key must yield None ask_scope even when !readable.
        self.split_article = SplitDetail::Ready(Box::new(video_b));
        assert!(self.ask_scope().is_none());

        // Case 2: SplitArticle reply for unreadable video B switches draft scope and saves A's draft.
        self.page = Page::Shelf(
            serde_json::from_value(json!({
                "items": [],
                "total": 0,
                "page": 1,
                "pages": 1
            }))
            .unwrap(),
        );
        let req_id = 900_001u64;
        self.detail_req = req_id;
        self.split_selected = Some(Target {
            id: "r6-b04-video-b".into(),
            capture: Some("r6-b04-cap-b-v1".into()),
            doc: None,
        });
        self.pending.insert(
            req_id,
            Pending::SplitArticle {
                rid: "r6-b04-video-b".into(),
                capture: Some("r6-b04-cap-b-v1".into()),
                doc: None,
                cursor: None,
                req_id,
            },
        );
        self.receive(
            crate::bridge::Reply {
                id: req_id,
                error: None,
                data: Some(video_json),
                code: None,
                fatal: false,
                sample_partial: false,
            },
            w,
            cx,
        );
        assert_eq!(self.draft_key, "article/r6-b04-video-b/r6-b04-cap-b-v1");
        assert_eq!(
            self.last_focus,
            Some(json!({
                "resource_id": "r6-b04-video-b",
                "capture_id": "r6-b04-cap-b-v1",
                "source": "reader",
            }))
        );
        assert_eq!(self.composer.read(cx).value().as_ref(), "");
        assert_eq!(
            self.drafts.get(&orig_scope).map(String::as_str),
            Some("draft-for-A")
        );
        assert!(matches!(
            self.ask_scope(),
            Some(AskScope::Capture { ref rid, ref capture })
                if rid == "r6-b04-video-b" && capture == "r6-b04-cap-b-v1"
        ));

        // Case 3: Page::Shelf version advance switches draft_key immediately before detail reply.
        self.composer
            .update(cx, |i, cx| i.set_value("draft-for-B-v1", w, cx));
        let load_id = 900_002u64;
        self.current = load_id;
        self.pending.insert(load_id, Pending::Load);
        self.receive(
            crate::bridge::Reply {
                id: load_id,
                error: None,
                data: Some(json!({
                    "items": [{
                        "id": "r6-b04-video-b",
                        "capture": "r6-b04-cap-b-v2",
                        "title": "无正文视频 B",
                        "host": "youtube.com",
                        "date": "2026-12-29",
                        "kind": "video",
                        "excerpt": "",
                        "read": false,
                        "pinned": false,
                        "summary": false
                    }],
                    "total": 1,
                    "page": 1,
                    "pages": 1
                })),
                code: None,
                fatal: false,
                sample_partial: false,
            },
            w,
            cx,
        );
        assert_eq!(self.draft_key, "article/r6-b04-video-b/r6-b04-cap-b-v2");
        assert_eq!(self.composer.read(cx).value().as_ref(), "");
        assert_eq!(
            self.drafts
                .get("article/r6-b04-video-b/r6-b04-cap-b-v1")
                .map(String::as_str),
            Some("draft-for-B-v1")
        );

        // Case 4: ToggleAskScope on unreadable video B returns to video B's exact scope.
        let v2_article: Article = serde_json::from_value(json!({
            "id": "r6-b04-video-b",
            "translation": null,
            "title": "无正文视频 B",
            "post_author": null,
            "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "platform": "youtube",
            "capture": "r6-b04-cap-b-v2",
            "read": false,
            "pinned": false,
            "status": "awaiting_deep_read",
            "action": "",
            "message": "",
            "label": "",
            "readable": false,
            "overview": "",
            "points": [],
            "summary": [],
            "summary_clipped": false,
            "docs": [],
            "next": null,
            "total": 0,
            "focus": null,
            "version_note": null,
            "bookmark": null,
            "versions": [],
            "images": [],
            "unplaced": [],
            "topics": [],
            "tags": [],
            "notes": [],
            "threads": [],
            "chat": null
        }))
        .unwrap();
        self.split_article = SplitDetail::Ready(Box::new(v2_article));
        self.act(Act::ToggleAskScope, w, cx);
        assert!(self.ask_list_scope);
        self.act(Act::ToggleAskScope, w, cx);
        assert!(!self.ask_list_scope);
        assert_eq!(self.draft_key, "article/r6-b04-video-b/r6-b04-cap-b-v2");

        // Case 5: Page::Shelf replacing list with new first item immediately switches draft_key.
        let load_id2 = 900_003u64;
        self.current = load_id2;
        self.pending.insert(load_id2, Pending::Load);
        self.receive(
            crate::bridge::Reply {
                id: load_id2,
                error: None,
                data: Some(json!({
                    "items": [{
                        "id": "r6-b04-video-c",
                        "capture": "r6-b04-cap-c-v1",
                        "title": "无正文视频 C",
                        "host": "youtube.com",
                        "date": "2026-12-29",
                        "kind": "video",
                        "excerpt": "",
                        "read": false,
                        "pinned": false,
                        "summary": false
                    }],
                    "total": 1,
                    "page": 1,
                    "pages": 1
                })),
                code: None,
                fatal: false,
                sample_partial: false,
            },
            w,
            cx,
        );
        assert_eq!(self.draft_key, "article/r6-b04-video-c/r6-b04-cap-c-v1");

        // Case 6 (R7-B03): delayed Pending::Ask reply for video A with identical text
        // arriving after switching back to video B preserves B's restored unsent draft.
        let b_key = "article/r6-b04-video-b/r6-b04-cap-b-v2".to_string();
        let a_key = "article/r6-b04-video-a/r6-b04-cap-a-v1".to_string();
        let same_q = "这个视频转写了吗？";
        self.draft_key = b_key.clone();
        self.drafts.insert(a_key.clone(), same_q.into());
        self.composer.update(cx, |i, cx| i.set_value(same_q, w, cx));
        self.route = Route::home();
        let ask_id = 900_004u64;
        self.pending.insert(
            ask_id,
            Pending::Ask(self.epoch, a_key.clone(), same_q.into()),
        );
        self.receive(
            crate::bridge::Reply {
                id: ask_id,
                error: None,
                data: Some(json!({"session_id": "sess-from-a"})),
                code: None,
                fatal: false,
                sample_partial: false,
            },
            w,
            cx,
        );
        assert_eq!(self.draft_key, b_key);
        assert_eq!(self.composer.read(cx).value().as_ref(), same_q);
        assert!(!self.drafts.contains_key(&a_key));
        assert!(matches!(self.route, Route::Shelf(..)));
        assert!(
            self.notice
                .as_deref()
                .is_some_and(|m| m.contains("问题已提交"))
        );

        // Restore workbench state for remaining ui_test checks.
        self.pending = orig_pending;
        self.page = orig_page;
        self.detail_req = orig_detail_req;
        self.current = orig_current;
        self.split_article = orig_split_article;
        self.split_selected = orig_split_selected;
        self.draft_key = orig_draft_key;
        self.drafts = orig_drafts;
        self.ask_list_scope = orig_ask_list_scope;
        self.note_capture = orig_note_capture;
        self.note_at = orig_note_at;
        self.note_drafts = orig_note_drafts;
        self.last_focus = orig_last_focus;
        self.poll = orig_poll;
        self.invalidate_caches();
        self.composer
            .update(cx, |i, cx| i.set_value(orig_composer, w, cx));
    }
}
