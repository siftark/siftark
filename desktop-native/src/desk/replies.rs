use super::*;
use crate::i18n::{self, UiLocale};

fn should_clear_translation_notice(
    translation_notice_active: bool,
    notice: Option<&str>,
    translation: Option<&Translation>,
) -> bool {
    if matches!(translation, Some(Translation::Queued)) {
        return false;
    }
    if translation_notice_active {
        return true;
    }
    notice.is_some_and(i18n::matches_translation_notice_fallback)
}

impl Desk {
    pub(super) fn apply_appearance(&self, window: &mut Window, cx: &mut Context<Self>) {
        let mode = match self.nav.theme {
            ColorScheme::System => ThemeMode::from(window.appearance()),
            ColorScheme::Dark => ThemeMode::Dark,
            ColorScheme::Light => ThemeMode::Light,
        };
        if cx.theme().mode != mode {
            Theme::change(mode, Some(window), cx);
        }
    }

    pub(super) fn apply_split_article_ready(
        &mut self,
        article: Article,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) -> bool {
        let key = Self::article_scope(&article.id, article.capture.as_deref().unwrap_or(""));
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
        if self.split_viewport && !self.ask_list_scope && article.capture.is_some() {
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
            || (self.nav.ai_ready && matches!(article.translation, Some(Translation::Queued)))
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
            self.translation_notice_active,
            self.notice.as_deref(),
            article.translation.as_ref(),
        ) {
            self.notice = None;
            self.translation_notice_active = false;
        }
        self.record_article_focus(&article);
        self.split_selected = Some(article.target(article.focus.clone()));
        self.split_article = SplitDetail::Ready(Box::new(article));
        if let Some(offset) = self.resume_detail_scroll.take() {
            self.detail_scroll.set_offset(offset);
        }
        again
    }

    pub(super) fn receive(&mut self, reply: Reply, window: &mut Window, cx: &mut Context<Self>) {
        if reply.id == 0 {
            let is_fatal_flag = reply.is_fatal();
            let is_sample_partial = reply.is_sample_partial();
            if let Some(message) = reply.error {
                if is_sample_partial {
                    self.sample_partial_error = true;
                }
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
                    && (is_fatal_flag || i18n::matches_fatal_boot_fallback(&message));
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
        if matches!(purpose, Pending::SetLanguage { .. }) && reply.id != self.lang_req {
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
        if reply.error.is_some() {
            let is_ai_unconfigured = reply.error_code() == Some("ai_unconfigured");
            let is_sample_partial = reply.is_sample_partial();
            let error = reply.error.unwrap_or_default();
            match purpose {
                Pending::Change(_, epoch, rollback) => {
                    self.rollback_optimistic(rollback);
                    if epoch == self.epoch {
                        self.notice = Some(error);
                    }
                }
                Pending::ReadThrough(epoch, _) if epoch != self.epoch => {}
                Pending::Theme { prev, target } => {
                    if self.nav.theme == target {
                        self.nav.theme = prev;
                        self.apply_appearance(window, cx);
                    }
                    self.notice = Some(error);
                }
                Pending::SetLanguage { prev, target } => {
                    if self.locale == target {
                        self.apply_locale(prev, window, cx);
                    }
                    self.notice = Some(error);
                }
                Pending::Load => self.page = Page::Error(error),
                Pending::SplitArticle { .. } => self.split_article = SplitDetail::Error(error),
                Pending::SplitVault { .. } => self.split_vault = SplitVault::Error(error),
                Pending::Ask(..)
                    if is_ai_unconfigured || i18n::matches_ai_unconfigured_fallback(&error) =>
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
                        is_sample_partial || i18n::matches_sample_partial_fallback(&error);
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
                    // Background update probe degrades quietly without waking a full-window repaint.
                    return;
                }
                _ => self.notice = Some(error),
            }
            cx.notify();
            return;
        }
        let data = reply.data.unwrap_or_default();
        let invalid = self.t(
            "服务返回的数据格式不兼容。",
            "Incompatible response format from local service.",
        );
        match purpose {
            Pending::ReadThrough(epoch, next) => {
                self.invalidate_caches();
                self.refresh_nav();
                if self.epoch == epoch {
                    self.go(next, window, cx);
                    self.notice = Some(
                        self.t("上一篇已标为已读。", "Marked previous article as read.")
                            .into(),
                    );
                }
            }
            Pending::Theme { target, .. } => {
                self.nav.theme = target;
                self.apply_appearance(window, cx);
            }
            Pending::SetLanguage { target, .. } => {
                let confirmed = data["ui_language"]
                    .as_str()
                    .map(UiLocale::from_str_lossy)
                    .unwrap_or(target);
                if self.locale != confirmed {
                    self.apply_locale(confirmed, window, cx);
                } else {
                    self.invalidate_caches();
                }
                self.refresh_nav();
                self.load();
                if matches!(self.page, Page::Shelf(_)) && self.split_selected.is_some() {
                    self.reload_split_article();
                    if let SplitTab::Vault(kind) = self.split_tab.clone() {
                        self.load_split_vault(kind, None);
                    }
                }
                if matches!(self.route, Route::Settings(_)) {
                    match self.ai.tab {
                        AiTab::Transcription if !self.sample && !self.tx_dirty => {
                            self.request("transcription_settings", json!({}), Pending::TxSettings);
                        }
                        AiTab::General => {
                            self.request("mcp_config", json!({}), Pending::McpConfig);
                            self.request("embedding_status", json!({}), Pending::EmbeddingStatus);
                        }
                        AiTab::Rules if !self.sample => {
                            self.request("search_settings", json!({}), Pending::SearchSettings);
                        }
                        _ => {}
                    }
                }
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
                        self.invalidate_caches();
                        self.silent_refresh_current();
                    } else if counts_changed {
                        self.nav.active_tasks_count = check.active_tasks_count;
                        self.nav.pending_actions_count = check.pending_actions_count;
                        self.refresh_nav();
                    } else {
                        // Zero idle full-window re-renders when nothing changed.
                        return;
                    }
                } else {
                    return;
                }
            }
            Pending::Nav => {
                let has_server_locale = data.get("ui_language").and_then(Value::as_str).is_some();
                match serde_json::from_value::<Nav>(data) {
                    Ok(mut nav) => {
                        let prev_pending = self.nav.pending_actions_count;
                        self.player
                            .borrow_mut()
                            .set_embed_rules(nav.features.embed_rules.clone());
                        if !nav.features.vault_enabled {
                            self.ai.x_vault = false;
                        }
                        let lang_in_flight = self
                            .pending
                            .values()
                            .any(|p| matches!(p, Pending::SetLanguage { .. }));
                        if !has_server_locale || lang_in_flight {
                            nav.ui_language = self.locale;
                        }
                        let server_locale = nav.ui_language;
                        let new_pending = nav.pending_actions_count;
                        self.nav = nav;
                        if has_server_locale && !lang_in_flight && server_locale != self.locale {
                            self.apply_locale(server_locale, window, cx);
                        }
                        if !self.sample
                            && new_pending > prev_pending
                            && !matches!(self.route, Route::Activity(_))
                        {
                            self.notice = Some(match self.locale {
                                UiLocale::ZhCn => format!(
                                    "有 {new_pending} 项操作等待确认，点击左侧「整理进度」处理。"
                                ),
                                UiLocale::EnUs => format!(
                                    "{new_pending} action(s) awaiting confirmation. Open Activity in the sidebar."
                                ),
                            });
                        }
                        self.apply_appearance(window, cx);
                    }
                    Err(_) => self.notice = Some(invalid.into()),
                }
            }
            Pending::OpenSampleVault => {
                if let Some(root) = data["root"].as_str().filter(|s| !s.is_empty()) {
                    let msg = data["message"]
                        .as_str()
                        .unwrap_or(self.t(
                            "已打开内置示例库，可随时返回你的资料库。",
                            "Opened the built-in sample library. You can return to your library anytime.",
                        ))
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
                        .unwrap_or(self.t(
                            "目标资料库需要备份并升级后再切换。",
                            "Target library must be backed up and upgraded before switching.",
                        ))
                        .to_owned();
                    self.upgrade_target = Some(UpgradeTarget {
                        root: target,
                        from_version: from_v,
                        to_version: to_v,
                        persist_config,
                        sample,
                    });
                    self.page = Page::Error(msg);
                    cx.notify();
                    return;
                }
                let target = data["library_root"]
                    .as_str()
                    .filter(|s| !s.is_empty())
                    .map(PathBuf::from)
                    .unwrap_or(chosen_dir);
                let msg = data["message"]
                    .as_str()
                    .unwrap_or(self.t("已切换资料库目录。", "Switched library directory."))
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
                    match purpose {
                        Pending::TxSave => {
                            self.tx_dirty = false;
                            self.notice = Some(
                                if cfg.enabled {
                                    self.t(
                                        "自动本地转写设置已保存（仅对之后新增的视频生效）。",
                                        "Auto local transcription settings saved (applies to newly saved videos).",
                                    )
                                } else {
                                    self.t(
                                        "转写设置已保存，自动本地转写保持关闭。",
                                        "Transcription settings saved; auto local transcription stays off.",
                                    )
                                }
                                .into(),
                            );
                            let ep = cfg.endpoint.clone();
                            self.tx_endpoint_input
                                .update(cx, |i, cx| i.set_value(ep, window, cx));
                            self.tx_settings = Some(cfg);
                        }
                        Pending::TxEndpointSave => {
                            // Preserve unsaved toggle edits & tx_dirty while syncing endpoint & consent_revision.
                            self.tx_key_input
                                .update(cx, |i, cx| i.set_value("", window, cx));
                            self.notice = Some(
                                self.t("转写服务地址已保存。", "Transcription endpoint saved.")
                                    .into(),
                            );
                            let ep = cfg.endpoint.clone();
                            self.tx_endpoint_input
                                .update(cx, |i, cx| i.set_value(ep, window, cx));
                            if self.tx_dirty
                                && let Some(existing) = &mut self.tx_settings
                            {
                                existing.endpoint = cfg.endpoint;
                                existing.endpoint_mode = cfg.endpoint_mode;
                                existing.consent_revision = cfg.consent_revision;
                                existing.endpoint_drifted = cfg.endpoint_drifted;
                                existing.permissions_default_asr = cfg.permissions_default_asr;
                            } else {
                                self.tx_settings = Some(cfg);
                            }
                        }
                        Pending::TxSettings => {
                            if !self.tx_dirty {
                                let ep = cfg.endpoint.clone();
                                self.tx_endpoint_input
                                    .update(cx, |i, cx| i.set_value(ep, window, cx));
                                self.tx_settings = Some(cfg);
                            }
                        }
                        _ => unreachable!(),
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
                        self.notice =
                            Some(self.t("搜索设置已保存。", "Search settings saved.").into());
                    }
                    self.search_settings = Some(cfg);
                } else {
                    self.notice = Some(invalid.into());
                }
            }
            Pending::BackupCreate => {
                let msg = data["message"]
                    .as_str()
                    .unwrap_or(self.t("已完成本地备份。", "Local backup completed."))
                    .to_owned();
                self.last_backup_dir = data["path"].as_str().map(PathBuf::from);
                self.backup_status = Some(msg.clone());
                self.notice = Some(msg);
            }
            Pending::BackupVerify => {
                let msg = data["message"]
                    .as_str()
                    .unwrap_or(self.t("备份校验完成。", "Backup verification completed."))
                    .to_owned();
                self.backup_status = Some(msg.clone());
                self.notice = Some(msg);
            }
            Pending::BackupRestore => {
                let msg = data["message"]
                    .as_str()
                    .unwrap_or(self.t("已恢复到新目录。", "Restored to new directory."))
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
            Pending::SplitArticle {
                rid,
                capture,
                doc,
                cursor,
                ..
            } => {
                if !matches!(self.page, Page::Shelf(_))
                    || !self.split_selected.as_ref().is_some_and(|t| {
                        t.id == rid && (t.capture.is_none() || t.capture == capture)
                    })
                {
                    return;
                }
                let raw_for_cache = data.clone();
                match serde_json::from_value::<Article>(data) {
                    Ok(article) => {
                        let resolved_target = Target {
                            id: article.id.clone(),
                            capture: article.capture.clone(),
                            doc: doc.clone(),
                        };
                        let requested_target = Target {
                            id: rid,
                            capture,
                            doc,
                        };
                        let again = self.apply_split_article_ready(article, window, cx);
                        if !again {
                            self.remember_split_article(
                                &resolved_target,
                                &cursor,
                                raw_for_cache.clone(),
                            );
                            if requested_target != resolved_target {
                                self.remember_split_article(
                                    &requested_target,
                                    &cursor,
                                    raw_for_cache,
                                );
                            }
                        }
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
                let swr_raw = self.route.is_swr_cacheable().then(|| data.clone());
                let page =
                    Page::parse(&self.route, data).unwrap_or_else(|_| Page::Error(invalid.into()));
                if !matches!(page, Page::Error(_))
                    && let Some(raw) = swr_raw
                {
                    let route_snapshot = self.route.clone();
                    self.remember_swr_page(&route_snapshot, raw);
                }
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
                            self.translation_notice_active,
                            self.notice.as_deref(),
                            a.translation.as_ref(),
                        ) {
                            self.notice = None;
                            self.translation_notice_active = false;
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
                                self.open_split_article(target, None, false, window, cx);
                            } else if matches!(
                                self.split_article,
                                SplitDetail::Idle | SplitDetail::Error(_)
                            ) {
                                let cursor = self.split_cursor.clone();
                                self.open_split_article(target, cursor, true, window, cx);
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
                            self.open_split_article(target, None, false, window, cx);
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
                if (again || watch_browser) && self.window_active {
                    self.poll = Some(cx.spawn(async move |this, cx| {
                        cx.background_executor()
                            .timer(if watch_browser {
                                Duration::from_secs(15)
                            } else {
                                Duration::from_millis(900)
                            })
                            .await;
                        let _ = this.update(cx, |s, _| {
                            if s.window_active {
                                s.load();
                            }
                        });
                    }));
                }
            }
            Pending::Ask(epoch, key, text) => {
                self.invalidate_caches();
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
                    self.notice = Some(
                        self.t(
                            "问题已提交，可以从最近对话查看。",
                            "Question submitted. View it from Recent Chats.",
                        )
                        .into(),
                    );
                }
            }
            Pending::Capture(epoch) => {
                self.invalidate_caches();
                self.refresh_nav();
                self.address.update(cx, |i, cx| i.set_value("", window, cx));
                self.purpose.update(cx, |i, cx| i.set_value("", window, cx));
                if let Some(next_file) = self.drop_queue.first().cloned() {
                    self.drop_queue.remove(0);
                    self.file = Some(next_file);
                    let remaining = self.drop_queue.len();
                    let saved_msg = data["message"]
                        .as_str()
                        .unwrap_or(self.t("已保存。", "Saved."));
                    self.notice = Some(match self.locale {
                        UiLocale::ZhCn => {
                            format!("{saved_msg} 已载入下一份文件（队列还剩 {remaining} 份）。")
                        }
                        UiLocale::EnUs => {
                            format!("{saved_msg} Loaded next file ({remaining} left in queue).")
                        }
                    });
                    cx.notify();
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
            Pending::Change(op, epoch, _) => {
                self.invalidate_caches();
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
                    self.evict_split_article(rid);
                    let fallback_label = self.t("已移出收藏", "Removed clip");
                    let label = self
                        .active_article()
                        .filter(|a| a.id == rid)
                        .map(|a| a.title.clone())
                        .unwrap_or_else(|| fallback_label.into());
                    self.removed_resources.push((rid.to_owned(), label));
                    if self.removed_resources.len() > 8 {
                        self.removed_resources.remove(0);
                    }
                    if matches!(
                        self.route,
                        Route::Read(..) | Route::Beside(..) | Route::Surrounding(..)
                    ) {
                        self.split_return = None;
                        self.go(Route::home(), window, cx);
                        self.notice = data["message"].as_str().map(str::to_owned);
                    } else if matches!(self.page, Page::Shelf(_))
                        && self.split_selected.as_ref().is_some_and(|t| t.id == rid)
                    {
                        self.clear_split();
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
                    self.translation_notice_active = op == "translate";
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
        let en_queued = Some("Full-text translation queued. You can keep reading the original.");
        assert!(!should_clear_translation_notice(
            true,
            queued_msg,
            Some(&Translation::Queued)
        ));
        assert!(should_clear_translation_notice(
            true,
            Some("Any localized notice"),
            Some(&Translation::Available)
        ));
        assert!(should_clear_translation_notice(
            false,
            queued_msg,
            Some(&Translation::Available)
        ));
        assert!(should_clear_translation_notice(
            false,
            en_queued,
            Some(&Translation::Available)
        ));
        assert!(should_clear_translation_notice(
            false,
            running_msg,
            Some(&Translation::TooLong)
        ));
        assert!(should_clear_translation_notice(false, queued_msg, None));
        assert!(should_clear_translation_notice(
            false,
            queued_msg,
            Some(&Translation::Ready {
                title: "标题".into()
            })
        ));
        assert!(should_clear_translation_notice(
            false,
            queued_msg,
            Some(&Translation::Failed { reason: None })
        ));
        assert!(!should_clear_translation_notice(
            false,
            Some("其他提示"),
            Some(&Translation::Available)
        ));
    }
}

#[cfg(all(test, feature = "ui-test"))]
mod headless_tests {
    use super::super::{Act, Desk, Filter, OptimisticRollback, Page, Pending, Route, SplitDetail};
    use crate::bridge::Reply;
    use crate::i18n::UiLocale;
    use crate::protocol::{Article, ColorScheme, Target, TranscriptionSettings};
    use gpui::{App, AppContext, Entity, HeadlessAppContext, Window, px, size};
    use serde_json::{Value, json};
    use std::cell::{Cell, RefCell};
    use std::path::PathBuf;
    use std::rc::Rc;
    use std::sync::Arc;

    fn make_reply(id: u64, data: Option<Value>, error: Option<&str>) -> Reply {
        Reply {
            id,
            error: error.map(str::to_owned),
            data,
            code: None,
            fatal: false,
            sample_partial: false,
        }
    }

    fn sample_article_json(id: &str, capture: &str, read: bool, pinned: bool) -> Value {
        json!({
            "id": id,
            "translation": null,
            "title": "Sample Article",
            "post_author": null,
            "url": "https://example.org/post",
            "platform": "web",
            "capture": capture,
            "read": read,
            "pinned": pinned,
            "status": "ready",
            "action": "",
            "message": "",
            "label": "Saved",
            "readable": true,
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
            "tags": ["rust", "perf"],
            "notes": [],
            "threads": [],
            "chat": null
        })
    }

    struct TestHarness {
        app: HeadlessAppContext,
        win: gpui::AnyWindowHandle,
        desk: Entity<Desk>,
        notifies: Rc<Cell<usize>>,
    }

    impl TestHarness {
        fn new() -> Self {
            let mut app =
                HeadlessAppContext::new(Arc::new(gpui_platform_apple::AppleTextSystem::new()));
            app.update(crate::initialize);
            let desk_slot: Rc<RefCell<Option<Entity<Desk>>>> = Rc::default();
            let desk_capture = desk_slot.clone();
            let notifies = Rc::new(Cell::new(0usize));
            let notify_capture = notifies.clone();
            let win = app
                .open_window(size(px(1190.), px(800.)), move |window, cx| {
                    let desk = cx.new(|cx| Desk::new_detached(window, cx));
                    cx.observe(&desk, move |_, _| {
                        notify_capture.set(notify_capture.get() + 1);
                    })
                    .detach();
                    *desk_capture.borrow_mut() = Some(desk.clone());
                    cx.new(|cx| gpui_component::Root::new(desk, window, cx))
                })
                .expect("open headless window");
            app.run_until_parked();
            let desk = desk_slot.borrow().clone().expect("desk");
            Self {
                app,
                win: win.into(),
                desk,
                notifies,
            }
        }

        fn step(&mut self, f: impl FnOnce(&Entity<Desk>, &mut Window, &mut App)) {
            let desk = self.desk.clone();
            self.app
                .update_window(self.win, |_, window, cx| {
                    f(&desk, window, cx);
                })
                .expect("update window");
            self.app.run_until_parked();
        }
    }

    fn with_headless_desk(f: impl FnOnce(&Entity<Desk>, Rc<Cell<usize>>, &mut Window, &mut App)) {
        let mut h = TestHarness::new();
        let notifies = h.notifies.clone();
        h.step(|desk, window, cx| f(desk, notifies, window, cx));
    }

    #[test]
    fn idle_check_updates_does_not_trigger_notify() {
        let mut h = TestHarness::new();
        h.step(|desk, _, cx| {
            desk.update(cx, |s, _| {
                s.update_cursor = "cursor-1".into();
                s.nav.active_tasks_count = 0;
                s.nav.pending_actions_count = 0;
                s.pending.insert(10, Pending::CheckUpdates);
            });
        });
        h.notifies.set(0);
        h.step(|desk, window, cx| {
            desk.update(cx, |s, cx| {
                s.receive(
                    make_reply(
                        10,
                        Some(json!({
                            "cursor": "cursor-1",
                            "changed": false,
                            "active_tasks_count": 0,
                            "pending_actions_count": 0
                        })),
                        None,
                    ),
                    window,
                    cx,
                );
            });
        });
        assert_eq!(
            h.notifies.get(),
            0,
            "Idle unchanged CheckUpdates must not trigger cx.notify()"
        );

        // Error on CheckUpdates also degrades silently without repaint.
        h.step(|desk, _, cx| {
            desk.update(cx, |s, _| {
                s.pending.insert(11, Pending::CheckUpdates);
            });
        });
        h.notifies.set(0);
        h.step(|desk, window, cx| {
            desk.update(cx, |s, cx| {
                s.receive(make_reply(11, None, Some("unsupported")), window, cx);
            });
        });
        assert_eq!(h.notifies.get(), 0);

        // When counts actually change, CheckUpdates MUST notify.
        h.step(|desk, _, cx| {
            desk.update(cx, |s, _| {
                s.pending.insert(12, Pending::CheckUpdates);
            });
        });
        h.notifies.set(0);
        h.step(|desk, window, cx| {
            desk.update(cx, |s, cx| {
                s.receive(
                    make_reply(
                        12,
                        Some(json!({
                            "cursor": "cursor-1",
                            "changed": false,
                            "active_tasks_count": 2,
                            "pending_actions_count": 0
                        })),
                        None,
                    ),
                    window,
                    cx,
                );
            });
        });
        assert!(
            h.notifies.get() > 0,
            "Changed active_tasks_count must notify UI"
        );
    }

    #[test]
    fn deleting_article_from_companion_exits_cleanly_to_home() {
        with_headless_desk(|desk, _, window, cx| {
            let target = Target {
                id: "art-42".into(),
                capture: Some("cap-1".into()),
                doc: None,
            };
            desk.update(cx, |s, _| {
                s.route = Route::Beside(target, None, Some("sess-1".into()));
                s.epoch = 5;
                s.pending.insert(
                    20,
                    Pending::Change("remove_resource", 5, OptimisticRollback::None),
                );
            });
            desk.update(cx, |s, cx| {
                s.receive(
                    make_reply(
                        20,
                        Some(json!({"id": "art-42", "message": "Removed"})),
                        None,
                    ),
                    window,
                    cx,
                );
            });
            let s = desk.read(cx);
            assert_eq!(s.route, Route::home());
            assert_eq!(s.notice.as_deref(), Some("Removed"));
            assert_eq!(s.removed_resources.len(), 1);
            assert_eq!(s.removed_resources[0].0, "art-42");
        });
    }

    #[test]
    fn tx_endpoint_save_preserves_unsaved_toggle_edits_and_updates_revision() {
        with_headless_desk(|desk, _, window, cx| {
            desk.update(cx, |s, _| {
                s.tx_settings = Some(TranscriptionSettings {
                    endpoint: "http://127.0.0.1:8000/v1".into(),
                    endpoint_mode: "local".into(),
                    enabled: true, // user unsaved edit
                    platforms: vec!["youtube".into()],
                    allow_audio_fetch: true, // user unsaved edit
                    include_imports: true,
                    keep_audio: true,
                    max_duration_minutes: Some(45),
                    consent_revision: 3,
                    endpoint_drifted: true,
                    permissions_default_asr: false,
                });
                s.tx_dirty = true;
                s.pending.insert(30, Pending::TxEndpointSave);
            });
            desk.update(cx, |s, cx| {
                s.receive(
                    make_reply(
                        30,
                        Some(json!({
                            "endpoint": "http://127.0.0.1:9000/v1",
                            "endpoint_mode": "local",
                            "enabled": false,
                            "platforms": [],
                            "allow_audio_fetch": false,
                            "include_imports": false,
                            "keep_audio": false,
                            "max_duration_minutes": null,
                            "consent_revision": 4,
                            "endpoint_drifted": false,
                            "permissions_default_asr": true
                        })),
                        None,
                    ),
                    window,
                    cx,
                );
            });
            let s = desk.read(cx);
            assert!(s.tx_dirty, "tx_dirty must remain true after endpoint save");
            let cfg = s.tx_settings.as_ref().expect("tx_settings");
            assert_eq!(cfg.endpoint, "http://127.0.0.1:9000/v1");
            assert_eq!(cfg.consent_revision, 4);
            assert!(!cfg.endpoint_drifted);
            assert!(cfg.enabled, "unsaved enabled toggle must be preserved");
            assert!(
                cfg.allow_audio_fetch,
                "unsaved allow_audio_fetch toggle must be preserved"
            );
            assert_eq!(cfg.max_duration_minutes, Some(45));
        });
    }

    #[test]
    fn set_language_updates_locale_placeholders_and_clears_swr_cache() {
        with_headless_desk(|desk, _, window, cx| {
            desk.update(cx, |s, cx| {
                s.remember_swr_page(&Route::Today(0, 0), json!({}));
                assert_eq!(s.page_cache.len(), 1);
                s.apply_locale(UiLocale::EnUs, window, cx);
            });
            let s = desk.read(cx);
            assert_eq!(s.locale, UiLocale::EnUs);
            assert_eq!(s.nav.ui_language, UiLocale::EnUs);
            assert_eq!(s.t("中文", "English"), "English");
            assert!(s.page_cache.is_empty());

            // Switching back to ZhCn restores Chinese locale cleanly.
            desk.update(cx, |s, cx| {
                s.apply_locale(UiLocale::ZhCn, window, cx);
            });
            let s = desk.read(cx);
            assert_eq!(s.locale, UiLocale::ZhCn);
            assert_eq!(s.t("中文", "English"), "中文");
        });
    }

    #[test]
    fn early_returns_in_upgrade_gate_and_drop_queue_trigger_notify() {
        let mut h = TestHarness::new();
        h.step(|desk, _, cx| {
            desk.update(cx, |s, _| {
                s.pending
                    .insert(40, Pending::SetLibraryRoot(PathBuf::from("/tmp/v8")));
            });
        });
        h.notifies.set(0);
        h.step(|desk, window, cx| {
            desk.update(cx, |s, cx| {
                s.receive(
                    make_reply(
                        40,
                        Some(json!({
                            "upgrade_required": true,
                            "library_root": "/tmp/v8",
                            "from_version": 8,
                            "to_version": 9,
                            "message": "Upgrade required"
                        })),
                        None,
                    ),
                    window,
                    cx,
                );
            });
        });
        assert!(
            h.notifies.get() > 0,
            "SetLibraryRoot upgrade gate must notify"
        );
        h.step(|desk, _, cx| {
            assert!(desk.read(cx).upgrade_target.is_some());
            desk.update(cx, |s, _| {
                s.drop_queue = vec![PathBuf::from("/tmp/second.md")];
                s.pending.insert(41, Pending::Capture(s.epoch));
            });
        });
        h.notifies.set(0);
        h.step(|desk, window, cx| {
            desk.update(cx, |s, cx| {
                s.receive(
                    make_reply(41, Some(json!({"id": "r1", "message": "Saved"})), None),
                    window,
                    cx,
                );
            });
        });
        assert!(
            h.notifies.get() > 0,
            "Capture drop_queue advance must notify"
        );
        h.step(|desk, _, cx| {
            assert_eq!(desk.read(cx).file, Some(PathBuf::from("/tmp/second.md")));
            assert!(desk.read(cx).drop_queue.is_empty());
        });
    }

    #[test]
    fn shelf_filter_toggles_reset_page_and_switching_routes_clears_leaked_filters() {
        with_headless_desk(|desk, _, window, cx| {
            desk.update(cx, |s, cx| {
                s.route = Route::Shelf(Filter::All, None, 3);
                s.act(Act::ToggleShelfUnread, window, cx);
                assert!(s.shelf_unread);
                assert_eq!(s.route, Route::Shelf(Filter::All, None, 1));

                s.route = Route::Shelf(Filter::All, None, 4);
                s.act(Act::SetShelfTag(Some("rust".into())), window, cx);
                assert_eq!(s.shelf_tag.as_deref(), Some("rust"));
                assert_eq!(s.route, Route::Shelf(Filter::All, None, 1));

                // Switching to another primary Shelf route clears leaked combo filters.
                s.show(Route::Shelf(Filter::Pinned, None, 1), window, cx);
                assert!(!s.shelf_unread);
                assert!(!s.shelf_pinned);
                assert!(s.shelf_tag.is_none());
            });
        });
    }

    #[test]
    fn optimistic_mutations_apply_and_rollback_on_error() {
        with_headless_desk(|desk, _, window, cx| {
            let art: Article =
                serde_json::from_value(sample_article_json("a1", "c1", false, false)).unwrap();
            desk.update(cx, |s, _| {
                s.nav.unread = 5;
                s.nav.pinned = 1;
                s.nav.theme = ColorScheme::Light;
                s.page = Page::Article(Box::new(art));
            });

            // Simulate optimistic mark(read=true) + rollback on server error.
            desk.update(cx, |s, cx| {
                let rb = s.apply_optimistic(
                    "mark",
                    &json!({"rid": "a1", "field": "read", "enabled": true}),
                );
                assert!(matches!(&s.page, Page::Article(a) if a.read));
                assert_eq!(s.nav.unread, 4);
                s.pending.insert(50, Pending::Change("mark", s.epoch, rb));
                s.receive(make_reply(50, None, Some("disk full")), window, cx);
                assert!(matches!(&s.page, Page::Article(a) if !a.read));
                assert_eq!(s.nav.unread, 5);

                // Optimistic remove_tag + rollback on error.
                let rb_tag = s.apply_optimistic("remove_tag", &json!({"rid": "a1", "tag": "rust"}));
                assert!(matches!(&s.page, Page::Article(a) if a.tags == ["perf"]));
                s.pending
                    .insert(51, Pending::Change("remove_tag", s.epoch, rb_tag));
                s.receive(make_reply(51, None, Some("db locked")), window, cx);
                assert!(matches!(&s.page, Page::Article(a) if a.tags == ["rust", "perf"]));

                // Optimistic bookmark + rollback on error.
                let rb_bm =
                    s.apply_optimistic("bookmark", &json!({"capture": "c1", "doc": "doc-9"}));
                assert!(
                    matches!(&s.page, Page::Article(a) if a.bookmark.as_deref() == Some("doc-9"))
                );
                s.pending
                    .insert(52, Pending::Change("bookmark", s.epoch, rb_bm));
                s.receive(make_reply(52, None, Some("failed")), window, cx);
                assert!(matches!(&s.page, Page::Article(a) if a.bookmark.is_none()));

                // Optimistic theme rollback on error.
                s.nav.theme = ColorScheme::Dark;
                s.pending.insert(
                    53,
                    Pending::Theme {
                        prev: ColorScheme::Light,
                        target: ColorScheme::Dark,
                    },
                );
                s.receive(make_reply(53, None, Some("io error")), window, cx);
                assert_eq!(s.nav.theme, ColorScheme::Light);
            });
        });
    }

    #[test]
    fn structured_error_flags_drive_boot_ai_and_sample_partial_without_cjk() {
        with_headless_desk(|desk, _, window, cx| {
            // 1. fatal boot flag
            desk.update(cx, |s, cx| {
                s.page = Page::Loading;
                s.receive(
                    Reply {
                        id: 0,
                        error: Some("Incompatible schema".into()),
                        data: Some(json!({"fatal": true})),
                        code: None,
                        fatal: true,
                        sample_partial: false,
                    },
                    window,
                    cx,
                );
                assert!(matches!(&s.page, Page::Error(msg) if msg == "Incompatible schema"));
            });

            // 2. code == "ai_unconfigured" routes to Settings Models tab
            desk.update(cx, |s, cx| {
                s.sample = false;
                s.pending
                    .insert(60, Pending::Ask(s.epoch, "topic/".into(), "hi".into()));
                s.receive(
                    Reply {
                        id: 60,
                        error: Some("No model selected".into()),
                        data: None,
                        code: Some("ai_unconfigured".into()),
                        fatal: false,
                        sample_partial: false,
                    },
                    window,
                    cx,
                );
                assert!(matches!(s.route, Route::Settings(_)));
            });

            // 3. sample_partial structured flag
            desk.update(cx, |s, cx| {
                s.sample_partial_error = false;
                s.pending.insert(61, Pending::OpenSampleVault);
                s.receive(
                    Reply {
                        id: 61,
                        error: Some("Directory check failed".into()),
                        data: Some(json!({"sample_partial": true})),
                        code: None,
                        fatal: false,
                        sample_partial: true,
                    },
                    window,
                    cx,
                );
                assert!(s.sample_partial_error);
            });
        });
    }

    #[test]
    fn split_article_cache_serves_instant_ready_without_loading_flash() {
        with_headless_desk(|desk, _, window, cx| {
            let target = Target {
                id: "vid-1".into(),
                capture: Some("cap-1".into()),
                doc: None,
            };
            desk.update(cx, |s, cx| {
                s.update_cursor = "cur-1".into();
                s.remember_split_article(
                    &target,
                    &None,
                    sample_article_json("vid-1", "cap-1", false, false),
                );
                s.open_split_article(target.clone(), None, false, window, cx);
                assert!(matches!(&s.split_article, SplitDetail::Ready(a) if a.id == "vid-1"));
            });
        });
    }
}
