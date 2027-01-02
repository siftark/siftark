//! Navigation and view models. Each page accepts only its own response.
use crate::i18n::UiLocale;
use crate::protocol::*;
use serde_json::{Value, json};

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Filter {
    All,
    Unread,
    Pinned,
    Topic(String),
}

#[derive(Clone, Debug, Copy, PartialEq, Eq)]
pub enum SearchMode {
    Keyword,
    Semantic,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum SplitTab {
    Reader,
    Vault(String),
}

pub enum SplitDetail {
    Idle,
    Loading,
    Ready(Box<Article>),
    Error(String),
}

pub enum SplitVault {
    Idle,
    Loading,
    Ready(VaultPage),
    Error(String),
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum ExportTarget {
    Capture(String),
    Topic(String),
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct UpgradeTarget {
    pub root: std::path::PathBuf,
    pub from_version: u32,
    pub to_version: u32,
    pub persist_config: bool,
    pub sample: bool,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum AskScope {
    Library,
    Topic(String),
    Capture { rid: String, capture: String },
    Session(String),
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Route {
    Today(u32, usize),
    Notebook(String, &'static str, usize),
    Review(String),
    Compare(String, String),
    Shelf(Filter, Option<String>, usize),
    Search(String, Option<String>, Option<String>, SearchMode),
    Read(Target, Option<String>),
    Beside(Target, Option<String>, Option<String>),
    Surrounding(Target),
    Chat(String),
    History(String, usize),
    NewChat,
    Restart { session: String, label: String },
    Capture,
    Batch,
    Inbox(Option<String>),
    Vault(Option<Target>, String, Option<String>, Option<String>),
    Browser(&'static str, usize, Option<String>),
    Updates(usize),
    Activity(usize),
    Settings(u32),
}

impl Route {
    pub fn notebook() -> Self {
        Self::Notebook(String::new(), "all", 1)
    }
    pub fn home() -> Self {
        Self::Shelf(Filter::All, None, 1)
    }
    pub fn topic(&self) -> Option<&str> {
        match self {
            Self::Shelf(Filter::Topic(t), ..) | Self::Search(_, Some(t), ..) => Some(t),
            _ => None,
        }
    }
    pub(super) fn is_swr_cacheable(&self) -> bool {
        matches!(
            self,
            Self::Today(..)
                | Self::Shelf(..)
                | Self::Notebook(..)
                | Self::Inbox(_)
                | Self::Browser(..)
                | Self::Activity(_)
        )
    }
    pub(super) fn request(&self) -> Option<(&'static str, Value)> {
        Some(match self {
            Self::Today(minutes, offset) => ("today", json!({"minutes":minutes, "offset":offset})),
            Self::Notebook(text, kind, page) => {
                ("notebook", json!({"text":text, "kind":kind,"page":page}))
            }
            Self::Vault(target, kind, cursor, focus) => (
                "vault_page",
                json!({"rid":target.as_ref().map(|t|&t.id),"capture":target.as_ref().and_then(|t|t.capture.as_ref()),"kind":kind,"cursor":cursor,"focus":focus}),
            ),
            Self::Browser(section, page, client) => (
                "browser_inbox",
                json!({"section":section,"page":page,"client":client}),
            ),
            Self::Inbox(_) | Self::Updates(_) => ("subscriptions", json!({})),
            Self::Compare(left, right) => ("compare_passages", json!({"left":left,"right":right})),
            Self::Review(note) => ("review", json!({"note":note})),
            Self::Shelf(filter, source, page) => (
                "shelf",
                json!({
                    "page":page,"topic":self.topic(),"source":source,"section": match filter{
                        Filter::Unread=>"unread", Filter::Pinned=>"pinned", _=>"all"
                    }
                }),
            ),
            Self::Beside(t, cursor, session) => (
                "article",
                json!({"rid":t.id,"capture":t.capture,"doc":t.doc,"cursor":cursor,
                                "thread":session,"companion":true}),
            ),
            Self::Surrounding(t) => (
                "article",
                json!({"rid":t.id,"capture":t.capture,"doc":t.doc,
                                                      "cursor":null,"context":true}),
            ),
            Self::Read(t, cursor) => (
                "article",
                json!({"rid":t.id,"capture":t.capture,"doc":t.doc,"cursor":cursor}),
            ),
            Self::Search(q, topic, cursor, mode) if !q.is_empty() => (
                "search",
                json!({"text":q,"topic":topic,"cursor":cursor,"semantic": *mode == SearchMode::Semantic}),
            ),
            Self::History(text, page) => ("history", json!({"text":text,"page":page})),
            Self::Chat(id) => ("conversation", json!({"session":id})),
            Self::Activity(page) => ("activity", json!({"page":page})),
            Self::Settings(days) => ("usage", json!({"days":days})),
            _ => return None,
        })
    }
}

#[derive(Clone, Copy, PartialEq)]
pub enum Panel {
    Notes,
    Topics,
    Versions,
    Details,
    Export,
}

pub enum Page {
    Loading,
    Today(Box<Daily>),
    Notebook(Listing<Clipping>),
    Review(Box<Review>),
    Compare(Box<Comparison>),
    Vault(VaultPage),
    Browser(BrowserInbox),
    Inbox(SourceList),
    Shelf(Listing<Entry>),
    Hits(Hits),
    Article(Box<Article>),
    Chat(Chat),
    History(Listing<ConversationEntry>),
    Activity(Listing<Activity>),
    Settings(Usage),
    Static,
    Error(String),
}

impl Page {
    pub(super) fn parse(route: &Route, data: Value) -> serde_json::Result<Self> {
        use serde_json::from_value;
        Ok(match route {
            Route::Today(..) => Self::Today(from_value(data)?),
            Route::Notebook(..) => Self::Notebook(from_value(data)?),
            Route::Compare(..) => Self::Compare(from_value(data)?),
            Route::Review(..) => Self::Review(from_value(data)?),
            Route::Vault(..) => Self::Vault(from_value(data)?),
            Route::Browser(..) => Self::Browser(from_value(data)?),
            Route::Inbox(..) | Route::Updates(_) => Self::Inbox(from_value(data)?),
            Route::Shelf(..) => Self::Shelf(from_value(data)?),
            Route::Search(..) => Self::Hits(from_value(data)?),
            Route::Read(..) | Route::Beside(..) | Route::Surrounding(..) => {
                Self::Article(from_value(data)?)
            }
            Route::Chat(_) => Self::Chat(from_value(data)?),
            Route::History(..) => Self::History(from_value(data)?),
            Route::Activity(_) => Self::Activity(from_value(data)?),
            Route::Settings(_) => Self::Settings(from_value(data)?),
            _ => Self::Static,
        })
    }
}

#[derive(Clone)]
pub enum Act {
    Go(Route),
    Back,
    Forward,
    Reload,
    Search,
    ToggleSide,
    Theme,
    SetTheme(ColorScheme),
    #[allow(dead_code)]
    SetLanguage(UiLocale),
    SetLimits(Option<Limits>),
    Locate(Target),
    SelectCard(Target),
    SplitPage(Target, String),
    SplitTab(SplitTab),
    SplitVaultNext(String),
    ToggleAskScope,
    OpenExport(bool),
    OpenHit(Target, Panel, Option<String>),
    OpenPanel(Panel),
    ClosePanel,
    NewTopic,
    Command(&'static str, Value),
    Submit,
    Ai(super::AiAction),
    Edit(String),
    Pick,
    ImportSource(String),
    ClearFile,
    Intent(&'static str),
    Capture,
    Collect(super::Collect),
    AddTopic(Option<String>),
    SaveNote,
    NoteAt(Option<String>),
    Copy(String),
    ShowSteps,
    RevealQuote,
    ToggleHint,
    AskReview,
    SaveReflection,
    Pair(Option<String>),
    StartReading(Target),
    ReadThrough,
    ToggleSummary,
    ToggleLanguage,
    ParallelText,
    Companion(Option<String>),
    AskPassage(String),
    CloseCompanion,
    Preview(Option<Figure>),
    Unplaced,
    Dismiss,
    Metadata(&'static str),
    Export,
    ShowConnection,
    OpenVault,
    OpenPost,
    OpenExternal(String),
    PlayInline(Option<u32>),
    StopInline,
    RevealExtension,
    Reveal,
    OpenSampleVault,
    ResetSampleVault,
    ExitSampleVault,
    ChooseLibraryRoot,
    UpgradeVault,
    OpenMcpSetup,
    OpenSettings(super::AiTab),
    SelectMcpClient(String),
    DownloadEmbeddings,
    CancelEmbeddingDownload,
    ReindexEmbeddings,
    RemoveTag(String),
    StartEditNote(String, String),
    CancelEditNote,
    SaveEditNote,
    DeleteNote(String),
    StartRenameTopic(String, String),
    CancelRenameTopic,
    SaveRenameTopic,
    DeleteTopic(String),
    RemoveTopicMember(String, String),
    RemoveResource(String),
    RestoreResource(String),
    ToggleActionKeepAudio(String),
    StartLocalTranscription(String, Option<String>),
    ReparseVideo(String),
    SetActivityFilter(ActivityFilter),
    ToggleVideoDescription(String),
    SetUsagePrefs {
        currency: Option<String>,
        timezone: Option<String>,
    },
    EditPrice(String, String),
    CancelPrice,
    SaveModelPrice,
    BackupCreate,
    BackupVerify,
    BackupRestore,
    SetSearchProvider(String),
    SaveSearchSettings,
    SaveAsrEndpoint,
    ToggleShelfUnread,
    ToggleShelfPinned,
    SetShelfSort(&'static str, &'static str),
    SetShelfTag(Option<String>),
    SetSearchReadFilter(Option<&'static str>),
    SetSearchTagFilter(Option<String>),
    CardStep(i32),
    OpenSelectedCard,
    CloseOrQuit,
    Escape,
}
