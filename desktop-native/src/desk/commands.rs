use super::*;

impl Desk {
    fn reload_shelf_from_page_one(&mut self) {
        if let Route::Shelf(_, _, page) = &mut self.route {
            *page = 1;
            self.scroll = ScrollHandle::new();
            self.load();
        }
    }

    fn scroll_shelf_card_into_view(&self, index: usize, total: usize) {
        if total == 0 {
            return;
        }
        if index == 0 {
            self.scroll.set_offset(point(px(0.), px(0.)));
            return;
        }
        if self.scroll.bounds_for_item(index).is_some()
            && self.scroll.bounds_for_item(total - 1).is_some()
        {
            self.scroll.scroll_to_item(index);
            return;
        }
        let max_y = self.scroll.max_offset().y;
        if max_y <= px(0.) {
            return;
        }
        let vh = self.scroll.bounds().size.height.max(px(120.));
        let cur_y = -self.scroll.offset().y;
        let content_h = max_y + vh;
        let header_h = px(92.).min(content_h * 0.25);
        let cards_h = (content_h - header_h).max(px(1.));
        let card_h = cards_h / (total as f32);
        let item_top = header_h + card_h * (index as f32);
        let item_bottom = item_top + card_h;
        if item_top < cur_y + px(12.) {
            let next_y = (item_top - px(16.)).max(px(0.));
            self.scroll.set_offset(point(px(0.), -next_y));
        } else if item_bottom > cur_y + vh - px(12.) {
            let next_y = (item_bottom - vh + px(20.)).clamp(px(0.), max_y);
            self.scroll.set_offset(point(px(0.), -next_y));
        }
    }

    pub(super) fn apply_optimistic(&mut self, op: &str, args: &Value) -> OptimisticRollback {
        match op {
            "mark" => {
                let Some(rid) = args["rid"].as_str() else {
                    return OptimisticRollback::None;
                };
                let field = match args["field"].as_str() {
                    Some("read") => "read",
                    Some("pin") => "pin",
                    _ => return OptimisticRollback::None,
                };
                let Some(enabled) = args["enabled"].as_bool() else {
                    return OptimisticRollback::None;
                };
                let mut prev_enabled: Option<bool> = None;
                match &mut self.page {
                    Page::Article(a) if a.id == rid => {
                        let slot = if field == "read" {
                            &mut a.read
                        } else {
                            &mut a.pinned
                        };
                        prev_enabled = Some(*slot);
                        *slot = enabled;
                    }
                    Page::Shelf(list) => {
                        if let Some(entry) = list.items.iter_mut().find(|e| e.id == rid) {
                            let slot = if field == "read" {
                                &mut entry.read
                            } else {
                                &mut entry.pinned
                            };
                            prev_enabled = Some(*slot);
                            *slot = enabled;
                        }
                    }
                    Page::Today(day) => {
                        for pick in day
                            .resume
                            .iter_mut()
                            .chain(day.passage.iter_mut())
                            .chain(day.picks.iter_mut())
                        {
                            if pick.target.id == rid {
                                let slot = if field == "read" {
                                    &mut pick.read
                                } else {
                                    &mut pick.pinned
                                };
                                if prev_enabled.is_none() {
                                    prev_enabled = Some(*slot);
                                }
                                *slot = enabled;
                            }
                        }
                    }
                    _ => {}
                }
                if let SplitDetail::Ready(a) = &mut self.split_article
                    && a.id == rid
                {
                    let slot = if field == "read" {
                        &mut a.read
                    } else {
                        &mut a.pinned
                    };
                    if prev_enabled.is_none() {
                        prev_enabled = Some(*slot);
                    }
                    *slot = enabled;
                }
                let Some(prev) = prev_enabled else {
                    return OptimisticRollback::None;
                };
                let prev_nav_unread = self.nav.unread;
                let prev_nav_pinned = self.nav.pinned;
                if prev != enabled {
                    if field == "read" {
                        if enabled {
                            self.nav.unread = self.nav.unread.saturating_sub(1);
                        } else {
                            self.nav.unread = self.nav.unread.saturating_add(1);
                        }
                    } else if enabled {
                        self.nav.pinned = self.nav.pinned.saturating_add(1);
                    } else {
                        self.nav.pinned = self.nav.pinned.saturating_sub(1);
                    }
                }
                self.invalidate_caches();
                OptimisticRollback::Mark {
                    rid: rid.to_owned(),
                    field,
                    prev_enabled: prev,
                    prev_nav_unread,
                    prev_nav_pinned,
                }
            }
            "bookmark" => {
                let (Some(capture), Some(doc)) = (args["capture"].as_str(), args["doc"].as_str())
                else {
                    return OptimisticRollback::None;
                };
                let mut prev_bookmark: Option<Option<String>> = None;
                if let Page::Article(a) = &mut self.page
                    && a.capture.as_deref() == Some(capture)
                {
                    prev_bookmark = Some(a.bookmark.clone());
                    a.bookmark = Some(doc.to_owned());
                }
                if let SplitDetail::Ready(a) = &mut self.split_article
                    && a.capture.as_deref() == Some(capture)
                {
                    if prev_bookmark.is_none() {
                        prev_bookmark = Some(a.bookmark.clone());
                    }
                    a.bookmark = Some(doc.to_owned());
                }
                if let Some(prev) = prev_bookmark {
                    self.invalidate_caches();
                    OptimisticRollback::Bookmark {
                        capture: capture.to_owned(),
                        prev_bookmark: prev,
                    }
                } else {
                    OptimisticRollback::None
                }
            }
            "remove_tag" => {
                let (Some(rid), Some(tag)) = (args["rid"].as_str(), args["tag"].as_str()) else {
                    return OptimisticRollback::None;
                };
                let mut prev_index: Option<usize> = None;
                let mut removed = false;
                if let Page::Article(a) = &mut self.page
                    && a.id == rid
                    && let Some(pos) = a.tags.iter().position(|t| t == tag)
                {
                    prev_index = Some(pos);
                    a.tags.remove(pos);
                    removed = true;
                }
                if let SplitDetail::Ready(a) = &mut self.split_article
                    && a.id == rid
                    && let Some(pos) = a.tags.iter().position(|t| t == tag)
                {
                    if prev_index.is_none() {
                        prev_index = Some(pos);
                    }
                    a.tags.remove(pos);
                    removed = true;
                }
                if removed {
                    self.invalidate_caches();
                    OptimisticRollback::RemoveTag {
                        rid: rid.to_owned(),
                        tag: tag.to_owned(),
                        prev_index,
                    }
                } else {
                    OptimisticRollback::None
                }
            }
            _ => OptimisticRollback::None,
        }
    }

    pub(super) fn rollback_optimistic(&mut self, rollback: OptimisticRollback) {
        match rollback {
            OptimisticRollback::None => {}
            OptimisticRollback::Mark {
                rid,
                field,
                prev_enabled,
                prev_nav_unread,
                prev_nav_pinned,
            } => {
                match &mut self.page {
                    Page::Article(a) if a.id == rid => {
                        if field == "read" {
                            a.read = prev_enabled;
                        } else {
                            a.pinned = prev_enabled;
                        }
                    }
                    Page::Shelf(list) => {
                        if let Some(entry) = list.items.iter_mut().find(|e| e.id == rid) {
                            if field == "read" {
                                entry.read = prev_enabled;
                            } else {
                                entry.pinned = prev_enabled;
                            }
                        }
                    }
                    Page::Today(day) => {
                        for pick in day
                            .resume
                            .iter_mut()
                            .chain(day.passage.iter_mut())
                            .chain(day.picks.iter_mut())
                        {
                            if pick.target.id == rid {
                                if field == "read" {
                                    pick.read = prev_enabled;
                                } else {
                                    pick.pinned = prev_enabled;
                                }
                            }
                        }
                    }
                    _ => {}
                }
                if let SplitDetail::Ready(a) = &mut self.split_article
                    && a.id == rid
                {
                    if field == "read" {
                        a.read = prev_enabled;
                    } else {
                        a.pinned = prev_enabled;
                    }
                }
                self.nav.unread = prev_nav_unread;
                self.nav.pinned = prev_nav_pinned;
                self.invalidate_caches();
            }
            OptimisticRollback::Bookmark {
                capture,
                prev_bookmark,
            } => {
                if let Page::Article(a) = &mut self.page
                    && a.capture.as_deref() == Some(capture.as_str())
                {
                    a.bookmark = prev_bookmark.clone();
                }
                if let SplitDetail::Ready(a) = &mut self.split_article
                    && a.capture.as_deref() == Some(capture.as_str())
                {
                    a.bookmark = prev_bookmark;
                }
                self.invalidate_caches();
            }
            OptimisticRollback::RemoveTag {
                rid,
                tag,
                prev_index,
            } => {
                let restore = |tags: &mut Vec<String>| {
                    if !tags.iter().any(|t| t == &tag) {
                        let idx = prev_index.unwrap_or(tags.len()).min(tags.len());
                        tags.insert(idx, tag.clone());
                    }
                };
                if let Page::Article(a) = &mut self.page
                    && a.id == rid
                {
                    restore(&mut a.tags);
                }
                if let SplitDetail::Ready(a) = &mut self.split_article
                    && a.id == rid
                {
                    restore(&mut a.tags);
                }
                self.invalidate_caches();
            }
        }
    }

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
                    self.notice = Some(
                        self.t(
                            "此收藏还没有可提问的版本。",
                            "This clip does not have a queryable capture yet.",
                        )
                        .into(),
                    );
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
                    self.notice = Some(
                        self.t(
                            "当前问题已绑定原文章范围，请等待加载完成或切回列表范围。",
                            "This draft is scoped to the original article. Wait for it to load or switch back to library scope.",
                        )
                        .into(),
                    );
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
            self.notice = Some(
                self.t(
                    "问题或配置已变化，请重新确认。",
                    "Question or model settings changed. Please confirm again.",
                )
                .into(),
            );
            return;
        }
        self.ai.menu = None;
        self.ai.confirm = None;
        let nonce = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap_or_default()
            .as_nanos();
        self.notice = None;
        self.translation_notice_active = false;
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
            self.translation_notice_active = false;
            let rollback = self.apply_optimistic(op, &args);
            let req_id = self.request(op, args, Pending::Change(op, self.epoch, rollback.clone()));
            if req_id == 0 {
                self.rollback_optimistic(rollback);
            }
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
                self.translation_notice_active = false;
                self.invalidate_caches();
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
                let prev = self.nav.theme;
                // Optimistic theme transition for zero-latency visual feedback; rolled back on error.
                self.nav.theme = scheme;
                self.apply_appearance(window, cx);
                let req_id = self.request(
                    "set_theme",
                    json!({"theme":scheme}),
                    Pending::Theme {
                        prev,
                        target: scheme,
                    },
                );
                if req_id == 0 {
                    self.nav.theme = prev;
                    self.apply_appearance(window, cx);
                }
            }
            Act::SetLanguage(locale) => {
                if locale == self.locale
                    && !self
                        .pending
                        .values()
                        .any(|p| matches!(p, Pending::SetLanguage { .. }))
                {
                    return;
                }
                let prev = self.locale;
                self.apply_locale(locale, window, cx);
                let req_id = self.request(
                    "set_language",
                    json!({"language": locale.as_str()}),
                    Pending::SetLanguage {
                        prev,
                        target: locale,
                    },
                );
                if req_id != 0 {
                    self.lang_req = req_id;
                } else {
                    self.apply_locale(prev, window, cx);
                }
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
                    self.open_split_article(target, None, false, window, cx);
                } else {
                    let route = self.reader_route(target, None);
                    self.go(route, window, cx)
                }
            }
            Act::SelectCard(target) => self.select_card(target, window, cx),
            Act::SplitPage(target, cursor) => {
                if !matches!(self.page, Page::Shelf(_)) {
                    self.go(self.reader_route(target, Some(cursor)), window, cx);
                    return;
                }
                self.split_tab = SplitTab::Reader;
                self.detail_scroll = ScrollHandle::new();
                self.open_split_article(target, Some(cursor), false, window, cx);
            }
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
                    self.notice = Some(
                        self.t(
                            "当前没有可导出的版本或专题。",
                            "No exportable capture or topic is currently selected.",
                        )
                        .into(),
                    );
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
                        self.notice = Some(
                            self.t(
                                "导出目标已失效，请重新打开导出面板。",
                                "Export target is no longer valid. Reopen the export panel.",
                            )
                            .into(),
                        );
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
                        self.notice = Some(
                            self.t(
                                "当前视频暂不支持应用内播放。",
                                "In-app playback is not supported for this video.",
                            )
                            .into(),
                        );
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
                    self.sample_partial_error = false;
                    self.notice = Some(
                        self.t("正在准备内置示例库…", "Preparing built-in sample library…")
                            .into(),
                    );
                    self.request("open_sample_vault", json!({}), Pending::OpenSampleVault);
                }
            }
            Act::ResetSampleVault => {
                if !self.sample && !self.busy() {
                    self.sample_partial_error = false;
                    self.notice = Some(
                        self.t("正在重置内置示例库…", "Resetting built-in sample library…")
                            .into(),
                    );
                    self.request(
                        "open_sample_vault",
                        json!({"reset_partial": true}),
                        Pending::OpenSampleVault,
                    );
                }
            }
            Act::ExitSampleVault => {
                if self.in_session_sample {
                    self.in_session_sample = false;
                    self.reconnect_bridge(false, None, window, cx);
                    self.notice = Some(
                        self.t("已切换回你的资料库。", "Switched back to your library.")
                            .into(),
                    );
                }
            }
            Act::ChooseLibraryRoot => {
                if self.busy() || self.upgrading_vault {
                    return;
                }
                let prompt = self.t("选择资料库目录", "Choose Library Directory");
                let result = cx.prompt_for_paths(PathPromptOptions {
                    files: false,
                    directories: true,
                    multiple: false,
                    prompt: Some(prompt.into()),
                });
                cx.spawn(async move |this, cx| {
                    let choice = result.await;
                    let _ = this.update(cx, |s, cx| {
                        if s.busy() {
                            s.notice = Some(
                                s.t(
                                    "当前有操作正在进行，请完成后再切换资料库。",
                                    "Finish the active operation before switching libraries.",
                                )
                                .into(),
                            );
                            cx.notify();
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
                            _ => {
                                s.notice = Some(
                                    s.t(
                                        "目录选择器暂时不可用。",
                                        "Directory picker is temporarily unavailable.",
                                    )
                                    .into(),
                                )
                            }
                        }
                        cx.notify();
                    });
                })
                .detach();
            }
            Act::UpgradeVault => {
                if self.upgrading_vault {
                    return;
                }
                let Some(target) = self.upgrade_target.clone() else {
                    return;
                };
                self.upgrading_vault = true;
                self.notice = Some(
                    self.t(
                        "正在创建并校验升级前备份，随后升级资料库…",
                        "Creating and verifying a pre-upgrade backup before migrating…",
                    )
                    .into(),
                );
                let root_for_task = target.root.clone();
                let persist_config = target.persist_config && !target.sample;
                let sample = target.sample;
                let locale = self.locale;
                let task = cx.background_executor().spawn(async move {
                    crate::bridge::upgrade_vault(&root_for_task, persist_config, sample, locale)
                });
                cx.spawn_in(window, async move |this, cx| {
                    let res = task.await;
                    let _ = this.update_in(cx, |s, window, cx| {
                        s.upgrading_vault = false;
                        match res {
                            Ok(upgraded) => {
                                s.upgrade_target = None;
                                s.in_session_sample = upgraded.sample;
                                s.reconnect_bridge(upgraded.sample, Some(target.root), window, cx);
                                s.notice = Some(upgraded.message);
                            }
                            Err(err) => {
                                s.notice = Some(err);
                            }
                        }
                        cx.notify();
                    });
                })
                .detach();
            }
            Act::OpenMcpSetup => {
                self.ai_action(AiAction::Tab(AiTab::General), window, cx);
            }
            Act::OpenSettings(tab) => {
                self.ai_action(AiAction::Tab(tab), window, cx);
            }
            Act::SelectMcpClient(id) => {
                self.mcp_client = id;
            }
            Act::DownloadEmbeddings => {
                if !self.sample && !self.downloading_embeddings {
                    let hf_endpoint = self.hf_endpoint_input.read(cx).value().trim().to_owned();
                    self.downloading_embeddings = true;
                    self.notice = Some(
                        self.t(
                            "正在后台准备下载本地语义模型（约 1.2 GB）…",
                            "Preparing to download local embedding model (~1.2 GB) in background…",
                        )
                        .into(),
                    );
                    self.request(
                        "download_embeddings",
                        json!({"hf_endpoint": hf_endpoint}),
                        Pending::DownloadEmbeddings,
                    );
                }
            }
            Act::CancelEmbeddingDownload => {
                if !self.sample {
                    self.request(
                        "cancel_embedding_download",
                        json!({}),
                        Pending::CancelEmbeddings,
                    );
                }
            }
            Act::ReindexEmbeddings => {
                if !self.sample && !self.downloading_embeddings {
                    self.downloading_embeddings = true;
                    self.notice = Some(
                        self.t(
                            "正在后台重建本地语义索引…",
                            "Rebuilding local semantic index in background…",
                        )
                        .into(),
                    );
                    self.request("reindex_embeddings", json!({}), Pending::ReindexEmbeddings);
                }
            }
            Act::RemoveTag(tag) => {
                if let Some(rid) = self.active_article().map(|a| a.id.clone()) {
                    self.change("remove_tag", json!({"rid": rid, "tag": tag}));
                }
            }
            Act::StartEditNote(id, body) => {
                self.editing_note_id = Some(id);
                self.note_edit
                    .update(cx, |i, cx| i.set_value(body, window, cx));
            }
            Act::CancelEditNote => {
                self.editing_note_id = None;
                self.note_edit
                    .update(cx, |i, cx| i.set_value("", window, cx));
            }
            Act::SaveEditNote => {
                if let Some(id) = self.editing_note_id.clone() {
                    let body = self.note_edit.read(cx).value().to_string();
                    self.change("update_note", json!({"note_id": id, "body": body}));
                }
            }
            Act::DeleteNote(id) => {
                self.change("delete_note", json!({"note_id": id}));
            }
            Act::StartRenameTopic(id, title) => {
                self.renaming_topic_id = Some(id);
                self.topic_rename_input
                    .update(cx, |i, cx| i.set_value(title, window, cx));
            }
            Act::CancelRenameTopic => {
                self.renaming_topic_id = None;
                self.topic_rename_input
                    .update(cx, |i, cx| i.set_value("", window, cx));
            }
            Act::SaveRenameTopic => {
                if let Some(id) = self.renaming_topic_id.clone() {
                    let title = self.topic_rename_input.read(cx).value().to_string();
                    self.change("rename_topic", json!({"topic_id": id, "title": title}));
                }
            }
            Act::DeleteTopic(id) => {
                self.change("delete_topic", json!({"topic_id": id}));
            }
            Act::RemoveTopicMember(topic_id, rid) => {
                self.change(
                    "remove_topic_member",
                    json!({"topic_id": topic_id, "rid": rid}),
                );
            }
            Act::RemoveResource(rid) => {
                self.change("remove_resource", json!({"rid": rid}));
            }
            Act::RestoreResource(rid) => {
                self.change("restore_resource", json!({"rid": rid}));
            }
            Act::ToggleActionKeepAudio(aid) => {
                if !self.action_keep_audio.remove(&aid) {
                    self.action_keep_audio.insert(aid);
                }
            }
            Act::StartLocalTranscription(rid, capture) => {
                self.change(
                    "start_local_transcription",
                    json!({"rid": rid, "capture": capture}),
                );
            }
            Act::ReparseVideo(rid) => {
                self.change("reparse_video", json!({"rid": rid}));
            }
            Act::SetActivityFilter(filter) => {
                if self.activity_filter != filter {
                    self.activity_filter = filter;
                    if matches!(self.route, Route::Activity(_)) {
                        self.route = Route::Activity(1);
                        self.scroll = ScrollHandle::new();
                        self.load();
                    }
                }
            }
            Act::ToggleVideoDescription(key) => {
                if self.video_desc_expanded_for.as_deref() == Some(key.as_str()) {
                    self.video_desc_expanded_for = None;
                } else {
                    self.video_desc_expanded_for = Some(key);
                }
            }
            Act::SetUsagePrefs { currency, timezone } => {
                if let Some(c) = currency {
                    let cleared = clear_price_draft_on_currency_change(&mut self.editing_price, &c);
                    self.usage_currency = c;
                    if cleared {
                        self.price_input
                            .update(cx, |i, cx| i.set_value("", window, cx));
                        self.price_output
                            .update(cx, |i, cx| i.set_value("", window, cx));
                        self.price_cache
                            .update(cx, |i, cx| i.set_value("", window, cx));
                        self.notice = Some(
                            self.t(
                                "已切换币种并重置未保存的单价草稿，请重新编辑。",
                                "Switched currency and cleared unsaved pricing draft. Please re-enter rates.",
                            )
                            .into(),
                        );
                    }
                }
                if let Some(tz) = timezone {
                    self.usage_timezone = tz;
                }
                if matches!(self.route, Route::Settings(_)) {
                    self.load();
                }
            }
            Act::EditPrice(provider, model) => {
                let cur = self.usage_currency.clone();
                let existing = if let Page::Settings(u) = &self.page {
                    u.prices.iter().find(|pr| {
                        pr.provider == provider
                            && pr.model == model
                            && pr.currency.eq_ignore_ascii_case(&cur)
                    })
                } else {
                    None
                };
                let (inp, out, cache) = existing
                    .map(|pr| {
                        (
                            pr.input_per_million.clone().unwrap_or_default(),
                            pr.output_per_million.clone().unwrap_or_default(),
                            pr.cache_per_million.clone().unwrap_or_default(),
                        )
                    })
                    .unwrap_or_default();
                self.price_input
                    .update(cx, |i, cx| i.set_value(inp, window, cx));
                self.price_output
                    .update(cx, |i, cx| i.set_value(out, window, cx));
                self.price_cache
                    .update(cx, |i, cx| i.set_value(cache, window, cx));
                self.editing_price = Some((provider, model, cur));
            }
            Act::CancelPrice => {
                self.editing_price = None;
            }
            Act::SaveModelPrice => {
                if let Some((provider, model, edit_currency)) = self.editing_price.clone() {
                    if !edit_currency.eq_ignore_ascii_case(&self.usage_currency) {
                        self.editing_price = None;
                        self.notice = Some(
                            self.t(
                                "币种已变更，已取消保存，请重新点击「设置单价」。",
                                "Currency changed before saving. Click Set Pricing again.",
                            )
                            .into(),
                        );
                        return;
                    }
                    let inp = self.price_input.read(cx).value().trim().to_owned();
                    let out = self.price_output.read(cx).value().trim().to_owned();
                    let cache = self.price_cache.read(cx).value().trim().to_owned();
                    self.change(
                        "save_model_price",
                        json!({
                            "provider": provider,
                            "model": model,
                            "currency": edit_currency,
                            "input_per_million": (!inp.is_empty()).then_some(inp),
                            "output_per_million": (!out.is_empty()).then_some(out),
                            "cache_per_million": (!cache.is_empty()).then_some(cache),
                        }),
                    );
                }
            }
            Act::BackupCreate => {
                if self.sample || self.busy() {
                    return;
                }
                let prompt = self.t(
                    "选择备份保存文件夹（将在其中新建备份子目录）",
                    "Choose backup parent folder (a new backup subfolder will be created)",
                );
                let result = cx.prompt_for_paths(PathPromptOptions {
                    files: false,
                    directories: true,
                    multiple: false,
                    prompt: Some(prompt.into()),
                });
                cx.spawn(async move |this, cx| {
                    let choice = result.await;
                    let _ = this.update(cx, |s, cx| {
                        if let Ok(Ok(Some(mut paths))) = choice
                            && let Some(parent) = paths.pop()
                        {
                            let stamp = SystemTime::now()
                                .duration_since(UNIX_EPOCH)
                                .unwrap_or_default()
                                .as_secs();
                            let dest = parent.join(format!("siftark-backup-{stamp}"));
                            s.backup_status = Some(
                                s.t(
                                    "正在创建本地一致性备份…",
                                    "Creating consistent local backup…",
                                )
                                .into(),
                            );
                            s.request(
                                "create_backup",
                                json!({"dest": dest.to_string_lossy()}),
                                Pending::BackupCreate,
                            );
                        }
                        cx.notify();
                    });
                })
                .detach();
            }
            Act::BackupVerify => {
                if self.busy() {
                    return;
                }
                let prompt = self.t("选择要校验的备份目录", "Choose backup directory to verify");
                let result = cx.prompt_for_paths(PathPromptOptions {
                    files: false,
                    directories: true,
                    multiple: false,
                    prompt: Some(prompt.into()),
                });
                cx.spawn(async move |this, cx| {
                    let choice = result.await;
                    let _ = this.update(cx, |s, cx| {
                        if let Ok(Ok(Some(mut paths))) = choice
                            && let Some(dir) = paths.pop()
                        {
                            s.backup_status = Some(
                                s.t("正在校验备份完整性…", "Verifying backup integrity…")
                                    .into(),
                            );
                            s.request(
                                "verify_backup",
                                json!({"backup_dir": dir.to_string_lossy()}),
                                Pending::BackupVerify,
                            );
                        }
                        cx.notify();
                    });
                })
                .detach();
            }
            Act::BackupRestore => {
                if self.sample || self.busy() {
                    return;
                }
                let step1 = self.t(
                    "第 1 步：选择要恢复的备份目录",
                    "Step 1: Choose backup directory to restore",
                );
                let step2 = self.t(
                    "第 2 步：选择一个新的空目录用于恢复",
                    "Step 2: Choose a new empty directory for restore",
                );
                let src_prompt = cx.prompt_for_paths(PathPromptOptions {
                    files: false,
                    directories: true,
                    multiple: false,
                    prompt: Some(step1.into()),
                });
                cx.spawn(async move |this, cx| {
                    let Ok(Ok(Some(mut src_paths))) = src_prompt.await else {
                        return;
                    };
                    let Some(src) = src_paths.pop() else {
                        return;
                    };
                    let dst_res = this.update(cx, |_, cx| {
                        cx.prompt_for_paths(PathPromptOptions {
                            files: false,
                            directories: true,
                            multiple: false,
                            prompt: Some(step2.into()),
                        })
                    });
                    let Ok(dst_prompt) = dst_res else {
                        return;
                    };
                    let Ok(Ok(Some(mut dst_paths))) = dst_prompt.await else {
                        return;
                    };
                    let Some(dst) = dst_paths.pop() else {
                        return;
                    };
                    let _ = this.update(cx, |s, cx| {
                        s.backup_status = Some(
                            s.t("正在恢复到新目录…", "Restoring into new directory…")
                                .into(),
                        );
                        s.request(
                            "restore_backup_cmd",
                            json!({
                                "backup_dir": src.to_string_lossy(),
                                "target": dst.to_string_lossy(),
                            }),
                            Pending::BackupRestore,
                        );
                        cx.notify();
                    });
                })
                .detach();
            }
            Act::SetSearchProvider(provider) => {
                self.search_provider = provider;
            }
            Act::SaveSearchSettings => {
                if !self.sample {
                    let url = self.search_url_input.read(cx).value().trim().to_owned();
                    let key = self.search_key_input.read(cx).value().trim().to_owned();
                    self.request(
                        "save_search_settings",
                        json!({
                            "provider": self.search_provider,
                            "searxng_url": url,
                            "api_key": (!key.is_empty()).then_some(key),
                        }),
                        Pending::SearchSettingsSave,
                    );
                }
            }
            Act::SaveAsrEndpoint => {
                if !self.sample {
                    let ep = self.tx_endpoint_input.read(cx).value().trim().to_owned();
                    let key = self.tx_key_input.read(cx).value().trim().to_owned();
                    let rev = self.tx_settings.as_ref().map(|c| c.consent_revision);
                    self.request(
                        "save_asr_endpoint",
                        json!({
                            "endpoint": ep,
                            "api_key": (!key.is_empty()).then_some(key),
                            "expected_revision": rev,
                        }),
                        Pending::TxEndpointSave,
                    );
                }
            }
            Act::ToggleShelfUnread => {
                self.shelf_unread = !self.shelf_unread;
                self.reload_shelf_from_page_one();
            }
            Act::ToggleShelfPinned => {
                self.shelf_pinned = !self.shelf_pinned;
                self.reload_shelf_from_page_one();
            }
            Act::SetShelfSort(sort, order) => {
                self.shelf_sort = sort;
                self.shelf_order = order;
                self.reload_shelf_from_page_one();
            }
            Act::SetShelfTag(tag) => {
                self.shelf_tag = tag;
                self.reload_shelf_from_page_one();
            }
            Act::SetSearchReadFilter(rs) => {
                self.search_read_status = rs;
                if let Route::Search(_, _, cursor, _) = &mut self.route {
                    *cursor = None;
                    self.scroll = ScrollHandle::new();
                    self.load();
                }
            }
            Act::SetSearchTagFilter(tag) => {
                self.search_tag = tag;
                if let Route::Search(_, _, cursor, _) = &mut self.route {
                    *cursor = None;
                    self.scroll = ScrollHandle::new();
                    self.load();
                }
            }
            Act::CardStep(delta) => {
                let stepped = if let Page::Shelf(list) = &self.page
                    && !list.items.is_empty()
                {
                    let cur_idx = self
                        .split_selected
                        .as_ref()
                        .and_then(|sel| list.items.iter().position(|e| e.id == sel.id))
                        .unwrap_or(0);
                    let next_idx = if delta > 0 {
                        (cur_idx + 1).min(list.items.len() - 1)
                    } else {
                        cur_idx.saturating_sub(1)
                    };
                    list.items.get(next_idx).map(|entry| {
                        (
                            next_idx,
                            list.items.len(),
                            Target {
                                id: entry.id.clone(),
                                capture: entry.capture.clone(),
                                doc: None,
                            },
                        )
                    })
                } else {
                    None
                };
                if let Some((next_idx, total, target)) = stepped {
                    self.scroll_shelf_card_into_view(next_idx, total);
                    if !self.split_viewport {
                        // Narrow single-column mode: highlight & scroll without redundant split RPCs.
                        self.card_step_debounce = None;
                        self.split_selected = Some(target);
                    } else if self.has_cached_split_article(&target, &None) {
                        // Cached article in 8-entry split LRU: switch instantaneously at 0ms.
                        self.select_card(target, window, cx);
                    } else {
                        // Debounce rapid j/k scrubbing by 60ms to avoid flooding the bridge.
                        self.split_selected = Some(target.clone());
                        let expected_id = target.id.clone();
                        self.card_step_debounce =
                            Some(cx.spawn_in(window, async move |this, cx| {
                                cx.background_executor()
                                    .timer(Duration::from_millis(60))
                                    .await;
                                let _ = this.update_in(cx, |s, w, cx| {
                                    if s.split_viewport
                                        && matches!(s.page, Page::Shelf(_))
                                        && s.split_selected
                                            .as_ref()
                                            .is_some_and(|sel| sel.id == expected_id)
                                    {
                                        s.select_card(target, w, cx);
                                    }
                                });
                            }));
                    }
                }
            }
            Act::OpenSelectedCard => {
                self.card_step_debounce = None;
                let chosen = if let Page::Shelf(list) = &self.page
                    && !list.items.is_empty()
                {
                    self.split_selected
                        .as_ref()
                        .and_then(|sel| list.items.iter().find(|e| e.id == sel.id))
                        .or_else(|| list.items.first())
                        .map(|entry| Target {
                            id: entry.id.clone(),
                            capture: entry.capture.clone(),
                            doc: None,
                        })
                } else {
                    None
                };
                if let Some(target) = chosen {
                    self.go(Route::Read(target, None), window, cx);
                }
            }
            Act::CloseOrQuit => {
                if self.preview.is_some() {
                    self.preview = None;
                } else if self.panel.is_some() {
                    self.panel = None;
                } else if self.ai.editor.is_some() || self.ai.menu.is_some() {
                    self.ai_action(AiAction::Close, window, cx);
                } else if matches!(self.route, Route::Beside(..)) {
                    self.close_companion(window, cx);
                } else {
                    cx.quit();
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
                    self.translation_notice_active = false;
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
                self.notice = Some(self.t("已复制", "Copied").into());
            }
            Act::ToggleLanguage => {
                self.original = !self.original;
                self.last_original_mode = self.original;
                self.parallel = false;
            }
            Act::ParallelText => {
                if self.parallel {
                    self.parallel = false;
                    self.original = self.last_original_mode;
                } else {
                    self.last_original_mode = self.original;
                    self.parallel = true;
                    self.original = true;
                }
            }
            Act::ToggleSummary => self.expanded = !self.expanded,
            Act::ShowSteps => self.steps = !self.steps,
            Act::Dismiss => {
                self.notice = None;
                self.translation_notice_active = false;
            }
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

pub(crate) fn clear_price_draft_on_currency_change(
    editing: &mut Option<(String, String, String)>,
    new_currency: &str,
) -> bool {
    if editing
        .as_ref()
        .is_some_and(|(_, _, cur)| !cur.eq_ignore_ascii_case(new_currency))
    {
        *editing = None;
        true
    } else {
        false
    }
}

#[cfg(test)]
mod tests {
    use super::{
        UiLocale, ask_local_only_and_selection, build_ask_payload,
        clear_price_draft_on_currency_change, is_allowed_external_url, is_allowed_vault_url,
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
        assert!(is_allowed_external_url(
            "https://video.example.org/watch/123",
            &["https://video.example.org/watch/".to_owned()]
        ));
        assert!(!is_allowed_external_url(
            "https://video.example.org/watch/../secret",
            &["https://video.example.org/watch/".to_owned()]
        ));
        assert!(!is_allowed_external_url(
            "http://video.example.org/watch/123",
            &["http://video.example.org/watch/".to_owned()]
        ));

        assert!(!is_allowed_vault_url("file:///tmp/vault/index.html", None));
        assert!(is_allowed_vault_url(
            "file:///tmp/vault/index.html",
            Some("file:///tmp/vault/")
        ));
        assert!(!is_allowed_vault_url(
            "file:///tmp/vault/../etc/passwd",
            Some("file:///tmp/vault/")
        ));
        assert!(!is_allowed_vault_url(
            "https://evil.example/x",
            Some("https://evil.example/")
        ));
    }

    #[test]
    fn ask_payload_uses_local_only_when_chat_not_ready() {
        let (local_only, sel) = ask_local_only_and_selection(false, || Some(json!({"model": "m"})));
        assert!(local_only);
        assert!(sel.is_none());
        let payload = build_ask_payload(
            None,
            false,
            None,
            None,
            sel,
            local_only,
            None,
            "q",
            false,
            "req-12345678",
        );
        assert_eq!(payload["local_only"], json!(true));
        assert!(payload["selection"].is_null());

        let (local_only2, sel2) =
            ask_local_only_and_selection(true, || Some(json!({"model": "m"})));
        assert!(!local_only2);
        assert!(sel2.is_some());
    }

    #[test]
    fn switching_usage_currency_clears_unsaved_price_draft() {
        let mut draft = Some(("openai".into(), "gpt-4o".into(), "USD".into()));
        assert!(!clear_price_draft_on_currency_change(&mut draft, "usd"));
        assert!(draft.is_some());
        assert!(clear_price_draft_on_currency_change(&mut draft, "CNY"));
        assert!(draft.is_none());
        let _ = UiLocale::ZhCn;
    }
}
