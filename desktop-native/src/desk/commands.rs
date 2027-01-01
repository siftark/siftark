use super::*;

impl Desk {
    pub(super) fn submit(&mut self, confirmed: bool, window: &mut Window, cx: &mut Context<Self>) {
        let question = self.composer.read(cx).value().trim().to_owned();
        if question.is_empty()
            || self.busy()
            || (matches!(self.route, Route::Beside(..))
                && matches!(self.pending.get(&self.current), Some(Pending::Load)))
        {
            return;
        }
        if let Some(lines) = Self::multiple_links(&question) {
            self.stage_batch(lines, window, cx);
            return;
        }
        if self.composer_link(cx) {
            self.stage_link(question, false, window, cx);
            return;
        }
        if self.sample {
            let topic = self.route.topic().map(str::to_owned);
            self.composer
                .update(cx, |input, cx| input.set_value("", window, cx));
            self.go(
                Route::Search(question, topic, None, SearchMode::Keyword),
                window,
                cx,
            );
            return;
        }
        let restart = matches!(&self.route, Route::Restart { .. });
        let (session, capture, topic) = match self.ask_scope() {
            Some(AskScope::Capture { rid, capture }) => {
                let Some(a) = self.active_article().filter(|a| a.id == rid) else {
                    self.notice = Some("此收藏还没有可提问的版本。".into());
                    return;
                };
                if a.chat
                    .as_ref()
                    .is_some_and(|c| c.full || c.active.as_ref().is_some_and(Run::busy))
                {
                    return;
                }
                (a.chat.as_ref().map(|c| c.id.clone()), Some(capture), None)
            }
            Some(AskScope::Session(id)) => {
                if self
                    .current_chat()
                    .is_some_and(|c| c.full || c.active.as_ref().is_some_and(Run::busy))
                {
                    return;
                }
                (Some(id), None, None)
            }
            Some(AskScope::Topic(t)) => (None, None, Some(t)),
            Some(AskScope::Library) => (None, None, None),
            None => {
                if matches!(self.page, Page::Shelf(_)) && self.draft_key.starts_with("article/") {
                    self.notice =
                        Some("当前问题已绑定原文章范围，请等待加载完成或切回列表范围。".into());
                }
                return;
            }
        };
        let (local_only, selection) =
            ask_local_only_and_selection(self.chat_ready(), || self.selection(confirmed));
        let focus = self
            .active_article()
            .and_then(|a| {
                a.capture.as_ref().map(|cid| {
                    json!({
                        "resource_id": a.id,
                        "capture_id": cid,
                        "source": "reader"
                    })
                })
            })
            .or_else(|| self.last_focus.clone());
        let snapshot = || {
            json!({
                "question":question, "selection":self.selection(false), "session":session,
                "web":self.web, "capture":capture, "topic":topic, "restart":restart,
            })
        };
        if !local_only && selection.is_some() && self.should_confirm() && !confirmed {
            self.ai.confirm = Some(snapshot());
            self.ai.menu = Some(AiMenu::Confirm);
            return;
        }
        if confirmed && (local_only || self.ai.confirm.as_ref() != Some(&snapshot())) {
            self.ai.menu = None;
            self.notice = Some("问题或配置已变化，请重新确认。".into());
            return;
        }
        self.ai.menu = None;
        self.ai.confirm = None;
        let nonce = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap_or_default()
            .as_nanos();
        self.notice = None;
        let request_id = format!("native-{}-{nonce}", std::process::id());
        self.request(
            "ask",
            build_ask_payload(
                session,
                restart,
                capture,
                topic,
                selection,
                local_only,
                focus,
                &question,
                self.web,
                &request_id,
            ),
            Pending::Ask(self.epoch, self.draft_key.clone(), question),
        );
    }

    pub(super) fn change(&mut self, op: &'static str, args: Value) {
        if !self.busy() || op == "cancel" {
            self.notice = None;
            self.request(op, args, Pending::Change(op, self.epoch));
        }
    }

    pub fn act(&mut self, a: Act, window: &mut Window, cx: &mut Context<Self>) {
        match a {
            Act::SetLimits(value) => {
                if !self.busy() {
                    self.limit_edits = value;
                    self.notice = None;
                }
            }
            Act::Go(Route::Batch) if self.route == Route::Capture => {
                if let Some(lines) = Self::multiple_links(&self.address.read(cx).value())
                    && self.file.is_none()
                    && self.purpose.read(cx).value().trim().is_empty()
                    && !self.busy()
                    && !self.collecting()
                    && self.collect.lines.read(cx).value().trim().is_empty()
                {
                    self.address.update(cx, |i, cx| i.set_value("", window, cx));
                    self.collect
                        .lines
                        .update(cx, |i, cx| i.set_value(lines, window, cx));
                    self.go(Route::Batch, window, cx);
                    self.collect_action(Collect::Plan, window, cx);
                } else {
                    self.go(Route::Batch, window, cx)
                }
            }
            Act::Go(route) => self.go(route, window, cx),
            Act::Back if self.ai.editor.is_some() || self.ai.menu.is_some() => {
                self.ai_action(AiAction::Close, window, cx)
            }
            Act::Back => {
                if self.panel.is_some() {
                    self.panel = None
                } else if let Some((route, offset)) = self.past.pop() {
                    self.future.push((self.route.clone(), self.scroll.offset()));
                    self.show(route, window, cx);
                    self.resume_scroll = Some(offset);
                }
            }
            Act::Forward => {
                if let Some((route, offset)) = self.future.pop() {
                    self.past.push((self.route.clone(), self.scroll.offset()));
                    self.show(route, window, cx);
                    self.resume_scroll = Some(offset);
                }
            }
            Act::Reload if matches!(self.route, Route::Updates(_)) => {
                self.collect_action(Collect::SyncGroup(false), window, cx)
            }
            Act::Reload if matches!(&self.route, Route::Inbox(Some(_))) => {
                self.collect_action(Collect::Refresh, window, cx)
            }
            Act::Reload => {
                self.notice = None;
                self.refresh_nav();
                self.load();
                if matches!(self.page, Page::Shelf(_)) && self.split_selected.is_some() {
                    self.reload_split_article();
                }
            }
            Act::Search => {
                if matches!(self.route, Route::Search(..) | Route::Notebook(..)) {
                    self.search.update(cx, |i, cx| i.focus(window, cx));
                } else {
                    self.go(
                        Route::Search(
                            String::new(),
                            self.route.topic().map(str::to_owned),
                            None,
                            SearchMode::Keyword,
                        ),
                        window,
                        cx,
                    );
                }
            }
            Act::ToggleSide => self.sidebar = !self.sidebar,
            Act::Theme | Act::SetTheme(_) => {
                let scheme = match a {
                    Act::SetTheme(choice) => choice,
                    _ if cx.theme().is_dark() => ColorScheme::Light,
                    _ => ColorScheme::Dark,
                };
                self.request("set_theme", json!({"theme":scheme}), Pending::Theme(scheme));
            }
            Act::Locate(target) => {
                if self.split_viewport
                    && matches!(self.page, Page::Shelf(_))
                    && self
                        .split_selected
                        .as_ref()
                        .is_some_and(|sel| sel.id == target.id)
                {
                    let switching_capture = self
                        .active_article()
                        .is_some_and(|a| target.capture.is_some() && a.capture != target.capture);
                    if switching_capture {
                        self.reset_note_for_target(window, cx);
                        self.epoch += 1;
                        self.notice = None;
                        self.split_pinned_version = true;
                        self.ask_list_scope = false;
                        let key = Self::article_scope(
                            &target.id,
                            target.capture.as_deref().unwrap_or(""),
                        );
                        self.ai.reset_turn();
                        self.set_draft_scope(key, window, cx);
                    }
                    if target.doc.is_some() {
                        self.original = true;
                        self.parallel = false;
                    }
                    self.split_tab = SplitTab::Reader;
                    self.load_split_article(target, None, false);
                } else {
                    let route = self.reader_route(target, None);
                    self.go(route, window, cx)
                }
            }
            Act::SelectCard(target) => self.select_card(target, window, cx),
            Act::SplitTab(tab) => {
                if !matches!(self.page, Page::Shelf(_)) {
                    return;
                }
                match tab {
                    SplitTab::Reader => {
                        self.split_tab = SplitTab::Reader;
                    }
                    SplitTab::Vault(kind) => {
                        let same = matches!(&self.split_tab, SplitTab::Vault(cur) if cur == &kind)
                            && matches!(self.split_vault, SplitVault::Ready(_));
                        if !same {
                            self.load_split_vault(kind, None);
                        }
                    }
                }
            }
            Act::SplitVaultNext(cursor) => {
                if let SplitTab::Vault(kind) = self.split_tab.clone() {
                    self.load_split_vault(kind, Some(cursor));
                }
            }
            Act::ToggleAskScope => {
                self.ask_list_scope = !self.ask_list_scope;
                self.ai.reset_turn();
                let key = if !self.ask_list_scope
                    && let Some(a) = self.active_article()
                    && let Some(cid) = &a.capture
                {
                    Self::article_scope(&a.id, cid)
                } else {
                    format!("topic/{}", self.route.topic().unwrap_or(""))
                };
                self.set_draft_scope(key, window, cx);
            }
            Act::OpenExport(single) => {
                self.export_target = if single {
                    self.active_article()
                        .and_then(|a| a.capture.clone())
                        .map(ExportTarget::Capture)
                } else {
                    self.route
                        .topic()
                        .map(|t| ExportTarget::Topic(t.to_owned()))
                };
                self.panel = if self.export_target.is_some() {
                    Some(Panel::Export)
                } else {
                    self.notice = Some("当前没有可导出的版本或专题。".into());
                    None
                };
            }
            Act::Companion(session) => self.open_companion(session, window, cx),
            Act::CloseCompanion => self.close_companion(window, cx),
            Act::AskPassage(id) => self.ask_passage(&id, window, cx),
            Act::OpenHit(target, panel, note) => {
                self.go(Route::Read(target, None), window, cx);
                self.hit_note = note;
                self.panel = Some(panel);
            }
            Act::OpenPanel(kind) => {
                if kind == Panel::Details
                    && self.panel != Some(kind)
                    && let Some((id, title)) = self
                        .active_article()
                        .map(|a| (a.id.clone(), a.title.clone()))
                {
                    self.title_input
                        .update(cx, |i, cx| i.set_value(title, window, cx));
                    self.tag_input
                        .update(cx, |i, cx| i.set_value("", window, cx));
                    self.details_for = Some(id);
                }
                if kind == Panel::Export {
                    self.export_target = self
                        .active_article()
                        .and_then(|a| a.capture.clone())
                        .map(ExportTarget::Capture)
                        .or_else(|| {
                            self.route
                                .topic()
                                .map(|t| ExportTarget::Topic(t.to_owned()))
                        });
                }
                self.panel = if self.panel == Some(kind) {
                    self.details_for = None;
                    None
                } else {
                    Some(kind)
                };
            }
            Act::ClosePanel => {
                self.panel = None;
                self.details_for = None;
            }
            Act::NewTopic => {
                self.panel = Some(Panel::Topics);
                self.new_topic.update(cx, |i, cx| i.focus(window, cx));
            }
            Act::Command(op, args) => self.change(op, args),
            Act::RevealQuote => self.revealed = !self.revealed,
            Act::ToggleHint => self.review_hint = !self.review_hint,
            Act::AskReview => self.ask_review(window, cx),
            Act::Pair(note) => self.choose_passage(note, window, cx),
            Act::SaveReflection => self.save_reflection(cx),
            Act::StartReading(t) => self.start_reading(t, window, cx),
            Act::ReadThrough => self.read_through(window, cx),
            Act::Submit => self.submit(false, window, cx),
            Act::Escape if self.ai.menu.is_some() || self.ai.editor.is_some() => {
                self.ai_action(AiAction::Close, window, cx)
            }
            Act::Ai(action) => self.ai_action(action, window, cx),
            Act::Edit(text) => self.fill_question(text, window, cx),
            Act::Pick => self.pick_file(cx),
            Act::ImportSource(url) => self.stage_link(url, true, window, cx),
            Act::ClearFile => self.file = None,
            Act::Intent(intent) => self.intent = intent,
            Act::Capture => self.save_clip(cx),
            Act::Collect(a) => self.collect_action(a, window, cx),
            Act::AddTopic(topic) => {
                let rid = self.active_article().map(|a| a.id.clone());
                self.change("topic",json!({"rid":rid,"topic":topic,"title":self.new_topic.read(cx).value().to_string()}));
            }
            Act::SaveNote => {
                if let Some(a) = self.active_article() {
                    let (rid, capture) = (a.id.clone(), a.capture.clone());
                    self.change(
                        "annotate",
                        json!({"rid":rid,"capture":capture,"doc":self.note_at,
                    "text":self.note.read(cx).value().to_string()}),
                    );
                }
            }
            Act::NoteAt(doc) => {
                if self.busy() {
                    return;
                }
                self.select_note(doc, window, cx);
                self.panel = Some(Panel::Notes);
                self.note.update(cx, |i, cx| i.focus(window, cx));
            }
            Act::Metadata(field) => {
                if let Some(rid) = self.active_article().map(|a| a.id.clone()) {
                    let input = if field == "title" {
                        &self.title_input
                    } else {
                        &self.tag_input
                    };
                    self.change(
                        "organize_article",
                        json!({"rid":rid,"field":field,"text":input.read(cx).value().to_string()}),
                    );
                }
            }
            Act::Export => {
                let (capture, topic) = match &self.export_target {
                    Some(ExportTarget::Capture(cid)) => (Some(cid.clone()), None),
                    Some(ExportTarget::Topic(tid)) => (None, Some(tid.clone())),
                    None => {
                        self.notice = Some("导出目标已失效，请重新打开导出面板。".into());
                        return;
                    }
                };
                self.change("export", json!({"capture":capture,"topic":topic}));
            }
            Act::ShowConnection => self.show_connection = !self.show_connection,
            Act::OpenVault => {
                if let Some(v) = self.active_vault()
                    && !self.sample
                    && self.nav.features.vault_enabled
                    && let Some(url) = &v.workbench
                    && is_allowed_vault_url(
                        url,
                        self.nav.features.vault_workbench_prefix.as_deref(),
                    )
                {
                    cx.open_url(url);
                }
            }
            Act::OpenPost => {
                if let Some(a) = self.active_article()
                    && a.action == "retry_public_post"
                    && !self.sample
                    && a.url.starts_with("https://x.com/")
                {
                    cx.open_url(&a.url);
                }
            }
            Act::OpenExternal(url) => {
                if !self.sample
                    && is_allowed_external_url(&url, &self.nav.features.external_url_prefixes)
                {
                    cx.open_url(&url);
                }
            }
            Act::PlayInline(start_secs) => {
                if self.sample {
                    return;
                }
                let target = self.active_article().and_then(|a| {
                    a.playback
                        .clone()
                        .map(|pb| (a.id.clone(), a.capture.clone(), pb))
                });
                if let Some((id, capture, pb)) = target {
                    let mut player = self.player.borrow_mut();
                    player.set_embed_rules(self.nav.features.embed_rules.clone());
                    if player.start(id, capture, &pb, start_secs, self.sample) {
                        if start_secs.is_some() {
                            let handle =
                                if self.split_viewport && matches!(self.page, Page::Shelf(_)) {
                                    &self.detail_scroll
                                } else {
                                    &self.scroll
                                };
                            handle.set_offset(point(px(0.), px(0.)));
                        }
                    } else if start_secs.is_some() {
                        self.notice = Some("当前视频暂不支持应用内播放。".into());
                    }
                }
            }
            Act::StopInline => {
                self.player.borrow_mut().stop();
            }
            Act::RevealExtension => {
                if let Page::Browser(inbox) = &self.page
                    && let Some(path) = &inbox.extension
                    && !self.sample
                {
                    cx.reveal_path(path);
                }
            }
            Act::Reveal => {
                if let Some(path) = &self.exported {
                    cx.reveal_path(path)
                }
            }
            Act::OpenSampleVault => {
                if !self.sample && !self.busy() {
                    self.notice = Some("正在准备内置示例库…".into());
                    self.request("open_sample_vault", json!({}), Pending::OpenSampleVault);
                }
            }
            Act::ExitSampleVault => {
                if self.in_session_sample {
                    self.in_session_sample = false;
                    self.reconnect_bridge(false, None, window, cx);
                    self.notice = Some("已切换回你的资料库。".into());
                }
            }
            Act::ChooseLibraryRoot => {
                if self.busy() {
                    return;
                }
                let result = cx.prompt_for_paths(PathPromptOptions {
                    files: false,
                    directories: true,
                    multiple: false,
                    prompt: Some("选择资料库目录".into()),
                });
                let epoch = self.epoch;
                cx.spawn(async move |this, cx| {
                    let choice = result.await;
                    let _ = this.update(cx, |s, cx| {
                        if s.epoch != epoch || s.busy() {
                            return;
                        }
                        match choice {
                            Ok(Ok(Some(mut paths))) => {
                                if let Some(dir) = paths.pop() {
                                    let path_str = dir.to_string_lossy().into_owned();
                                    s.request(
                                        "set_library_root",
                                        json!({"path": path_str}),
                                        Pending::SetLibraryRoot(dir),
                                    );
                                }
                            }
                            Ok(Ok(None)) => {}
                            _ => s.notice = Some("目录选择器暂时不可用。".into()),
                        }
                        cx.notify();
                    });
                })
                .detach();
            }
            Act::OpenMcpSetup => {
                self.ai_action(AiAction::Tab(AiTab::General), window, cx);
            }
            Act::SelectMcpClient(id) => {
                self.mcp_client = id;
            }
            Act::DownloadEmbeddings => {
                if !self.sample && !self.downloading_embeddings {
                    self.downloading_embeddings = true;
                    self.notice = Some("正在下载本地语义模型，请稍候…".into());
                    self.request(
                        "download_embeddings",
                        json!({}),
                        Pending::DownloadEmbeddings,
                    );
                }
            }
            Act::Preview(image) => {
                self.preview = image;
                self.focus.focus(window, cx);
            }
            Act::Unplaced => self.unplaced = !self.unplaced,
            Act::Escape if self.preview.is_some() => self.preview = None,
            Act::Escape => {
                if self.notice.is_some() {
                    self.notice = None;
                } else if self.panel.is_some()
                    || matches!(
                        self.route,
                        Route::Capture
                            | Route::Batch
                            | Route::Inbox(Some(_))
                            | Route::Updates(_)
                            | Route::Search(..)
                            | Route::History(..)
                    )
                {
                    self.act(Act::Back, window, cx);
                } else if self.player.borrow().is_active() {
                    self.player.borrow_mut().stop();
                } else {
                    self.focus.focus(window, cx);
                }
            }
            Act::Copy(text) => {
                cx.write_to_clipboard(ClipboardItem::new_string(text));
                self.notice = Some("已复制".into());
            }
            Act::ToggleLanguage => {
                self.original = !self.original;
                self.parallel = false;
            }
            Act::ParallelText => {
                self.parallel = !self.parallel;
                self.original = true;
            }
            Act::ToggleSummary => self.expanded = !self.expanded,
            Act::ShowSteps => self.steps = !self.steps,
            Act::Dismiss => self.notice = None,
        }
        cx.notify()
    }
}

const BUILTIN_EXTERNAL_PREFIXES: &[&str] = &[
    "https://www.youtube.com/watch?v=",
    "https://github.com/",
    "https://x.com/",
];

pub(crate) fn is_valid_https_prefix(prefix: &str) -> bool {
    let Some(rest) = prefix.strip_prefix("https://") else {
        return false;
    };
    if rest.is_empty()
        || prefix.chars().any(|c| c.is_whitespace() || c.is_control())
        || prefix.contains('@')
        || prefix.contains('\\')
        || prefix.contains("..")
    {
        return false;
    }
    let Some((host, _)) = rest.split_once('/') else {
        return false;
    };
    !host.is_empty() && host.contains('.') && !host.starts_with('.') && !host.ends_with('.')
}

pub(crate) fn is_allowed_external_url(url: &str, extra_prefixes: &[String]) -> bool {
    if url.chars().any(|c| c.is_whitespace() || c.is_control())
        || url.contains('@')
        || url.contains('\\')
        || url.contains("..")
    {
        return false;
    }
    BUILTIN_EXTERNAL_PREFIXES
        .iter()
        .any(|prefix| url.starts_with(prefix))
        || extra_prefixes
            .iter()
            .any(|prefix| is_valid_https_prefix(prefix) && url.starts_with(prefix.as_str()))
}

pub(crate) fn is_allowed_vault_url(url: &str, prefix: Option<&str>) -> bool {
    let Some(prefix) = prefix.map(str::trim).filter(|p| !p.is_empty()) else {
        return false;
    };
    if !prefix.starts_with("file:///")
        || prefix.contains("..")
        || prefix
            .chars()
            .any(|c| c.is_whitespace() || c.is_control() || c == '\\')
    {
        return false;
    }
    url.starts_with(prefix)
        && !url.contains("..")
        && !url
            .chars()
            .any(|c| c.is_whitespace() || c.is_control() || c == '\\')
}

fn ask_local_only_and_selection(
    chat_ready: bool,
    build_selection: impl FnOnce() -> Option<Value>,
) -> (bool, Option<Value>) {
    if chat_ready {
        (false, build_selection())
    } else {
        (true, None)
    }
}

#[allow(clippy::too_many_arguments)]
fn build_ask_payload(
    session: Option<String>,
    restart: bool,
    capture: Option<String>,
    topic: Option<String>,
    selection: Option<Value>,
    local_only: bool,
    focus: Option<Value>,
    question: &str,
    web: bool,
    request_id: &str,
) -> Value {
    json!({
        "session": session,
        "restart": restart,
        "capture": capture,
        "topic": topic,
        "selection": selection,
        "local_only": local_only,
        "focus": focus,
        "question": question,
        "web": web,
        "request_id": request_id,
    })
}

#[cfg(test)]
mod tests {
    use super::{
        ask_local_only_and_selection, build_ask_payload, is_allowed_external_url,
        is_allowed_vault_url,
    };
    use serde_json::json;

    #[test]
    fn external_and_vault_allowlists_honor_builtin_and_plugin_prefixes() {
        assert!(is_allowed_external_url(
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            &[]
        ));
        assert!(is_allowed_external_url(
            "https://github.com/siftark/siftark",
            &[]
        ));
        assert!(is_allowed_external_url(
            "https://x.com/siftark/status/123",
            &[]
        ));
        assert!(!is_allowed_external_url("https://example.org/p/1", &[]));
        assert!(!is_allowed_external_url("http://github.com/siftark", &[]));

        let extras = vec![
            "https://preprints.example.org/".to_owned(),
            "http://insecure.example.org/".to_owned(),
            "https://bad@host.example.org/".to_owned(),
        ];
        assert!(is_allowed_external_url(
            "https://preprints.example.org/p/42",
            &extras
        ));
        assert!(!is_allowed_external_url(
            "http://insecure.example.org/p/42",
            &extras
        ));
        assert!(!is_allowed_external_url(
            "https://preprints.example.org/../etc/passwd",
            &extras
        ));

        assert!(!is_allowed_vault_url(
            "file:///tmp/vault/index.html#item=1",
            None
        ));
        assert!(is_allowed_vault_url(
            "file:///tmp/vault/index.html#item=1",
            Some("file:///tmp/vault/index.html#item=")
        ));
        assert!(!is_allowed_vault_url(
            "file:///tmp/vault/index.html#item=1",
            Some("https://evil.example/")
        ));
        assert!(!is_allowed_vault_url(
            "file:///tmp/vault/../secret",
            Some("file:///tmp/vault/")
        ));
    }

    #[test]
    fn r40_b01_unready_chat_sets_local_only_and_clears_selection() {
        let (local_only, selection) =
            ask_local_only_and_selection(false, || Some(json!({"model": "stale-model"})));
        assert!(local_only);
        assert!(selection.is_none());
        let payload = build_ask_payload(
            Some("sess-1".into()),
            false,
            Some("cap-1".into()),
            None,
            selection,
            local_only,
            None,
            "这篇文章整理好了吗？",
            false,
            "native-test-0001",
        );
        assert_eq!(payload["local_only"], json!(true));
        assert!(payload["selection"].is_null());

        let (ready_local_only, ready_sel) =
            ask_local_only_and_selection(true, || Some(json!({"model": "original"})));
        assert!(!ready_local_only);
        assert_eq!(ready_sel, Some(json!({"model": "original"})));
    }
}
