use super::*;

impl Desk {
    pub(super) fn query(&mut self, query: String, cx: &mut Context<Self>) {
        self.route = match &self.route {
            Route::Notebook(previous, kind, _) if previous != &query => {
                Route::Notebook(query, kind, 1)
            }
            Route::History(previous, _) if previous != &query => Route::History(query, 1),
            Route::Search(previous, topic, ..) if previous != &query => {
                Route::Search(query, topic.clone(), None, SearchMode::Keyword)
            }
            _ => return,
        };
        self.scroll = ScrollHandle::new();
        self.page = Page::Loading;
        self.load();
        cx.notify();
    }
    pub(super) fn go(&mut self, route: Route, window: &mut Window, cx: &mut Context<Self>) {
        if self.route != route {
            self.past.push((self.route.clone(), self.scroll.offset()));
            if self.past.len() > 80 {
                self.past.remove(0);
            }
            self.future.clear();
        }
        self.show(route, window, cx);
    }
    pub(super) fn set_draft_scope(
        &mut self,
        key: String,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        if key != self.draft_key {
            let text = self.composer.read(cx).value().to_string();
            if !text.is_empty() {
                self.drafts.insert(self.draft_key.clone(), text);
            }
            let restored = self.drafts.remove(&key).unwrap_or_default();
            self.composer
                .update(cx, |input, cx| input.set_value(restored, window, cx));
            self.draft_key = key;
        }
    }
    pub(super) fn store_note(&mut self, cx: &Context<Self>) {
        let owner = self
            .note_capture
            .clone()
            .or_else(|| self.active_article().and_then(|a| a.capture.clone()));
        if let Some(cid) = owner {
            let key = (cid, self.note_at.clone());
            let text = self.note.read(cx).value().to_string();
            if !text.is_empty() {
                self.note_drafts.insert(key, text);
            }
        }
    }
    pub(super) fn select_note(
        &mut self,
        doc: Option<String>,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        self.store_note(cx);
        let owner = self
            .active_article()
            .and_then(|a| a.capture.clone())
            .or_else(|| self.note_capture.clone());
        if let Some(cid) = owner {
            let restored = self
                .note_drafts
                .remove(&(cid.clone(), doc.clone()))
                .unwrap_or_default();
            self.note
                .update(cx, |i, cx| i.set_value(restored, window, cx));
            self.note_capture = Some(cid);
        }
        self.note_at = doc;
    }
    pub(super) fn reset_note_for_target(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        self.store_note(cx);
        self.note.update(cx, |i, cx| i.set_value("", window, cx));
        self.note_at = None;
        self.note_capture = None;
        self.hit_note = None;
    }
    pub(super) fn select_card(
        &mut self,
        target: Target,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        if !matches!(self.page, Page::Shelf(_)) {
            self.go(Route::Read(target, None), window, cx);
            return;
        }
        self.card_step_debounce = None;
        self.reset_note_for_target(window, cx);
        self.epoch += 1;
        self.notice = None;
        self.translation_notice_active = false;
        self.exported = None;
        self.export_target = None;
        self.editing_note_id = None;
        if self.panel == Some(Panel::Export) {
            self.panel = None;
            self.details_for = None;
        }
        self.preview = None;
        self.unplaced = false;
        self.expanded = false;
        self.parallel = false;
        if self.split_selected.as_ref().map(|s| s.id.as_str()) != Some(target.id.as_str()) {
            self.video_desc_expanded_for = None;
        }
        self.original = target.doc.is_some();
        self.ai.reset_turn();
        self.ask_list_scope = false;
        self.split_pinned_version = false;
        self.split_tab = SplitTab::Reader;
        self.split_vault = SplitVault::Idle;
        self.vault_req = 0;
        self.resume_detail_scroll = None;
        let scope_key = Self::article_scope(&target.id, target.capture.as_deref().unwrap_or(""));
        self.set_draft_scope(scope_key, window, cx);
        self.open_split_article(target, None, false, window, cx);
        cx.notify();
    }
    pub(super) fn show(&mut self, route: Route, window: &mut Window, cx: &mut Context<Self>) {
        self.debounce = None;
        self.card_step_debounce = None;
        // Leaving a digest never starts another source after the in-flight response.
        self.collect.updates.pending.clear();
        if matches!(route, Route::Updates(_)) && matches!(self.route, Route::Updates(_)) {
            self.collect.updates.page = 0;
        }
        // Clear leaked Shelf combo filters when switching primary Shelf routes
        // (different Filter, re-entering Shelf from a non-article route, or re-clicking the same primary Shelf route).
        if let Route::Shelf(new_filter, _, _) = &route {
            let should_reset_shelf_filters = match &self.route {
                Route::Shelf(old_filter, _, _) => old_filter != new_filter || self.route == route,
                Route::Read(..) | Route::Beside(..) | Route::Surrounding(..) => false,
                _ => true,
            };
            if should_reset_shelf_filters {
                self.shelf_unread = false;
                self.shelf_pinned = false;
                self.shelf_tag = None;
            }
        }
        self.resume_scroll = None;
        if let Route::Review(id) = &self.route {
            self.review_drafts.insert(
                id.clone(),
                ReviewDraft {
                    text: self.response.read(cx).value().to_string(),
                    revealed: self.revealed,
                    hint: self.review_hint,
                },
            );
            self.response
                .update(cx, |field, cx| field.set_value("", window, cx));
        }
        if let Route::Review(id) = &route {
            let draft = self.review_drafts.remove(id).unwrap_or_default();
            self.revealed = draft.revealed;
            self.review_hint = draft.hint;
            self.response
                .update(cx, |field, cx| field.set_value(draft.text, window, cx));
        }
        self.store_note(cx);
        self.note.update(cx, |i, cx| i.set_value("", window, cx));
        self.note_capture = None;
        self.details_for = None;
        self.exported = None;
        self.export_target = None;
        self.editing_note_id = None;
        self.renaming_topic_id = None;
        self.epoch += 1;
        self.panel = None;
        self.notice = None;
        self.translation_notice_active = false;
        self.note_at = None;
        self.hit_note = None;
        self.steps = false;
        self.expanded = false;
        self.preview = None;
        self.unplaced = false;
        if !matches!(&route, Route::Read(t, _) | Route::Beside(t, ..) if self.active_article().is_some_and(|a| a.id == t.id))
        {
            self.video_desc_expanded_for = None;
        }
        // Search, bookmarks and citations always open on the actual source.
        // Following "Read next" keeps the selected language within this capture.
        self.original = match &route {
            Route::Read(target, Some(_)) | Route::Beside(target, Some(_), _)
                if self
                    .active_article()
                    .is_some_and(|a| a.capture == target.capture) =>
            {
                self.original
            }
            Route::Read(target, _) | Route::Beside(target, ..) | Route::Surrounding(target) => {
                target.doc.is_some()
            }
            _ => false,
        };
        if !matches!(route, Route::Shelf(..)) {
            self.clear_split();
        } else {
            // Invalidate any in-flight split response so switching Shelf filters never hangs in Loading.
            self.detail_req = 0;
            self.split_article = SplitDetail::Idle;
            self.split_tab = SplitTab::Reader;
            self.split_vault = SplitVault::Idle;
            self.vault_req = 0;
        }
        if !matches!(route, Route::Beside(..)) && !matches!(route, Route::Shelf(..)) {
            self.split_return = None;
        }
        if !matches!((&self.route,&route),(Route::Beside(_,_,Some(old)),Route::Beside(_,_,Some(new))) if old==new)
        {
            self.chat_scroll = ScrollHandle::new();
        }
        if !matches!(
            &route,
            Route::Read(_, Some(_)) | Route::Beside(_, Some(_), _)
        ) {
            self.parallel = false;
        }
        self.scroll = ScrollHandle::new();
        self.web = false;
        self.ai.reset_turn();
        self.ai.editor = None;
        if !matches!(route, Route::Settings(_)) {
            self.ai.tab = self.pending_ai_tab.unwrap_or(AiTab::Models);
        } else if let Some(target_tab) = self.pending_ai_tab.take() {
            self.ai.tab = target_tab;
        }
        let key = match &route {
            Route::Chat(id) => format!("chat/{id}"),
            Route::Restart { session, .. } => format!("restart/{session}"),
            Route::Read(..) | Route::Beside(..) | Route::Surrounding(..) => String::from("opening"),
            Route::Shelf(..) if self.split_viewport && !self.ask_list_scope => {
                if let Some(target) = self.split_selected.as_ref() {
                    Self::article_scope(&target.id, target.capture.as_deref().unwrap_or(""))
                } else {
                    format!("topic/{}", route.topic().unwrap_or(""))
                }
            }
            _ => format!("topic/{}", route.topic().unwrap_or("")),
        };
        self.set_draft_scope(key, window, cx);
        self.focus.focus(window, cx);
        if let Route::Search(q, ..) | Route::History(q, _) | Route::Notebook(q, ..) = &route {
            let hint = Self::search_placeholder(self.locale, &route);
            self.search.update(cx, |input, cx| {
                input.set_placeholder(hint, window, cx);
                input.set_value(q.clone(), window, cx);
                input.focus(window, cx);
            });
        }
        self.collect.confirm_remove = false;
        if !matches!(
            route,
            Route::Read(..) | Route::Beside(..) | Route::Settings(_)
        ) {
            self.reading = None;
        }
        if route == Route::Batch && self.collect.rows.is_empty() {
            self.collect.lines.update(cx, |i, cx| i.focus(window, cx));
        }
        if route == Route::Capture {
            self.address.update(cx, |input, cx| input.focus(window, cx));
        }
        if matches!(
            route,
            Route::Chat(_) | Route::NewChat | Route::Restart { .. }
        ) {
            self.composer
                .update(cx, |input, cx| input.focus(window, cx));
        }
        // Stale-while-revalidate: hydrate primary routes immediately from the 5-entry cache
        // so Cmd+1..Cmd+5 switches without flashing Page::Loading, while revalidating in background.
        let cached = self.lookup_swr_page(&route);
        self.route = route;
        if let Some(cached_page) = cached {
            self.page = cached_page;
            if let Page::Shelf(list) = &self.page
                && let Some(first) = list.items.first()
            {
                let target = Target {
                    id: first.id.clone(),
                    capture: first.capture.clone(),
                    doc: None,
                };
                if let Some(cached_article) = self.lookup_split_article(&target, &None) {
                    self.split_selected = Some(target);
                    let _ = self.apply_split_article_ready(cached_article, window, cx);
                }
            }
        } else {
            self.page = Page::Loading;
        }
        self.load();
        cx.notify();
    }
}
