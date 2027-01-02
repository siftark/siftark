//! Window-local drafts. Only stable IDs cross into chat requests.
use super::*;
use crate::i18n::{self, UiLocale};

#[derive(Clone, Copy, Default, PartialEq, Eq)]
pub enum AiTab {
    #[default]
    Models,
    Rules,
    Transcription,
    General,
    Usage,
}

#[derive(Clone, Copy, PartialEq, Eq)]
pub enum AiMenu {
    Models,
    Rights,
    Scope,
    Context,
    Confirm,
}

#[derive(Clone)]
pub enum AiAction {
    Menu(AiMenu),
    Tab(AiTab),
    Close,
    Confirm,
    Pick(String),
    Level(String),
    Tool(&'static str),
    Provider(String),
    EditProvider(String),
    EditModel(String),
    Wire(&'static str),
    Allowed(&'static str),
    Toggle(&'static str),
    LocalPreset(&'static str),
    Save,
    Test(String),
    Background(String),
    Apply,
    Rule(&'static str),
    ProbeAsr,
    TxToggle(&'static str),
    TxPlatform(String),
    TxMaxDuration(Option<i32>),
    TxSave,
}

pub enum Editor {
    Provider {
        id: String,
        name: Entity<InputState>,
        url: Entity<InputState>,
        key: Entity<InputState>,
        enabled: bool,
        unbind: bool,
        allow_local_http: bool,
    },
    Model {
        pid: String,
        draft: AiModel,
        name: Entity<InputState>,
        model: Entity<InputState>,
        context: Entity<InputState>,
        output: Entity<InputState>,
    },
    Confirm {
        mid: String,
        background: bool,
    },
}

#[derive(Default)]
pub struct AiState {
    pub tab: AiTab,
    pub menu: Option<AiMenu>,
    pub editor: Option<Editor>,
    pub provider: String,
    pub notes: bool,
    pub x_vault: bool,
    pub calc: bool,
    pub confirm: Option<Value>,
    choices: HashMap<String, Choice>,
    editing_revision: String,
}

impl AiState {
    pub(super) fn reset_turn(&mut self) {
        self.menu = None;
        self.confirm = None;
        self.notes = false;
        self.x_vault = false;
        self.calc = false;
    }
    pub(super) fn leave_draft(&mut self, key: &str) {
        self.choices.remove(key);
    }
    pub(super) fn clear_choices(&mut self) {
        self.choices.clear();
    }
}

pub fn is_loopback_base_url(raw: &str) -> bool {
    let trimmed = raw.trim().to_ascii_lowercase();
    let rest = trimmed
        .strip_prefix("http://")
        .or_else(|| trimmed.strip_prefix("https://"));
    let Some(after_scheme) = rest else {
        return false;
    };
    let host_port = after_scheme.split(['/', '?', '#']).next().unwrap_or("");
    if host_port.contains('@') {
        return false;
    }
    let host = if let Some(bracketed) = host_port.strip_prefix('[') {
        let Some((h, _)) = bracketed.split_once(']') else {
            return false;
        };
        h
    } else {
        host_port.split(':').next().unwrap_or("")
    };
    matches!(host, "127.0.0.1" | "localhost" | "::1")
}

pub const fn effort_label_for(locale: UiLocale, id: &str) -> &'static str {
    match id.as_bytes() {
        b"low" => i18n::t(locale, "低", "Low"),
        b"medium" => i18n::t(locale, "中", "Medium"),
        b"high" => i18n::t(locale, "高", "High"),
        b"max" => i18n::t(locale, "最高", "Max"),
        _ => i18n::t(locale, "关闭", "Off"),
    }
}

pub fn effort_label(id: &str) -> &'static str {
    effort_label_for(UiLocale::ZhCn, id)
}

pub fn wire_levels(wire: &str) -> &'static [&'static str] {
    match wire {
        "deepseek" => &["off", "low", "high", "max"],
        "reasoning" => &["off", "low", "medium", "high"],
        _ => &["off"],
    }
}

impl Connections {
    pub fn find(&self, mid: &str) -> Option<(&Supplier, &AiModel)> {
        self.providers
            .iter()
            .find_map(|p| p.models.iter().find(|m| m.id == mid).map(|m| (p, m)))
    }
}

fn input(
    value: &str,
    hint: &'static str,
    secret: bool,
    w: &mut Window,
    cx: &mut Context<Desk>,
) -> Entity<InputState> {
    let field = cx.new(|cx| InputState::new(w, cx).placeholder(hint).masked(secret));
    if !value.is_empty() {
        field.update(cx, |i, cx| i.set_value(value.to_owned(), w, cx));
    }
    field
}

impl Desk {
    pub fn book(&self) -> &Connections {
        static EMPTY: std::sync::LazyLock<Connections> =
            std::sync::LazyLock::new(Connections::default);
        self.nav.connections.as_ref().unwrap_or(&EMPTY)
    }
    pub fn supplier(&self) -> Option<&Supplier> {
        self.book()
            .providers
            .iter()
            .find(|p| p.id == self.ai.provider)
            .or_else(|| self.book().providers.first())
    }
    pub fn current_chat(&self) -> Option<&Chat> {
        match &self.page {
            Page::Chat(c) => Some(c),
            Page::Article(a) => a.chat.as_ref(),
            _ => None,
        }
    }
    pub fn choice(&self) -> Choice {
        let mut pick = self
            .ai
            .choices
            .get(&self.draft_key)
            .or_else(|| self.current_chat().and_then(|c| c.selection.as_ref()))
            .cloned()
            .unwrap_or_else(|| Choice {
                model: self.book().default.clone(),
                effort: String::new(),
            });
        if let Some((_, m)) = self.book().find(&pick.model)
            && !m.levels.contains(&pick.effort)
        {
            pick.effort = m
                .levels
                .first()
                .cloned()
                .unwrap_or_else(|| "off".to_owned());
        }
        pick
    }
    pub fn chat_ready(&self) -> bool {
        if self.book().providers.is_empty() {
            return self.nav.ai_ready && self.nav.model.is_empty();
        }
        self.book()
            .find(&self.choice().model)
            .is_some_and(|(p, m)| {
                let local = p.allow_local_http && is_loopback_base_url(&p.url);
                (self.book().cloud || local)
                    && (p.has_key || local)
                    && p.enabled
                    && m.enabled
                    && m.tools
            })
    }
    pub fn different_recipient(&self) -> bool {
        let id = self.choice().model;
        let Some((p, _)) = self.book().find(&id) else {
            return false;
        };
        match self.current_chat() {
            Some(c) => c.recipient.as_ref() != Some(&p.recipient),
            None => id != "original" || !p.original,
        }
    }
    pub fn use_history(&self) -> bool {
        !self.different_recipient()
            && self.current_chat().is_some_and(|c| {
                c.history_notes == Some(self.ai.notes)
                    && c.history_vault.unwrap_or(false) == self.ai.x_vault
            })
    }
    pub(super) fn should_confirm(&self) -> bool {
        self.web || self.ai.notes || self.ai.calc || self.ai.x_vault || self.different_recipient()
    }
    pub(super) fn selection(&self, confirmed: bool) -> Option<Value> {
        let pick = self.choice();
        if pick.model.is_empty() {
            return None;
        }
        Some(
            json!({"model":pick.model,"effort":pick.effort,"notes":self.ai.notes,"calc":self.ai.calc,"x_vault":self.ai.x_vault,
            "revision":self.book().revision,"confirmed":confirmed}),
        )
    }

    pub(super) fn ai_action(&mut self, action: AiAction, w: &mut Window, cx: &mut Context<Self>) {
        if self.sample && !matches!(action, AiAction::Tab(AiTab::General | AiTab::Usage)) {
            return;
        }
        use AiAction::*;
        if self.busy() && !matches!(action, Close) {
            self.notice = Some(
                self.t(
                    "正在处理上一项操作，请稍后再试。",
                    "Another operation is still in progress. Please wait.",
                )
                .into(),
            );
            return;
        }
        let version = self.book().revision.clone();
        self.notice = None;
        self.translation_notice_active = false;
        match action {
            Close => {
                self.ai.editor = None;
                self.ai.menu = None;
                self.ai.confirm = None;
                if !matches!(self.route, Route::Settings(_)) {
                    self.composer.update(cx, |i, cx| i.focus(w, cx));
                }
            }
            Tab(tab) => {
                if self.ai.tab == AiTab::Transcription
                    && tab != AiTab::Transcription
                    && self.tx_dirty
                {
                    self.notice = Some(
                        self.t(
                            "「视频与转写」有未保存修改，已暂留草稿；切回可继续保存。",
                            "Unsaved changes in Video & Transcription were kept as a draft; switch back to save.",
                        )
                        .into(),
                    );
                }
                if !matches!(self.route, Route::Settings(_)) {
                    self.pending_ai_tab = Some(tab);
                    self.go(Route::Settings(30), w, cx);
                }
                self.scroll.set_offset(Point::default());
                self.ai.tab = tab;
                self.ai.editor = None;
                if tab == AiTab::Transcription && !self.sample && !self.tx_dirty {
                    self.request("transcription_settings", json!({}), Pending::TxSettings);
                } else if tab == AiTab::General {
                    self.request("mcp_config", json!({}), Pending::McpConfig);
                    self.request("embedding_status", json!({}), Pending::EmbeddingStatus);
                } else if tab == AiTab::Rules && !self.sample {
                    self.request("search_settings", json!({}), Pending::SearchSettings);
                }
            }
            ProbeAsr => {
                self.tx_probe = None;
                self.request("probe_local_asr", json!({}), Pending::TxProbe);
            }
            TxToggle(key) => {
                if let Some(cfg) = &mut self.tx_settings {
                    match key {
                        "enabled" => cfg.enabled = !cfg.enabled,
                        "allow_audio_fetch" => cfg.allow_audio_fetch = !cfg.allow_audio_fetch,
                        "include_imports" => cfg.include_imports = !cfg.include_imports,
                        "keep_audio" => cfg.keep_audio = !cfg.keep_audio,
                        _ => {}
                    }
                    self.tx_dirty = true;
                }
            }
            TxPlatform(pid) => {
                if let Some(cfg) = &mut self.tx_settings {
                    if cfg.platforms.iter().any(|p| p == &pid) {
                        cfg.platforms.retain(|p| p != &pid);
                    } else {
                        cfg.platforms.push(pid);
                    }
                    self.tx_dirty = true;
                }
            }
            TxMaxDuration(val) => {
                if let Some(cfg) = &mut self.tx_settings {
                    cfg.max_duration_minutes = val;
                    self.tx_dirty = true;
                }
            }
            TxSave => {
                if let Some(cfg) = self.tx_settings.clone() {
                    self.request(
                        "save_transcription_settings",
                        json!({
                            "enabled": cfg.enabled,
                            "platforms": cfg.platforms,
                            "allow_audio_fetch": cfg.allow_audio_fetch,
                            "include_imports": cfg.include_imports,
                            "keep_audio": cfg.keep_audio,
                            "max_duration_minutes": cfg.max_duration_minutes,
                            "expected_revision": cfg.consent_revision,
                        }),
                        Pending::TxSave,
                    );
                }
            }
            Menu(panel) => {
                if self
                    .current_chat()
                    .is_some_and(|c| c.active.as_ref().is_some_and(Run::busy))
                {
                    return;
                }
                self.ai.menu = if self.ai.menu == Some(panel) {
                    None
                } else {
                    Some(panel)
                };
                self.ai.confirm = None;
            }
            Confirm => self.submit(true, w, cx),
            Pick(id) => {
                let Some((p, m)) = self.book().find(&id) else {
                    return;
                };
                if !(p.enabled && (p.has_key || p.allow_local_http) && m.enabled && m.tools) {
                    self.notice = Some(
                        self.t(
                            "请先启用连接、填写密钥并核对工具能力。",
                            "Enable this provider, add an API key, and verify tool support first.",
                        )
                        .into(),
                    );
                    return;
                }
                let mut choice = self.choice();
                choice.model = id;
                if !m.levels.contains(&choice.effort) {
                    choice.effort = m
                        .levels
                        .first()
                        .cloned()
                        .unwrap_or_else(|| "off".to_owned());
                }
                self.ai.choices.insert(self.draft_key.clone(), choice);
            }
            Level(level) => {
                let mut c = self.choice();
                c.effort = level;
                self.ai.choices.insert(self.draft_key.clone(), c);
            }
            Tool(key) => match key {
                "web" if self.book().web => self.web = !self.web,
                "notes" if self.book().notes => self.ai.notes = !self.ai.notes,
                "x-vault" if self.nav.features.vault_enabled && self.book().cloud => {
                    self.ai.x_vault = !self.ai.x_vault
                }
                "calc" if self.book().calc => self.ai.calc = !self.ai.calc,
                _ => {
                    self.notice = Some(
                        self.t(
                            "请先在 Agent 权限中允许此操作。",
                            "Allow this capability in Agent Permissions first.",
                        )
                        .into(),
                    )
                }
            },
            Provider(pid) => {
                self.ai.provider = pid;
                self.ai.editor = None;
            }
            EditProvider(id) => {
                let locale = self.locale;
                let p = self.book().providers.iter().find(|p| p.id == id);
                self.ai.editor = Some(Editor::Provider {
                    name: input(
                        p.map_or("", |p| &p.name),
                        i18n::t(locale, "例如  我的模型服务", "e.g. My Model Provider"),
                        false,
                        w,
                        cx,
                    ),
                    url: input(
                        p.map_or("", |p| &p.url),
                        "https://api.example.com/v1",
                        false,
                        w,
                        cx,
                    ),
                    key: input(
                        "",
                        i18n::t(
                            locale,
                            "只保存在这台电脑（本地回环服务可留空）",
                            "Stored locally only (leave blank for loopback)",
                        ),
                        true,
                        w,
                        cx,
                    ),
                    enabled: p.is_none_or(|p| p.enabled),
                    unbind: false,
                    allow_local_http: p.is_some_and(|p| p.allow_local_http),
                    id,
                });
                self.ai.editing_revision = version;
                self.scroll.set_offset(Point::default());
            }
            EditModel(id) => {
                if !matches!(self.route, Route::Settings(_)) {
                    let Some((p, _)) = self.book().find(&id) else {
                        return;
                    };
                    self.ai.provider = p.id.clone();
                    self.ai_action(Tab(AiTab::Models), w, cx);
                }
                let locale = self.locale;
                let Some(p) = self.supplier() else { return };
                let draft = p
                    .models
                    .iter()
                    .find(|m| m.id == id)
                    .cloned()
                    .unwrap_or_else(|| AiModel {
                        id: String::new(),
                        name: String::new(),
                        model: String::new(),
                        context: 128000,
                        output: 8192,
                        wire: "compatible".into(),
                        levels: vec!["off".into()],
                        enabled: true,
                        tools: true,
                    });
                self.ai.editor = Some(Editor::Model {
                    pid: p.id.clone(),
                    name: input(
                        &draft.name,
                        i18n::t(
                            locale,
                            "显示名称（留空使用 ID）",
                            "Display name (defaults to ID)",
                        ),
                        false,
                        w,
                        cx,
                    ),
                    model: input(
                        &draft.model,
                        i18n::t(locale, "供应商提供的完整模型 ID", "Full provider model ID"),
                        false,
                        w,
                        cx,
                    ),
                    context: input(
                        &draft.context.to_string(),
                        i18n::t(locale, "上下文", "Context"),
                        false,
                        w,
                        cx,
                    ),
                    output: input(
                        &draft.output.to_string(),
                        i18n::t(locale, "最大输出", "Max output"),
                        false,
                        w,
                        cx,
                    ),
                    draft,
                });
                self.ai.editing_revision = version;
                self.scroll.set_offset(Point::default());
            }
            Toggle(key) => match &mut self.ai.editor {
                Some(Editor::Model { draft, .. }) if key == "tools" => draft.tools = !draft.tools,
                Some(Editor::Model { draft, .. }) => draft.enabled = !draft.enabled,
                Some(Editor::Provider { unbind, .. }) if key == "unbind" => *unbind = !*unbind,
                Some(Editor::Provider {
                    allow_local_http, ..
                }) if key == "allow_local_http" => *allow_local_http = !*allow_local_http,
                Some(Editor::Provider { enabled, .. }) => *enabled = !*enabled,
                _ => {}
            },
            LocalPreset(kind) => {
                let locale = self.locale;
                if let Some(Editor::Provider {
                    name,
                    url,
                    allow_local_http,
                    ..
                }) = &mut self.ai.editor
                {
                    let (preset_name, preset_url) = match kind {
                        "ollama" => (
                            i18n::t(locale, "Ollama (本地)", "Ollama (Local)"),
                            "http://127.0.0.1:11434/v1",
                        ),
                        "lmstudio" => (
                            i18n::t(locale, "LM Studio (本地)", "LM Studio (Local)"),
                            "http://127.0.0.1:1234/v1",
                        ),
                        "omlx" => (
                            i18n::t(locale, "oMLX (本地)", "oMLX (Local)"),
                            "http://127.0.0.1:8000/v1",
                        ),
                        _ => return,
                    };
                    name.update(cx, |i, cx| i.set_value(preset_name.to_owned(), w, cx));
                    url.update(cx, |i, cx| i.set_value(preset_url.to_owned(), w, cx));
                    *allow_local_http = true;
                }
            }
            Wire(wire) => {
                if let Some(Editor::Model { draft, .. }) = &mut self.ai.editor {
                    draft.wire = wire.into();
                    draft.levels = wire_levels(wire).iter().map(|s| s.to_string()).collect();
                }
            }
            Allowed(level) => {
                if let Some(Editor::Model { draft, .. }) = &mut self.ai.editor {
                    if draft.levels.iter().any(|s| s == level) {
                        if draft.levels.len() > 1 {
                            draft.levels.retain(|v| v != level);
                        }
                    } else {
                        draft.levels.push(level.into());
                    }
                    draft
                        .levels
                        .sort_by_key(|v| wire_levels(&draft.wire).iter().position(|s| s == v));
                }
            }
            Save => self.save_ai(cx),
            Test(_) | Background(_) => {
                let background = matches!(action, Background(_));
                let mid = match action {
                    Test(i) | Background(i) => i,
                    _ => unreachable!(),
                };
                self.ai.editor = Some(Editor::Confirm { mid, background });
                self.ai.editing_revision = version;
                self.scroll.set_offset(Point::default());
            }
            Apply => {
                if let Some(Editor::Confirm { mid, background }) = &self.ai.editor {
                    let version = &self.ai.editing_revision;
                    if *background {
                        self.change(
                            "select_default",
                            json!({"mid":mid,"version":version,"background":true}),
                        );
                    } else {
                        self.change(
                            "test_connection",
                            json!({"mid":mid,"version":version,"confirmed":true}),
                        );
                        self.notice =
                            Some(self.t("正在测试此连接…", "Testing this connection…").into());
                    }
                }
            }
            Rule(rule) => {
                let b = self.book();
                let mut args = json!({"version":version,"cloud":b.cloud,"web":b.web,"notes":b.notes,"calc":b.calc});
                args[rule] = json!(args[rule] != true);
                self.change("save_rules", args);
            }
        }
    }

    fn save_ai(&mut self, cx: &Context<Self>) {
        let read = |field: &Entity<InputState>| field.read(cx).value().trim().to_string();
        let version = &self.ai.editing_revision;
        match &self.ai.editor {
            Some(Editor::Provider {
                id,
                name,
                url,
                key,
                enabled,
                unbind,
                allow_local_http,
            }) => {
                if read(name).is_empty() || read(url).is_empty() {
                    self.notice = Some(
                        self.t(
                            "请填写供应商名称和接口地址。",
                            "Enter both provider name and base URL.",
                        )
                        .into(),
                    );
                    return;
                }
                self.change(
                    "save_provider",
                    json!({"version":version,"pid":id,"name":read(name),"url":read(url),
                    "key":read(key),"enabled":enabled,"unbind":unbind,"allow_local_http":allow_local_http}),
                );
            }
            Some(Editor::Model {
                pid,
                draft,
                name,
                model,
                context,
                output,
            }) => {
                let mut item = draft.clone();
                item.model = read(model);
                item.name = read(name);
                if item.name.is_empty() {
                    item.name = item.model.chars().take(80).collect();
                }
                item.context = read(context).parse().unwrap_or_default();
                item.output = read(output).parse().unwrap_or_default();
                if item.model.is_empty() || item.model.chars().count() > 256 {
                    self.notice = Some(
                        self.t(
                            "请填写完整的模型 ID，最多 256 个字符。",
                            "Enter a valid model ID (up to 256 characters).",
                        )
                        .into(),
                    );
                    return;
                }
                if !(2048..=16777216).contains(&item.context)
                    || item.output == 0
                    || item.output > item.context - 1024
                {
                    self.notice = Some(
                        self.t(
                            "容量无效。上下文至少 2048，预留最大输出后需保留 1024 个输入 Token。",
                            "Invalid token limits. Context must be at least 2048 with 1024 input tokens reserved after max output.",
                        )
                        .into(),
                    );
                    return;
                }
                let mut spec = json!(item);
                let mid = spec
                    .as_object_mut()
                    .and_then(|obj| obj.remove("id"))
                    .unwrap_or_else(|| json!(""));
                self.change(
                    "save_model",
                    json!({"version":version,"pid":pid,"mid":mid,"spec":spec}),
                );
            }
            _ => {}
        }
    }
}
