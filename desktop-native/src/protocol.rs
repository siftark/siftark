//! Only presentation data crosses this boundary. No handles to SQLite or provider configuration.
use serde::Deserialize;
use std::collections::HashMap;

#[derive(Clone, Copy, Debug, Default, Deserialize, serde::Serialize, PartialEq, Eq)]
#[serde(rename_all = "lowercase")]
pub enum ColorScheme {
    #[default]
    System,
    Light,
    Dark,
}

#[derive(Clone, Debug, Default, Deserialize, PartialEq, Eq)]
pub struct SourceMeta {
    #[serde(default)]
    pub fg_light: String,
    #[serde(default)]
    pub bg_light: String,
    #[serde(default)]
    pub fg_dark: String,
    #[serde(default)]
    pub bg_dark: String,
    #[serde(default)]
    pub icon_key: String,
}

#[derive(Clone, Debug, Default, Deserialize, PartialEq, Eq)]
pub struct EmbedRule {
    #[serde(default)]
    pub provider: String,
    #[serde(default)]
    pub host: String,
    #[serde(default)]
    pub path: String,
}

#[derive(Clone, Debug, Default, Deserialize)]
pub struct Features {
    #[serde(default)]
    pub vault_enabled: bool,
    #[serde(default)]
    pub vault_label: String,
    #[serde(default)]
    pub vault_workbench_prefix: Option<String>,
    #[serde(default)]
    pub external_url_prefixes: Vec<String>,
    #[serde(default)]
    pub asr_platforms: Vec<Link>,
    #[serde(default)]
    pub embed_rules: Vec<EmbedRule>,
    #[serde(default)]
    pub library_root: String,
    #[allow(dead_code)]
    #[serde(default)]
    pub sample: bool,
}

#[derive(Default, Deserialize)]
pub struct Nav {
    pub theme: ColorScheme,
    pub total: usize,
    pub pinned: usize,
    pub unread: usize,
    pub notebook_count: usize,
    #[serde(default)]
    pub sources: Vec<Link>,
    #[serde(default)]
    pub source_meta: HashMap<String, SourceMeta>,
    #[serde(default)]
    pub features: Features,
    pub topics: Vec<Link>,
    pub chats: Vec<Link>,
    pub model: String,
    pub ai_ready: bool,
    #[serde(default)]
    pub pending_actions_count: usize,
    pub connections: Option<Connections>,
    pub imports: ImportFormats,
}

#[derive(Default, Deserialize)]
pub struct ImportFormats {
    pub file: Vec<String>,
    pub image: Vec<String>,
    pub video: Vec<String>,
}

#[derive(Clone, Debug, Deserialize, PartialEq, Eq)]
pub struct Link {
    pub id: String,
    pub title: String,
    #[serde(default)]
    pub count: usize,
}

#[derive(Deserialize)]
pub struct Listing<T> {
    pub items: Vec<T>,
    pub total: usize,
    pub page: usize,
    pub pages: usize,
    #[serde(default)]
    pub actions: Vec<ActionCard>,
}

#[derive(Deserialize)]
pub struct Entry {
    pub id: String,
    #[serde(default)]
    pub capture: Option<String>,
    pub title: String,
    #[serde(default)]
    pub headline: String,
    pub host: String,
    #[serde(default)]
    pub source_kind: String,
    #[serde(default)]
    pub source_label: String,
    #[allow(dead_code)]
    #[serde(default)]
    pub content_archetype: String,
    #[serde(default)]
    pub author: Option<String>,
    #[serde(default)]
    pub handle: Option<String>,
    #[serde(default)]
    pub avatar: Option<String>,
    #[serde(default)]
    pub thumbnail: Option<String>,
    #[serde(default)]
    pub thumbnail_contain: bool,
    #[serde(default)]
    pub media_count: usize,
    #[serde(default)]
    pub reply_count: usize,
    #[serde(default)]
    pub x_bookmark: bool,
    pub date: String,
    pub kind: String,
    pub excerpt: String,
    pub read: bool,
    pub pinned: bool,
    pub summary: bool,
}

#[derive(Deserialize)]
pub struct ReadingPick {
    pub target: Target,
    #[serde(default)]
    pub passage: bool,
    pub title: String,
    pub host: String,
    pub excerpt: String,
    pub position: Option<usize>,
    pub minutes: Option<usize>,
    #[serde(default)]
    pub pinned: bool,
    #[serde(default)]
    pub read: bool,
}

#[derive(Deserialize)]
pub struct Daily {
    pub date: String,
    pub resume: Option<ReadingPick>,
    pub passage: Option<ReadingPick>,
    pub picks: Vec<ReadingPick>,
    pub eligible: usize,
    pub readable: usize,
    pub recall: Option<Clipping>,
    pub review_count: usize,
}

#[derive(Deserialize)]
pub struct Clipping {
    pub id: String,
    pub captured: String,
    pub title: String,
    pub host: String,
    pub target: Target,
    pub date: String,
    pub position: Option<usize>,
    pub body: String,
    pub quote: Option<String>,
    pub clipped: bool,
    pub next_id: Option<String>,
    pub sequence: usize,
}

#[derive(Deserialize)]
pub struct Comparison {
    pub left: Clipping,
    pub right: Clipping,
}

#[derive(Deserialize)]
pub struct Review {
    pub card: Clipping,
    pub hint: Option<String>,
    pub total: usize,
}

#[derive(Deserialize)]
pub struct ConversationEntry {
    pub id: String,
    pub title: String,
    pub label: String,
    pub date: String,
    pub excerpt: String,
    pub state: Option<String>,
}

#[derive(Deserialize)]
pub struct Activity {
    pub resource_id: String,
    pub title: String,
    pub message: String,
    pub label: String,
    pub tone: String,
    pub status: String,
}

#[derive(Clone, Debug, PartialEq, Deserialize)]
pub struct Target {
    pub id: String,
    pub capture: Option<String>,
    pub doc: Option<String>,
}

impl Target {
    pub fn latest(id: &str) -> Self {
        Self {
            id: id.to_owned(),
            capture: None,
            doc: None,
        }
    }
}

#[derive(Deserialize)]
pub struct Hits {
    pub mode: String,
    pub shifted: bool,
    pub total: usize,
    pub next: Option<String>,
    pub items: Vec<Hit>,
}
#[derive(Deserialize)]
pub struct Hit {
    #[serde(flatten)]
    pub target: Target,
    pub title: String,
    pub excerpt: String,
    pub origin: String,
    pub note: Option<String>,
    pub tag: bool,
}

#[derive(Deserialize)]
pub struct PointText {
    pub text: String,
    pub target: Option<Target>,
}

#[derive(Deserialize)]
pub struct SummaryLine {
    pub heading: bool,
    pub text: String,
    pub refs: Vec<SummaryLink>,
}

#[derive(Deserialize)]
pub struct SummaryLink {
    pub label: String,
    pub doc: String,
}

#[derive(Clone, Deserialize)]
pub struct Figure {
    pub path: Option<String>,
    pub caption: String,
    pub status: Option<String>,
}

#[derive(Deserialize)]
#[serde(untagged)]
pub enum ReadingPart {
    Text(String),
    Picture(Figure),
}

#[derive(Deserialize)]
pub struct Block {
    #[serde(default)]
    pub before: Vec<Figure>,
    #[serde(default)]
    pub after: Vec<Figure>,
    #[serde(default)]
    pub parts: Vec<ReadingPart>,
    #[serde(default)]
    pub translated_parts: Vec<ReadingPart>,
    pub id: String,
    pub translated: Option<String>,
    pub kind: String,
    pub text: String,
    pub pos: Option<usize>,
    pub ms: Option<u64>,
    #[allow(dead_code)]
    #[serde(default)]
    pub end_ms: Option<u64>,
    #[serde(default)]
    pub time_precision: Option<String>,
    #[serde(default)]
    pub x_role: Option<String>,
    #[serde(default)]
    pub x_post: Option<String>,
}

#[derive(Clone, Deserialize)]
pub struct Playback {
    pub provider: String,
    #[allow(dead_code)]
    pub video_id: String,
    pub part: Option<u32>,
    pub watch_url: String,
    #[serde(default)]
    pub supports_time: bool,
    pub poster: Option<Figure>,
    #[serde(default)]
    pub embed_url: Option<String>,
    #[serde(default)]
    pub time_param: Option<String>,
}

#[derive(Clone, Deserialize)]
pub struct RepoProfile {
    pub full_name: String,
    #[serde(default)]
    pub description: String,
    pub language: Option<String>,
    pub license: Option<String>,
    pub default_branch: Option<String>,
    pub stars: Option<u64>,
    pub forks: Option<u64>,
    pub open_issues: Option<u64>,
    #[serde(default)]
    pub topics: Vec<String>,
    #[allow(dead_code)]
    pub captured_at: Option<String>,
    #[allow(dead_code)]
    pub source: Option<String>,
}

#[derive(Deserialize)]
#[serde(tag = "state", rename_all = "snake_case")]
pub enum Translation {
    Ready {
        title: String,
    },
    Available,
    Queued,
    Failed {
        #[serde(default)]
        reason: Option<String>,
    },
    TooLong,
}

#[derive(Deserialize)]
pub struct Version {
    pub id: String,
    pub date: String,
}

#[derive(Deserialize)]
pub struct Note {
    pub id: String,
    pub body: String,
    pub date: String,
    pub doc: Option<String>,
}

#[derive(Deserialize)]
pub struct CommentItem {
    #[allow(dead_code)]
    pub id: String,
    pub handle: String,
    #[serde(default)]
    pub author_name: String,
    #[allow(dead_code)]
    pub url: String,
    pub text: String,
}

#[derive(Clone, Deserialize)]
pub struct EmbeddedMediaRef {
    #[allow(dead_code)]
    pub kind: String,
    pub platform: String,
    #[allow(dead_code)]
    pub native_ref: String,
    pub label: String,
    pub note: String,
    pub resource_id: Option<String>,
    pub has_capture: bool,
}

#[derive(Clone, Debug, Deserialize, Default)]
pub struct ActionCard {
    pub action_id: String,
    #[allow(dead_code)]
    #[serde(default)]
    pub action_kind: String,
    #[serde(default)]
    pub resource_id: String,
    #[serde(default)]
    pub capture_id: String,
    #[serde(default)]
    pub title: String,
    #[allow(dead_code)]
    #[serde(default)]
    pub caller: String,
    #[serde(default)]
    pub state: String,
    #[serde(default)]
    pub summary_text: String,
    #[allow(dead_code)]
    #[serde(default)]
    pub error_category: Option<String>,
    #[serde(default)]
    pub stage: String,
    #[serde(default)]
    pub segment: Option<u64>,
    #[serde(default)]
    pub total_segments: Option<u64>,
    #[serde(default)]
    pub local_ready: bool,
}

#[derive(Clone, Debug, Deserialize, Default)]
pub struct ActionCandidate {
    pub resource_id: String,
    #[serde(default)]
    pub capture_id: Option<String>,
    #[serde(default)]
    pub title: String,
    #[serde(default)]
    pub platform: String,
    #[serde(default)]
    pub native_id: String,
    #[allow(dead_code)]
    #[serde(default)]
    pub captured_at: String,
}

#[derive(Clone, Debug, Deserialize, Default)]
pub struct TranscriptionSummary {
    pub state: String,
    #[serde(default)]
    pub reason: String,
    #[serde(default)]
    pub can_request_local: bool,
    #[serde(default)]
    pub local_ready: bool,
    #[allow(dead_code)]
    #[serde(default)]
    pub provider_status: String,
    #[serde(default)]
    pub action: Option<ActionCard>,
}

#[derive(Clone, Debug, Deserialize, Default)]
pub struct TranscriptionSettings {
    #[serde(default)]
    pub endpoint: String,
    #[serde(default)]
    pub endpoint_mode: String,
    #[serde(default)]
    pub enabled: bool,
    #[serde(default)]
    pub platforms: Vec<String>,
    #[serde(default)]
    pub allow_audio_fetch: bool,
    #[serde(default)]
    pub include_imports: bool,
    #[serde(default)]
    pub keep_audio: bool,
    #[serde(default)]
    pub max_duration_minutes: Option<i32>,
    #[serde(default)]
    pub consent_revision: i64,
    #[serde(default)]
    pub endpoint_drifted: bool,
    #[allow(dead_code)]
    #[serde(default)]
    pub permissions_default_asr: bool,
}

#[derive(Clone, Debug, Deserialize, Default)]
pub struct LocalAsrProbe {
    #[serde(default)]
    pub reachable: bool,
    #[allow(dead_code)]
    #[serde(default)]
    pub tested_transcription: bool,
    #[allow(dead_code)]
    #[serde(default)]
    pub endpoint_mode: String,
    #[allow(dead_code)]
    #[serde(default)]
    pub reason: String,
    #[serde(default)]
    pub message: String,
}

#[derive(Deserialize)]
pub struct Article {
    pub id: String,
    pub translation: Option<Translation>,
    pub title: String,
    pub post_author: Option<String>,
    pub url: String,
    pub platform: String,
    #[serde(default)]
    pub source_kind: String,
    #[serde(default)]
    pub source_label: String,
    #[allow(dead_code)]
    #[serde(default)]
    pub content_archetype: String,
    #[serde(default)]
    pub embedded_media: Vec<EmbeddedMediaRef>,
    #[serde(default)]
    pub repairable_images: usize,
    #[serde(default)]
    pub playback: Option<Playback>,
    #[serde(default)]
    pub repo_profile: Option<RepoProfile>,
    #[serde(default)]
    pub author_name: Option<String>,
    #[serde(default)]
    pub author_handle: Option<String>,
    #[serde(default)]
    pub avatar: Option<String>,
    #[serde(default)]
    pub reply_count: usize,
    pub capture: Option<String>,
    pub read: bool,
    pub pinned: bool,
    pub status: String,
    pub action: String,
    pub message: String,
    pub label: String,
    pub readable: bool,
    pub overview: String,
    pub points: Vec<PointText>,
    pub summary: Vec<SummaryLine>,
    pub summary_clipped: bool,
    pub docs: Vec<Block>,
    pub next: Option<String>,
    pub total: Option<usize>,
    pub focus: Option<String>,
    pub version_note: Option<String>,
    pub bookmark: Option<String>,
    pub versions: Vec<Version>,
    pub images: Vec<Figure>,
    pub unplaced: Vec<Figure>,
    pub topics: Vec<String>,
    pub tags: Vec<String>,
    pub notes: Vec<Note>,
    #[serde(default)]
    pub comments: Vec<CommentItem>,
    #[serde(default)]
    pub transcription: Option<TranscriptionSummary>,
    pub threads: Vec<Link>,
    pub chat: Option<Chat>,
}
impl Article {
    pub fn target(&self, doc: Option<String>) -> Target {
        Target {
            id: self.id.clone(),
            capture: self.capture.clone(),
            doc,
        }
    }
}

#[derive(Deserialize)]
pub struct Chat {
    pub scope_detail: String,
    pub history_vault: Option<bool>,
    pub history_notes: Option<bool>,
    pub selection: Option<Choice>,
    pub recipient: Option<String>,
    pub id: String,
    pub label: String,
    pub title: String,
    pub messages: Vec<Message>,
    pub full: bool,
    pub active: Option<Run>,
    pub events: Vec<Progress>,
}

#[derive(Deserialize)]
pub struct Message {
    pub model_name: Option<String>,
    pub role: String,
    pub text: String,
    pub sources: Vec<Source>,
    #[serde(default)]
    pub actions: Vec<ActionCard>,
    #[serde(default)]
    pub candidates: Vec<ActionCandidate>,
}

#[derive(Deserialize)]
pub struct Progress {
    pub label: String,
    #[serde(default)]
    pub detail: String,
}

#[derive(Deserialize)]
pub struct Source {
    pub x_ref: Option<XRef>,
    pub target: Option<Target>,
    pub label: String,
    pub title: String,
    pub excerpt: String,
}

#[derive(Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum Recovery {
    Settings,
    Library,
    Restart,
    Source { target: Target },
}

#[derive(Deserialize)]
pub struct Run {
    pub recovery: Option<Recovery>,
    pub can_stop: bool,
    pub run_id: String,
    pub state: String,
    pub label: String,
    pub detail: Option<String>,
}

impl Run {
    pub fn busy(&self) -> bool {
        matches!(self.state.as_str(), "queued" | "running")
    }
}

#[derive(Deserialize, serde::Serialize, Debug, Clone, Copy, PartialEq)]
pub struct Limits {
    pub max_model_calls: i32,
    pub max_tool_calls: i32,
    pub request_timeout_s: i32,
}

#[derive(Deserialize)]
pub struct ModelStatus {
    pub host: String,
    pub has_key: bool,
    pub allowed: bool,
    pub limits: Limits,
}

#[derive(Deserialize)]
pub struct Day {
    pub date: String,
    pub requests: u64,
}

#[derive(Clone, Debug, Default, Deserialize)]
pub struct PriceRow {
    pub provider: String,
    pub model: String,
    pub currency: String,
    pub input_per_million: Option<String>,
    pub output_per_million: Option<String>,
    pub cache_per_million: Option<String>,
}

#[derive(Deserialize)]
pub struct Usage {
    pub config: Option<ModelStatus>,
    pub currency: String,
    #[serde(default)]
    pub timezone: String,
    #[serde(default)]
    pub default_timezone: String,
    #[serde(default)]
    pub prices: Vec<PriceRow>,
    pub trend: Vec<Day>,
    pub summary: Counts,
    pub days: u32,
    pub models: Vec<Counts>,
}

#[derive(Deserialize)]
pub struct Counts {
    pub requests: u64,
    pub tokens: Option<u64>,
    pub token_requests: u64,
    pub cost_requests: u64,
    pub cost: Option<String>,
    pub cache_rate: Option<f64>,
    pub model: Option<String>,
    pub provider: Option<String>,
    pub success_rate: Option<f64>,
}

#[derive(Deserialize)]
pub struct SourceList {
    pub sources: Vec<FeedSource>,
    pub path: Option<String>,
}

#[derive(Deserialize, Clone)]
pub struct FeedSource {
    pub title: String,
    pub url: String,
}

#[derive(Deserialize)]
pub struct FeedIndex {
    #[serde(flatten)]
    pub source: FeedSource,
    pub fetched: String,
    pub skipped: usize,
    pub items: Vec<LinkRow>,
}

#[derive(Deserialize)]
pub struct LinkPlan {
    pub items: Vec<LinkRow>,
}

#[derive(Deserialize, Clone, Copy, Debug, PartialEq, Eq)]
#[serde(rename_all = "lowercase")]
pub enum Check {
    New,
    File,
    Short,
    Saved,
    Attention,
    Removed,
    Duplicate,
    Invalid,
}

#[derive(Deserialize)]
pub struct LinkRow {
    pub url: String,
    pub identity: String,
    pub id: Option<String>,
    pub status: Check,
    #[serde(default)]
    pub title: String,
    #[serde(default)]
    pub summary: String,
    #[serde(default)]
    pub date: String,
    #[serde(skip)]
    pub selected: bool,
    pub result: Option<String>,
}

impl LinkRow {
    pub fn available(&self, sample: bool) -> bool {
        matches!(self.status, Check::New | Check::File) || (self.status == Check::Short && !sample)
    }
}

#[derive(Deserialize)]
pub struct ClipReceipt {
    pub id: String,
    pub message: String,
    pub state: String,
}

#[derive(Clone, Debug, Deserialize, PartialEq, Eq)]
pub struct BrowserOption {
    pub id: String,
    pub name: String,
}

/// Only local clip metadata and the user-visible extension folder reach GPUI.
#[derive(Deserialize)]
pub struct BrowserInbox {
    pub client: String,
    #[serde(default)]
    pub clients: Vec<BrowserOption>,
    pub state: String,
    pub bookmark_setup: Option<String>,
    pub extension: Option<std::path::PathBuf>,
    pub counts: BrowserCounts,
    pub list: Listing<BrowserItem>,
}

#[derive(Deserialize)]
pub struct BrowserCounts {
    pub all: usize,
    pub bookmarks: usize,
    pub waiting: usize,
}

#[derive(Deserialize)]
pub struct BrowserItem {
    pub target: Target,
    pub title: String,
    pub host: String,
    #[serde(default)]
    pub source_kind: String,
    #[serde(default)]
    pub avatar: Option<String>,
    pub label: String,
    pub bookmark: bool,
    pub waiting: bool,
    pub date: String,
}

#[derive(Default, Deserialize)]
pub struct Connections {
    pub providers: Vec<Supplier>,
    pub answer_limit: usize,
    pub default: String,
    pub revision: String,
    pub cloud: bool,
    pub web: bool,
    pub notes: bool,
    pub calc: bool,
}

#[derive(Deserialize)]
pub struct Supplier {
    pub id: String,
    pub name: String,
    pub url: String,
    pub has_key: bool,
    pub enabled: bool,
    pub recipient: String,
    pub original: bool,
    #[serde(default)]
    pub allow_local_http: bool,
    pub models: Vec<AiModel>,
}

#[derive(Deserialize, Clone, serde::Serialize)]
pub struct AiModel {
    pub id: String,
    pub name: String,
    pub model: String,
    pub context: usize,
    pub output: usize,
    pub wire: String,
    pub levels: Vec<String>,
    pub enabled: bool,
    pub tools: bool,
}

#[derive(Deserialize, Clone, Default)]
pub struct Choice {
    pub model: String,
    pub effort: String,
}

#[derive(Deserialize)]
pub struct VaultPage {
    pub heading: String,
    pub detail: String,
    pub copy: Option<String>,
    pub workbench: Option<String>,
    pub next: Option<String>,
    pub items: Vec<VaultRow>,
}
#[derive(Deserialize)]
pub struct VaultRow {
    pub title: String,
    pub detail: String,
    pub figure: Option<Figure>,
    pub target: Option<Target>,
    pub link: Option<String>,
    #[serde(default)]
    pub kind: String,
    #[serde(default)]
    pub meta: Option<String>,
    #[serde(default)]
    pub tags: Vec<String>,
}
#[derive(Clone, Debug, Default, Deserialize)]
pub struct McpClientConfig {
    pub id: String,
    pub name: String,
    #[allow(dead_code)]
    #[serde(default)]
    pub format: String,
    #[serde(default)]
    pub path_hint: String,
    pub snippet: String,
}

#[derive(Clone, Debug, Default, Deserialize)]
pub struct McpConfig {
    #[allow(dead_code)]
    #[serde(default)]
    pub library_root: String,
    #[allow(dead_code)]
    #[serde(default)]
    pub command: String,
    #[serde(default)]
    pub clients: Vec<McpClientConfig>,
}

#[derive(Clone, Debug, Default, Deserialize)]
pub struct EmbeddingJob {
    #[serde(default)]
    pub active: bool,
    #[serde(default)]
    pub kind: String,
    #[serde(default)]
    pub stage: String,
    #[serde(default)]
    pub percent: u32,
    #[serde(default)]
    pub message: String,
    #[serde(default)]
    pub error: Option<String>,
    #[serde(default)]
    pub cancelled: bool,
}

#[derive(Clone, Debug, Default, Deserialize)]
pub struct EmbeddingStatus {
    #[serde(default)]
    pub installed: bool,
    #[serde(default)]
    pub model: String,
    #[allow(dead_code)]
    #[serde(default)]
    pub revision: String,
    #[serde(default)]
    pub path: String,
    #[serde(default)]
    pub size_mb: f64,
    #[serde(default)]
    pub approx_size_label: String,
    #[serde(default)]
    pub mode: String,
    #[serde(default)]
    pub message: String,
    #[serde(default)]
    pub job: EmbeddingJob,
}

#[derive(Clone, Debug, Default, Deserialize)]
pub struct SearchSettings {
    #[serde(default)]
    pub provider: String,
    #[serde(default)]
    pub searxng_url: String,
    #[serde(default)]
    pub has_key: bool,
    #[serde(default)]
    pub key_source: String,
    #[serde(default)]
    pub env_var: String,
}

#[derive(Deserialize)]
pub struct XRef {
    pub kind: String,
    pub evidence_id: String,
}

#[cfg(test)]
mod tests {
    use super::{Article, BrowserInbox, Nav};

    #[test]
    fn deserializes_plugin_bookmark_article_and_nav_defaults() {
        let raw = r#"{
            "id": "01JXXXXXXXXXXXXXXXXXXXXXXX",
            "title": "Preprint Note",
            "url": "https://preprints.example.org/p/42",
            "platform": "preprints.example.org",
            "source_kind": "preprint",
            "source_label": "Preprint",
            "capture": "01JYYYYYYYYYYYYYYYYYYYYYYY",
            "read": false,
            "pinned": false,
            "status": "unavailable",
            "action": "",
            "message": "请在浏览器打开原页，用「纸燕浏览器扩展」保存可见图文与已展开评论。",
            "label": "暂未取得正文",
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
            "comments": [
                {"id": "c1", "handle": "", "author_name": "Reader", "url": "", "text": "Isolated comment"}
            ],
            "threads": [],
            "chat": null
        }"#;
        let article: Article = serde_json::from_str(raw).expect("valid Article JSON");
        assert!(article.action.is_empty());
        assert_eq!(article.source_kind, "preprint");
        assert_eq!(article.comments.len(), 1);

        let nav: Nav = serde_json::from_str(
            r#"{
                "theme": "system",
                "total": 0,
                "pinned": 0,
                "unread": 0,
                "notebook_count": 0,
                "sources": [],
                "topics": [],
                "chats": [],
                "model": "",
                "ai_ready": false,
                "connections": null,
                "imports": {"file": [], "image": [], "video": []}
            }"#,
        )
        .expect("nav deserializes without optional plugin fields");
        assert!(!nav.features.vault_enabled);
        assert!(nav.source_meta.is_empty());

        let inbox: BrowserInbox = serde_json::from_str(
            r#"{
                "client": "chrome",
                "clients": [{"id": "chrome", "name": "Chrome"}, {"id": "arc", "name": "Arc"}],
                "state": "available",
                "bookmark_setup": null,
                "extension": null,
                "counts": {"all": 0, "bookmarks": 0, "waiting": 0},
                "list": {"items": [], "total": 0, "page": 1, "pages": 1}
            }"#,
        )
        .expect("browser inbox");
        assert_eq!(inbox.client, "chrome");
        assert_eq!(inbox.clients.len(), 2);
    }
}
