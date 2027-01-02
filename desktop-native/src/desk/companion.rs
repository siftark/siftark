//! Keep the reader and its conversation on the same immutable capture.
//! The chat refresh only loads messages. It must not move the reading viewport.
use super::*;
use crate::i18n::UiLocale;

fn passage_question(locale: UiLocale, text: &str, position: Option<usize>) -> String {
    let mut quote = text.chars().take(360).collect::<String>();
    if quote.len() < text.len() {
        quote.push('…');
    }
    match locale {
        UiLocale::ZhCn => {
            let label = position
                .map(|n| format!("第 {n} 段"))
                .unwrap_or_else(|| "这段原文".into());
            format!("请结合前后文解释{label}的意思，并指出依据。\n「{quote}」")
        }
        UiLocale::EnUs => {
            let label = position
                .map(|n| format!("paragraph {n}"))
                .unwrap_or_else(|| "this passage".into());
            format!("Explain {label} in context and cite the supporting evidence.\n\"{quote}\"")
        }
    }
}

fn passage_draft_key(
    chat_id: Option<&str>,
    article_id: &str,
    capture: Option<&str>,
) -> Option<String> {
    if let Some(chat_id) = chat_id {
        Some(format!("chat/{chat_id}"))
    } else {
        capture.map(|cid| Desk::article_scope(article_id, cid))
    }
}

impl Desk {
    pub(super) fn chat_needs_poll(chat: &Chat) -> bool {
        chat.active.as_ref().is_some_and(Run::busy)
            || chat.messages.iter().any(|m| {
                m.actions
                    .iter()
                    .any(|a| matches!(a.state.as_str(), "confirmed" | "queued" | "running"))
            })
    }

    pub(super) fn article_scope(id: &str, capture: &str) -> String {
        format!("article/{id}/{capture}")
    }

    pub(super) fn ask_review(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        if self.sample || !self.revealed {
            return;
        }
        let Page::Review(review) = &self.page else {
            return;
        };
        let card = &review.card;
        let target = card.target.clone();
        let (Some(capture), Some(original)) = (&target.capture, &card.quote) else {
            return;
        };
        let locale = self.locale;
        let key = Self::article_scope(&target.id, capture);
        // Never copy the reader's answer, a translation or a personal note.
        let preserved = self.drafts.contains_key(&key);
        self.drafts
            .entry(key)
            .or_insert_with(|| passage_question(locale, original, card.position));
        self.go(Route::Beside(target, None, None), window, cx);
        if preserved {
            self.notice = Some(
                self.t(
                    "已保留这篇文章的问题草稿。清空后再选段落。",
                    "Kept your existing draft for this article. Clear it before picking another passage.",
                )
                .into(),
            );
        }
    }

    pub fn reader_route(&self, target: Target, cursor: Option<String>) -> Route {
        if let Route::Beside(current, _, session) = &self.route
            && current.capture == target.capture
            && current.id == target.id
        {
            Route::Beside(target, cursor, session.clone())
        } else {
            Route::Read(target, cursor)
        }
    }

    fn change_layout(&mut self, route: Route, window: &mut Window, cx: &mut Context<Self>) {
        let position = self.scroll.offset();
        let (original, parallel, expanded) = (self.original, self.parallel, self.expanded);
        self.go(route, window, cx);
        self.resume_scroll = Some(position);
        (self.original, self.parallel, self.expanded) = (original, parallel, expanded);
    }

    pub(super) fn open_companion(
        &mut self,
        session: Option<String>,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        let Some(a) = self.active_article() else {
            return;
        };
        if a.capture.is_none() {
            return;
        }
        let target = a.target(a.focus.clone());
        if matches!(self.route, Route::Shelf(..)) {
            let cursor = self.split_cursor.clone();
            let detail_offset = self.detail_scroll.offset();
            let stream_offset = self.scroll.offset();
            let shelf_route = self.route.clone();
            let (original, parallel, expanded) = (self.original, self.parallel, self.expanded);
            self.split_return = Some(SplitReturn {
                route: shelf_route,
                target: target.clone(),
                cursor: cursor.clone(),
                pinned_version: self.split_pinned_version,
                stream_offset,
                detail_offset,
            });
            self.go(Route::Beside(target, cursor, session), window, cx);
            self.resume_scroll = Some(detail_offset);
            (self.original, self.parallel, self.expanded) = (original, parallel, expanded);
            return;
        }
        let cursor = match &self.route {
            Route::Read(_, cursor) | Route::Beside(_, cursor, _) => cursor.clone(),
            _ => None,
        };
        self.change_layout(Route::Beside(target, cursor, session), window, cx);
    }

    pub(super) fn close_companion(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        if let Some(SplitReturn {
            route: shelf_route,
            target,
            cursor,
            pinned_version,
            stream_offset,
            detail_offset,
        }) = self.split_return.take()
        {
            let (original, parallel, expanded) = (self.original, self.parallel, self.expanded);
            if self.past.last().is_some_and(|(r, _)| r == &shelf_route) {
                self.past.pop();
            }
            self.future.clear();
            self.show(shelf_route, window, cx);
            self.split_pinned_version = pinned_version;
            self.resume_scroll = Some(stream_offset);
            self.resume_detail_scroll = Some(detail_offset);
            (self.original, self.parallel, self.expanded) = (original, parallel, expanded);
            self.open_split_article(target, cursor, true, window, cx);
            return;
        }
        if let Route::Beside(t, cursor, _) = self.route.clone() {
            let target_route = Route::Read(t, cursor);
            let position = self.scroll.offset();
            let (original, parallel, expanded) = (self.original, self.parallel, self.expanded);
            if self.past.last().is_some_and(|(r, _)| r == &target_route) {
                self.past.pop();
            }
            self.future.clear();
            self.show(target_route, window, cx);
            self.resume_scroll = Some(position);
            (self.original, self.parallel, self.expanded) = (original, parallel, expanded);
        }
    }

    pub(super) fn fill_question(
        &mut self,
        text: String,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        if self.composer.read(cx).value().trim().is_empty() {
            self.composer
                .update(cx, |f, cx| f.set_value(text, window, cx));
        } else {
            self.notice = Some(
                self.t(
                    "已保留输入框里的草稿。清空后再选问题。",
                    "Kept the draft in the input box. Clear it before choosing a suggested question.",
                )
                .into(),
            );
        }
        self.composer.update(cx, |f, cx| f.focus(window, cx));
    }

    pub(super) fn ask_passage(&mut self, id: &str, window: &mut Window, cx: &mut Context<Self>) {
        let Some(a) = self.active_article() else {
            return;
        };
        let Some(block) = a.docs.iter().find(|b| b.id == id) else {
            return;
        };
        let (aid, cid, chat_id) = (
            a.id.clone(),
            a.capture.clone(),
            a.chat.as_ref().map(|c| c.id.clone()),
        );
        let question = passage_question(self.locale, &block.text, block.pos.map(|n| n + 1));
        if !self.sample {
            if let Some(target_key) = passage_draft_key(chat_id.as_deref(), &aid, cid.as_deref())
                && (self.ask_list_scope || !self.draft_scope_matches(&target_key))
            {
                self.ask_list_scope = false;
                self.set_draft_scope(target_key, window, cx);
            }
            if self.composer.read(cx).value().trim().is_empty() {
                self.composer
                    .update(cx, |f, cx| f.set_value(question, window, cx));
            } else {
                self.notice = Some(
                    self.t(
                        "已保留输入框里的问题。清空后再选段落。",
                        "Kept the question in the input box. Clear it before selecting another passage.",
                    )
                    .into(),
                );
                return;
            }
        }
        if !matches!(self.route, Route::Beside(..)) {
            self.open_companion(None, window, cx);
        }
        if self.sample {
            self.notice = Some(
                self.t(
                    "体验库可查看已有伴读对话。新问题请在完整版中提问。",
                    "The sample library lets you inspect existing companion chats. Ask new questions in your own library.",
                )
                .into(),
            );
        } else {
            self.composer.update(cx, |i, cx| i.focus(window, cx));
        }
    }

    pub(super) fn poll_companion(&mut self, cx: &mut Context<Self>) {
        if !self.window_active {
            self.poll = None;
            return;
        }
        self.poll = Some(cx.spawn(async move |this, cx| {
            cx.background_executor()
                .timer(Duration::from_millis(720))
                .await;
            let _ = this.update(cx, |s, _| {
                if !s.window_active {
                    return;
                }
                if let Route::Beside(t, _, Some(id)) = &s.route {
                    s.current = s.request(
                        "conversation",
                        json!({"session":id,"capture":t.capture}),
                        Pending::PollCompanion,
                    );
                }
            });
        }));
    }

    pub(super) fn receive_companion(&mut self, reply: Reply, cx: &mut Context<Self>) {
        let locale = self.locale;
        let (Route::Beside(_, _, Some(session)), Page::Article(article)) =
            (&self.route, &mut self.page)
        else {
            return;
        };
        let result = reply
            .data
            .and_then(|data| serde_json::from_value::<Chat>(data).ok())
            .filter(|c| &c.id == session);
        let Some(chat) = result else {
            self.notice = Some(reply.error.unwrap_or_else(|| {
                crate::i18n::t(
                    locale,
                    "伴读更新失败，请刷新后继续。",
                    "Companion update failed. Refresh to continue.",
                )
                .into()
            }));
            return;
        };
        let busy = Self::chat_needs_poll(&chat);
        if self.chat_scroll.max_offset().y + self.chat_scroll.offset().y <= px(2.) {
            self.chat_scroll.scroll_to_bottom();
        }
        article.chat = Some(chat);
        if busy {
            self.poll_companion(cx);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::{ActionCard, Chat, Desk, Message, Run, passage_draft_key};

    #[test]
    fn passage_draft_key_keeps_active_session_and_falls_back_to_article() {
        assert_eq!(
            passage_draft_key(Some("sess-1"), "art-1", Some("cap-1")),
            Some("chat/sess-1".into())
        );
        assert_eq!(
            passage_draft_key(None, "art-1", Some("cap-1")),
            Some("article/art-1/cap-1".into())
        );
        assert_eq!(passage_draft_key(None, "art-1", None), None);
    }

    #[test]
    fn companion_chat_polls_for_active_action_states_without_busy_run() {
        let make_chat = |run_state: Option<&str>, action_state: &str| Chat {
            scope_detail: String::new(),
            history_vault: None,
            history_notes: None,
            selection: None,
            recipient: None,
            id: "s1".into(),
            label: String::new(),
            title: String::new(),
            messages: vec![Message {
                model_name: None,
                role: "assistant".into(),
                text: String::new(),
                sources: vec![],
                actions: vec![ActionCard {
                    action_id: "a1".into(),
                    state: action_state.into(),
                    ..Default::default()
                }],
                candidates: vec![],
            }],
            full: false,
            active: run_state.map(|s| Run {
                recovery: None,
                can_stop: false,
                run_id: "r1".into(),
                state: s.into(),
                label: String::new(),
                detail: None,
            }),
            events: vec![],
        };
        assert!(Desk::chat_needs_poll(&make_chat(None, "confirmed")));
        assert!(Desk::chat_needs_poll(&make_chat(None, "queued")));
        assert!(Desk::chat_needs_poll(&make_chat(
            Some("completed"),
            "running"
        )));
        assert!(!Desk::chat_needs_poll(&make_chat(
            Some("completed"),
            "completed"
        )));
        assert!(!Desk::chat_needs_poll(&make_chat(
            None,
            "pending_confirmation"
        )));
        assert!(Desk::chat_needs_poll(&make_chat(
            Some("running"),
            "pending_confirmation"
        )));
    }
}
