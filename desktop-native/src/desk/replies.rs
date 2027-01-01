use super::*;

fn should_clear_translation_notice(
    notice: Option<&str>,
    translation: Option<&Translation>,
) -> bool {
    !matches!(translation, Some(Translation::Queued))
        && matches!(
            notice,
            Some("已安排全文翻译，可以继续阅读原文。" | "正在翻译，完成后会自动更新。")
        )
}

impl Desk {
    fn apply_appearance(&self, window: &mut Window, cx: &mut Context<Self>) {
        let mode = match self.nav.theme {
            ColorScheme::System => ThemeMode::from(window.appearance()),
            ColorScheme::Dark => ThemeMode::Dark,
            ColorScheme::Light => ThemeMode::Light,
        };
        if cx.theme().mode != mode {
            Theme::change(mode, Some(window), cx);
        }
    }

    pub(super) fn receive(&mut self, reply: Reply, window: &mut Window, cx: &mut Context<Self>) {
        if reply.id == 0 {
            if let Some(message) = reply.error {
                if let Some(meta) = reply.data.as_ref()
                    && meta["upgrade_required"].as_bool() == Some(true)
                    && let Some(root) = meta["library_root"].as_str().filter(|s| !s.is_empty())
                {
                    let from_v = meta["from_version"].as_u64().unwrap_or(0) as u32;
                    let to_v = meta["to_version"].as_u64().unwrap_or(0) as u32;
                    let sample = self.sample || meta["sample"].as_bool().unwrap_or(false);
                    let persist_config =
                        !sample && meta["persist_config"].as_bool().unwrap_or(false);
                    self.upgrade_target = Some(UpgradeTarget {
                        root: PathBuf::from(root),
                        from_version: from_v,
                        to_version: to_v,
                        persist_config,
                        sample,
                    });
                }
                let fatal_boot = matches!(self.page, Page::Loading)
                    && (message.contains("版本") || message.contains("独立"));
                if fatal_boot {
                    self.page = Page::Error(message);
                } else {
                    self.notice = Some(message);
                }
                cx.notify();
            }
            return;
        }
        let Some(purpose) = self.pending.remove(&reply.id) else {
            return;
        };
        if matches!(purpose, Pending::Load | Pending::PollCompanion) && reply.id != self.current {
            return;
        }
        if let Pending::SplitArticle { req_id, .. } = &purpose
            && *req_id != self.detail_req
        {
            return;
        }
        if let Pending::SplitVault { req_id, .. } = &purpose
            && *req_id != self.vault_req
        {
            return;
        }
        if let Pending::Deliver(delivery) = purpose {
            self.delivered(delivery, reply, window, cx);
            cx.notify();
            return;
        }
        if matches!(purpose, Pending::PollCompanion) {
            self.receive_companion(reply, cx);
            cx.notify();
            return;
        }
        if let Some(error) = reply.error {
            match purpose {
                Pending::Change(_, epoch) | Pending::ReadThrough(epoch, _)
                    if epoch != self.epoch => {}
                Pending::Load => self.page = Page::Error(error),
                Pending::SplitArticle { .. } => self.split_article = SplitDetail::Error(error),
                Pending::SplitVault { .. } => self.split_vault = SplitVault::Error(error),
                Pending::Ask(..)
                    if error.contains("尚未启用 AI") || error.contains("选择已配置的模型") =>
                {
                    let tab = if !self.book().cloud && !self.book().default.is_empty() {
                        AiTab::Rules
                    } else {
                        AiTab::Models
                    };
                    self.ai_action(AiAction::Tab(tab), window, cx);
                    self.notice = Some(error);
                }
                Pending::DownloadEmbeddings | Pending::ReindexEmbeddings => {
                    self.downloading_embeddings = false;
                    self.notice = Some(error);
                }
                Pending::OpenSampleVault => {
                    self.sample_partial_error =
                        error.contains("未完成") || error.contains("已有其他内容");
                    self.notice = Some(error);
                }
                Pending::BackupCreate | Pending::BackupVerify | Pending::BackupRestore => {
                    self.backup_status = Some(error.clone());
                    self.notice = Some(error);
                }
                Pending::TxEndpointSave => {
                    self.notice = Some(error);
                }
                Pending::CheckUpdates => {
                    // Background update probe degrades quietly if an older service does not implement it.
                }
                _ => self.notice = Some(error),
            }
            cx.notify();
            return;
        }
        let data = reply.data.unwrap_or_default();
        let invalid = "服务返回的数据格式不兼容。";
        match purpose {
            Pending::ReadThrough(epoch, next) => {
                self.refresh_nav();
                if self.epoch == epoch {
                    self.go(next, window, cx);
                    self.notice = Some("上一篇已标为已读。".into());
                }
            }
            Pending::Theme(choice) => {
                self.nav.theme = choice;
                self.apply_appearance(window, cx);
            }
            Pending::CheckUpdates => {
                if let Ok(check) = serde_json::from_value::<UpdateCheck>(data) {
                    let had_cursor = !self.update_cursor.is_empty();
                    if !check.cursor.is_empty() {
                        self.update_cursor = check.cursor;
                    }
                    let counts_changed = check.active_tasks_count != self.nav.active_tasks_count
                        || check.pending_actions_count != self.nav.pending_actions_count;
                    if had_cursor && check.changed {
                        self.silent_refresh_current();
                    } else if counts_changed {
                        self.nav.active_tasks_count = check.active_tasks_count;
                        self.refresh_nav();
                    }
                }
            }
            Pending::Nav => match serde_json::from_value::<Nav>(data) {
                Ok(nav) => {
                    let prev_pending = self.nav.pending_actions_count;
                    self.player
                        .borrow_mut()
                        .set_embed_rules(nav.features.embed_rules.clone());
                    if !nav.features.vault_enabled {
                        self.ai.x_vault = false;
                    }
                    let new_pending = nav.pending_actions_count;
                    self.nav = nav;
                    if !self.sample
                        && new_pending > prev_pending
                        && !matches!(self.route, Route::Activity(_))
                    {
                        self.notice = Some(format!(
                            "有 {new_pending} 项操作等待确认，点击左侧「整理进度」处理。"
                        ));
                    }
                    self.apply_appearance(window, cx);
                }
                Err(_) => self.notice = Some(invalid.into()),
            },
            Pending::OpenSampleVault => {
                if let Some(root) = data["root"].as_str().filter(|s| !s.is_empty()) {
                    let msg = data["message"]
                        .as_str()
                        .unwrap_or("已打开内置示例库，可随时返回你的资料库。")
                        .to_owned();
                    self.sample_partial_error = false;
                    self.in_session_sample = true;
                    self.reconnect_bridge(true, Some(PathBuf::from(root)), window, cx);
                    self.notice = Some(msg);
                } else {
                    self.notice = Some(invalid.into());
                }
            }
            Pending::SetLibraryRoot(chosen_dir) => {
                if data["upgrade_required"].as_bool() == Some(true) {
                    let target = data["library_root"]
                        .as_str()
                        .filter(|s| !s.is_empty())
                        .map(PathBuf::from)
                        .unwrap_or(chosen_dir);
                    let from_v = data["from_version"].as_u64().unwrap_or(0) as u32;
                    let to_v = data["to_version"].as_u64().unwrap_or(0) as u32;
                    let sample = data["sample"].as_bool().unwrap_or(false);
                    let persist_config =
                        !sample && data["persist_config"].as_bool().unwrap_or(true);
                    let msg = data["message"]
                        .as_str()
                        .unwrap_or("目标资料库需要备份并升级后再切换。")
                        .to_owned();
                    self.upgrade_target = Some(UpgradeTarget {
                        root: target,
                        from_version: from_v,
                        to_version: to_v,
                        persist_config,
                        sample,
                    });
                    self.page = Page::Error(msg);
                    return;
                }
                let target = data["library_root"]
                    .as_str()
                    .filter(|s| !s.is_empty())
                    .map(PathBuf::from)
                    .unwrap_or(chosen_dir);
                let msg = data["message"]
                    .as_str()
                    .unwrap_or("已切换资料库目录。")
                    .to_owned();
                self.in_session_sample = false;
                self.reconnect_bridge(false, Some(target), window, cx);
                self.notice = Some(msg);
            }
            Pending::McpConfig => {
                if let Ok(cfg) = serde_json::from_value::<McpConfig>(data) {
                    if !cfg.clients.iter().any(|c| c.id == self.mcp_client)
                        && let Some(first) = cfg.clients.first()
                    {
                        self.mcp_client = first.id.clone();
                    }
                    self.mcp_config = Some(cfg);
                } else {
                    self.notice = Some(invalid.into());
                }
            }
            Pending::EmbeddingStatus
            | Pending::EmbeddingPoll
            | Pending::DownloadEmbeddings
            | Pending::CancelEmbeddings
            | Pending::ReindexEmbeddings => {
                if let Ok(status) = serde_json::from_value::<EmbeddingStatus>(data) {
                    let was_active = self.downloading_embeddings;
                    self.downloading_embeddings = status.job.active;
                    if status.job.active {
                        self.schedule_embedding_poll(cx);
                    } else {
                        self.embedding_poll = None;
                        if (was_active
                            || matches!(
                                purpose,
                                Pending::DownloadEmbeddings
                                    | Pending::CancelEmbeddings
                                    | Pending::ReindexEmbeddings
                            ))
                            && !status.job.message.is_empty()
                        {
                            self.notice = Some(status.job.message.clone());
                        }
                    }
                    self.embedding_status = Some(status);
                } else {
                    self.downloading_embeddings = false;
                    self.notice = Some(invalid.into());
                }
            }
            Pending::TxSettings | Pending::TxSave | Pending::TxEndpointSave => {
                if let Ok(cfg) = serde_json::from_value::<TranscriptionSettings>(data) {
                    if matches!(purpose, Pending::TxSave) {
                        self.tx_dirty = false;
                        self.notice = Some(if cfg.enabled {
                            "自动本地转写设置已保存（仅对之后新增的视频生效）。".into()
                        } else {
                            "转写设置已保存，自动本地转写保持关闭。".into()
                        });
                    } else if matches!(purpose, Pending::TxEndpointSave) {
                        self.tx_dirty = false;
                        self.tx_key_input
                            .update(cx, |i, cx| i.set_value("", window, cx));
                        self.notice = Some("转写服务地址已保存。".into());
                    }
                    if !self.tx_dirty || !matches!(purpose, Pending::TxSettings) {
                        let ep = cfg.endpoint.clone();
                        self.tx_endpoint_input
                            .update(cx, |i, cx| i.set_value(ep, window, cx));
                        self.tx_settings = Some(cfg);
                    }
                } else {
                    self.notice = Some(invalid.into());
                }
            }
            Pending::SearchSettings | Pending::SearchSettingsSave => {
                if let Ok(cfg) = serde_json::from_value::<SearchSettings>(data) {
                    self.search_provider = cfg.provider.clone();
                    let s_url = cfg.searxng_url.clone();
                    self.search_url_input
                        .update(cx, |i, cx| i.set_value(s_url, window, cx));
                    if matches!(purpose, Pending::SearchSettingsSave) {
                        self.search_key_input
                            .update(cx, |i, cx| i.set_value("", window, cx));
                        self.notice = Some("搜索设置已保存。".into());
                    }
                    self.search_settings = Some(cfg);
                } else {
                    self.notice = Some(invalid.into());
                }
            }
            Pending::BackupCreate => {
                let msg = data["message"]
                    .as_str()
                    .unwrap_or("已完成本地备份。")
                    .to_owned();
                self.last_backup_dir = data["path"].as_str().map(PathBuf::from);
                self.backup_status = Some(msg.clone());
                self.notice = Some(msg);
            }
            Pending::BackupVerify => {
                let msg = data["message"]
                    .as_str()
                    .unwrap_or("备份校验完成。")
                    .to_owned();
                self.backup_status = Some(msg.clone());
                self.notice = Some(msg);
            }
            Pending::BackupRestore => {
                let msg = data["message"]
                    .as_str()
                    .unwrap_or("已恢复到新目录。")
                    .to_owned();
                self.backup_status = Some(msg.clone());
                self.notice = Some(msg);
            }
            Pending::TxProbe => {
                if let Ok(probe) = serde_json::from_value::<LocalAsrProbe>(data) {
                    self.tx_probe = Some(probe);
                } else {
                    self.notice = Some(invalid.into());
                }
            }
            Pending::PollCompanion | Pending::Deliver(_) => unreachable!(),
            Pending::SplitArticle { rid, capture, .. } => {
                if !matches!(self.page, Page::Shelf(_))
                    || !self.split_selected.as_ref().is_some_and(|t| {
                        t.id == rid && (t.capture.is_none() || t.capture == capture)
                    })
                {
                    return;
                }
                match serde_json::from_value::<Article>(data) {
                    Ok(article) => {
                        let key = Self::article_scope(
                            &article.id,
                            article.capture.as_deref().unwrap_or(""),
                        );
                        if self.panel == Some(Panel::Details)
                            && self.details_for.as_deref() != Some(article.id.as_str())
                        {
                            self.title_input
                                .update(cx, |i, cx| i.set_value(article.title.clone(), window, cx));
                            self.tag_input
                                .update(cx, |i, cx| i.set_value("", window, cx));
                            self.details_for = Some(article.id.clone());
                        }
                        let capture_changed = self
                            .split_selected
                            .as_ref()
                            .is_some_and(|sel| sel.capture != article.capture);
                        if capture_changed {
                            self.reset_note_for_target(window, cx);
                        }
                        if self.split_viewport && !self.ask_list_scope && article.capture.is_some()
                        {
                            self.set_draft_scope(key, window, cx);
                        }
                        if self.note_capture.is_none()
                            && let Some(cid) = &article.capture
                        {
                            self.note_capture = Some(cid.clone());
                            if self.note.read(cx).value().is_empty()
                                && self.note_at.is_none()
                                && let Some(draft) = self.note_drafts.remove(&(cid.clone(), None))
                            {
                                self.note.update(cx, |i, cx| i.set_value(draft, window, cx));
                            }
                        }
                        let again = matches!(article.status.as_str(), "working" | "waiting")
                            || (self.nav.ai_ready
                                && matches!(article.translation, Some(Translation::Queued)))
                            || article.stage_progress.as_ref().is_some_and(|sp| {
                                matches!(
                                    sp.status.as_str(),
                                    "working" | "waiting" | "running" | "queued"
                                )
                            })
                            || article
                                .transcription
                                .as_ref()
                                .and_then(|t| t.action.as_ref())
                                .is_some_and(|act| {
                                    matches!(act.state.as_str(), "confirmed" | "queued" | "running")
                                });
                        if should_clear_translation_notice(
                            self.notice.as_deref(),
                            article.translation.as_ref(),
                        ) {
                            self.notice = None;
                        }
                        self.record_article_focus(&article);
                        self.split_selected = Some(article.target(article.focus.clone()));
                        self.split_article = SplitDetail::Ready(Box::new(article));
                        if let Some(offset) = self.resume_detail_scroll.take() {
                            self.detail_scroll.set_offset(offset);
                        }
                        if again {
                            self.poll = Some(cx.spawn(async move |this, cx| {
                                cx.background_executor()
                                    .timer(Duration::from_millis(900))
                                    .await;
                                let _ = this.update(cx, |s, _| {
                                    if matches!(s.page, Page::Shelf(_)) {
                                        s.reload_split_article();
                                    }
                                });
                            }));
                        }
                    }
                    Err(_) => self.split_article = SplitDetail::Error(invalid.into()),
                }
            }
            Pending::SplitVault {
                rid, capture, kind, ..
            } => {
                if !matches!(self.page, Page::Shelf(_))
                    || self.split_tab != SplitTab::Vault(kind)
                    || !self.split_selected.as_ref().is_some_and(|t| {
                        t.id == rid && (t.capture.is_none() || t.capture == capture)
                    })
                {
                    return;
                }
                match serde_json::from_value::<VaultPage>(data) {
                    Ok(vault) => self.split_vault = SplitVault::Ready(vault),
                    Err(_) => self.split_vault = SplitVault::Error(invalid.into()),
                }
            }
            Pending::Load => {
                let old_article = match &self.page {
                    Page::Article(a) => a.capture.clone(),
                    _ => None,
                };
                // A failure can add a recovery row without adding a message.
                // Follow the turn only while the user is reading at the end.
                let (old_count, was_running, at_end) = match &self.page {
                    Page::Chat(c) => (
                        c.messages.len(),
                        c.active.as_ref().is_some_and(Run::busy),
                        self.scroll.max_offset().y + self.scroll.offset().y <= px(2.),
                    ),
                    _ => (0, false, true),
                };
                let page =
                    Page::parse(&self.route, data).unwrap_or_else(|_| Page::Error(invalid.into()));
                if old_article.is_some()
                    && !matches!(&page, Page::Article(a) if a.capture == old_article)
                {
                    self.store_note(cx);
                    self.note.update(cx, |i, cx| i.set_value("", window, cx));
                    self.note_at = None;
                }
                self.page = page;
                let mut again = false;
                let mut loaded_focus: Option<Value> = None;
                match &self.page {
                    Page::Chat(c) => {
                        let chat_running = c.active.as_ref().is_some_and(Run::busy);
                        again = Self::chat_needs_poll(c);
                        if self.resume_scroll.is_none()
                            && at_end
                            && (c.messages.len() > old_count || was_running && !chat_running)
                        {
                            self.scroll.scroll_to_bottom();
                        }
                    }
                    Page::Activity(items) => {
                        again = items.items.iter().any(|item| {
                            matches!(
                                item.status.as_str(),
                                "working" | "waiting" | "running" | "queued"
                            )
                        }) || items
                            .actions
                            .iter()
                            .any(|a| matches!(a.state.as_str(), "confirmed" | "queued" | "running"))
                    }
                    Page::Article(a) => {
                        loaded_focus = Self::article_focus_payload(a);
                        if should_clear_translation_notice(
                            self.notice.as_deref(),
                            a.translation.as_ref(),
                        ) {
                            self.notice = None;
                        }
                        again = matches!(a.status.as_str(), "working" | "waiting")
                            || (self.nav.ai_ready
                                && matches!(a.translation, Some(Translation::Queued)))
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
                                });
                    }
                    _ => {}
                }
                if let Some(focus) = loaded_focus {
                    self.last_focus = Some(focus);
                }
                if let Page::Article(a) = &self.page {
                    if a.chat.is_some()
                        && self.chat_scroll.max_offset().y + self.chat_scroll.offset().y <= px(2.)
                    {
                        self.chat_scroll.scroll_to_bottom();
                    }
                    let key = a
                        .chat
                        .as_ref()
                        .map(|c| format!("chat/{}", c.id))
                        .unwrap_or_else(|| {
                            Self::article_scope(&a.id, a.capture.as_deref().unwrap_or(""))
                        });
                    if self.draft_key != key {
                        if self.panel == Some(Panel::Details)
                            && self.details_for.as_deref() != Some(a.id.as_str())
                        {
                            self.title_input
                                .update(cx, |i, cx| i.set_value(a.title.clone(), window, cx));
                            self.tag_input
                                .update(cx, |i, cx| i.set_value("", window, cx));
                            self.details_for = Some(a.id.clone());
                        }
                        self.set_draft_scope(key, window, cx);
                        self.select_note(None, window, cx);
                    } else if self.note_capture.is_none() {
                        self.note_capture = a.capture.clone();
                    }
                }
                if let Page::Shelf(list) = &self.page {
                    if let Some(first) = list.items.first() {
                        let keep = self.split_selected.as_ref().and_then(|sel| {
                            list.items
                                .iter()
                                .find(|item| item.id == sel.id)
                                .map(|item| {
                                    if self.split_pinned_version && sel.capture.is_some() {
                                        (sel.clone(), false)
                                    } else {
                                        let advanced = sel.capture != item.capture;
                                        (
                                            Target {
                                                id: item.id.clone(),
                                                capture: item.capture.clone(),
                                                doc: if advanced { None } else { sel.doc.clone() },
                                            },
                                            advanced,
                                        )
                                    }
                                })
                        });
                        if let Some((target, advanced)) = keep {
                            if advanced {
                                self.reset_note_for_target(window, cx);
                                self.split_cursor = None;
                                self.split_tab = SplitTab::Reader;
                                self.split_vault = SplitVault::Idle;
                                self.vault_req = 0;
                                if self.split_viewport
                                    && !self.ask_list_scope
                                    && let Some(cid) = target.capture.as_deref()
                                {
                                    self.set_draft_scope(
                                        Self::article_scope(&target.id, cid),
                                        window,
                                        cx,
                                    );
                                }
                                self.load_split_article(target, None, false, false);
                            } else if matches!(
                                self.split_article,
                                SplitDetail::Idle | SplitDetail::Error(_)
                            ) {
                                let cursor = self.split_cursor.clone();
                                self.load_split_article(target, cursor, true, false);
                            }
                        } else {
                            let target = Target {
                                id: first.id.clone(),
                                capture: first.capture.clone(),
                                doc: None,
                            };
                            self.reset_note_for_target(window, cx);
                            self.ask_list_scope = false;
                            self.split_pinned_version = false;
                            self.split_tab = SplitTab::Reader;
                            self.split_vault = SplitVault::Idle;
                            self.vault_req = 0;
                            if self.split_viewport
                                && !self.ask_list_scope
                                && let Some(cid) = target.capture.as_deref()
                            {
                                self.set_draft_scope(
                                    Self::article_scope(&target.id, cid),
                                    window,
                                    cx,
                                );
                            }
                            self.load_split_article(target, None, false, false);
                        }
                    } else {
                        self.reset_note_for_target(window, cx);
                        self.clear_split();
                    }
                }
                if let Some(offset) = self.resume_scroll.take() {
                    self.scroll.set_offset(offset);
                }
                if !again
                    && matches!(&self.page, Page::Article(a) if a.chat.as_ref().is_some_and(Self::chat_needs_poll))
                {
                    self.poll_companion(cx);
                }
                let watch_browser = !self.sample && matches!(self.page, Page::Browser(_));
                if again || watch_browser {
                    self.poll = Some(cx.spawn(async move |this, cx| {
                        cx.background_executor()
                            .timer(if watch_browser {
                                Duration::from_secs(15)
                            } else {
                                Duration::from_millis(900)
                            })
                            .await;
                        let _ = this.update(cx, |s, _| s.load());
                    }));
                }
            }
            Pending::Ask(epoch, key, text) => {
                self.refresh_nav();
                self.ai.leave_draft(&key);
                if self.drafts.get(&key).is_some_and(|s| s.trim() == text) {
                    self.drafts.remove(&key);
                }
                if self.epoch == epoch && self.draft_key == key {
                    if self.composer.read(cx).value().trim() == text {
                        self.composer
                            .update(cx, |i, cx| i.set_value("", window, cx));
                    }
                    if let Some(id) = data["session_id"].as_str() {
                        if let Route::Beside(_, _, session) = &mut self.route {
                            *session = Some(id.to_owned());
                            self.web = false;
                            self.ai.reset_turn();
                            self.chat_scroll.scroll_to_bottom();
                            self.load();
                        } else {
                            self.go(Route::Chat(id.to_string()), window, cx);
                        }
                    } else {
                        self.notice = Some(invalid.into())
                    }
                } else {
                    self.notice = Some("问题已提交，可以从最近对话查看。".into());
                }
            }
            Pending::Capture(epoch) => {
                self.refresh_nav();
                self.address.update(cx, |i, cx| i.set_value("", window, cx));
                self.purpose.update(cx, |i, cx| i.set_value("", window, cx));
                if let Some(next_file) = self.drop_queue.first().cloned() {
                    self.drop_queue.remove(0);
                    self.file = Some(next_file);
                    let remaining = self.drop_queue.len();
                    let saved_msg = data["message"].as_str().unwrap_or("已保存。");
                    self.notice = Some(format!(
                        "{saved_msg} 已载入下一份文件（队列还剩 {remaining} 份）。"
                    ));
                    return;
                }
                self.file = None;
                self.intent = if self.sample { "site_entry" } else { "page" };
                if self.epoch == epoch
                    && let Some(id) = data["id"].as_str()
                {
                    if let Some(cid) = data["capture_id"].as_str() {
                        self.last_focus = Some(json!({
                            "resource_id": id,
                            "capture_id": cid,
                            "job_id": data["job_id"].as_str(),
                            "source": "recent_capture",
                        }));
                    }
                    self.go(Route::Read(Target::latest(id), None), window, cx);
                }
                self.notice = data["message"].as_str().map(str::to_owned);
            }
            Pending::Change(op, epoch) => {
                if self.epoch == epoch
                    && matches!(
                        op,
                        "save_provider"
                            | "save_model"
                            | "test_connection"
                            | "select_default"
                            | "save_rules"
                    )
                {
                    self.ai.editor = None;
                    if let Some(pid) = data["provider"].as_str() {
                        self.ai.provider = pid.into();
                    }
                }
                if op == "save_limits" {
                    self.limit_edits = None;
                }
                if op == "save_model_price" {
                    self.editing_price = None;
                    self.price_input
                        .update(cx, |i, cx| i.set_value("", window, cx));
                    self.price_output
                        .update(cx, |i, cx| i.set_value("", window, cx));
                    self.price_cache
                        .update(cx, |i, cx| i.set_value("", window, cx));
                }
                if op == "update_note" {
                    self.editing_note_id = None;
                    self.note_edit
                        .update(cx, |i, cx| i.set_value("", window, cx));
                }
                if op == "rename_topic" {
                    self.renaming_topic_id = None;
                    self.topic_rename_input
                        .update(cx, |i, cx| i.set_value("", window, cx));
                }
                if op == "delete_topic"
                    && let Some(deleted) = data["id"].as_str()
                    && self.route.topic() == Some(deleted)
                {
                    self.go(Route::home(), window, cx);
                }
                if op == "remove_resource"
                    && let Some(rid) = data["id"].as_str()
                {
                    let label = self
                        .active_article()
                        .filter(|a| a.id == rid)
                        .map(|a| a.title.clone())
                        .unwrap_or_else(|| "已移出收藏".into());
                    self.removed_resources.push((rid.to_owned(), label));
                    if self.removed_resources.len() > 8 {
                        self.removed_resources.remove(0);
                    }
                    if matches!(self.route, Route::Read(..)) {
                        self.go(Route::home(), window, cx);
                    }
                }
                if op == "restore_resource"
                    && let Some(rid) = data["id"].as_str()
                {
                    self.removed_resources.retain(|(id, _)| id != rid);
                }
                if matches!(op, "delete_provider" | "delete_model") {
                    self.ai.editor = None;
                }
                self.refresh_nav();
                if self.epoch == epoch {
                    if op == "export" {
                        self.exported = data["path"].as_str().map(PathBuf::from);
                    } else if op == "organize_article" {
                        self.tag_input
                            .update(cx, |i, cx| i.set_value("", window, cx));
                    } else if op == "annotate" {
                        self.note.update(cx, |i, cx| i.set_value("", window, cx));
                        let saved_doc = self.note_at.take();
                        if let Some(a) = self.active_article()
                            && let Some(cid) = &a.capture
                        {
                            self.note_drafts.remove(&(cid.clone(), saved_doc));
                        }
                        self.select_note(None, window, cx);
                    } else if op == "topic" {
                        self.new_topic
                            .update(cx, |i, cx| i.set_value("", window, cx));
                        if self.active_article().is_none()
                            && let Some(id) = data["id"].as_str()
                        {
                            self.go(
                                Route::Shelf(Filter::Topic(id.to_string()), None, 1),
                                window,
                                cx,
                            );
                        }
                    }
                    if matches!(op, "retry" | "retry_public_post" | "repair_images")
                        && let Some(id) = data["id"].as_str()
                    {
                        self.go(Route::Read(Target::latest(id), None), window, cx);
                    } else if op == "reparse_video"
                        && !matches!(self.route, Route::Activity(_))
                        && let Some(id) = data["id"].as_str()
                    {
                        if matches!(self.page, Page::Shelf(_)) {
                            self.split_pinned_version = false;
                            self.load_split_article(Target::latest(id), None, false, false);
                            self.load();
                        } else {
                            self.go(Route::Read(Target::latest(id), None), window, cx);
                        }
                    } else if op != "export" {
                        self.load();
                        if matches!(self.page, Page::Shelf(_)) && self.split_selected.is_some() {
                            self.reload_split_article();
                        }
                    }
                    self.notice = data["message"].as_str().map(str::to_owned);
                }
            }
        }
        cx.notify()
    }
}

#[cfg(test)]
mod tests {
    use super::should_clear_translation_notice;
    use crate::protocol::Translation;

    #[test]
    fn queued_notice_clears_for_every_non_queued_translation_state() {
        let queued_msg = Some("已安排全文翻译，可以继续阅读原文。");
        let running_msg = Some("正在翻译，完成后会自动更新。");
        assert!(!should_clear_translation_notice(
            queued_msg,
            Some(&Translation::Queued)
        ));
        assert!(should_clear_translation_notice(
            queued_msg,
            Some(&Translation::Available)
        ));
        assert!(should_clear_translation_notice(
            running_msg,
            Some(&Translation::TooLong)
        ));
        assert!(should_clear_translation_notice(queued_msg, None));
        assert!(should_clear_translation_notice(
            queued_msg,
            Some(&Translation::Ready {
                title: "标题".into()
            })
        ));
        assert!(should_clear_translation_notice(
            queued_msg,
            Some(&Translation::Failed { reason: None })
        ));
        assert!(!should_clear_translation_notice(
            Some("其他提示"),
            Some(&Translation::Available)
        ));
    }
}
