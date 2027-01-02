use super::*;

impl Ui<'_, '_> {
    pub(super) fn scope_name(&self) -> String {
        if let Route::Restart { label, .. } = &self.d.route {
            return label.clone();
        }
        match self.d.ask_scope() {
            Some(AskScope::Capture { .. }) => return self.t("本篇收藏", "This Clip").into(),
            Some(AskScope::Session(_)) => {
                return self
                    .d
                    .current_chat()
                    .map(|c| c.label.clone())
                    .unwrap_or_else(|| self.t("当前对话", "Current Chat").into());
            }
            _ => {}
        }
        if let Some(tid) = self.d.route.topic() {
            return self
                .d
                .nav
                .topics
                .iter()
                .find(|t| t.id == tid)
                .map(|t| t.title.clone())
                .unwrap_or_else(|| self.t("所选专题", "Selected Topic").into());
        }
        self.t("全部收藏", "Library").into()
    }
    pub(super) fn title_text(&self) -> String {
        match &self.d.route {
            Route::Today(..) => self.t("今日选读", "Today").into(),
            Route::Notebook(..) => self.t("摘录本", "Notebook").into(),
            Route::Review(..) => self.t("回想原文", "Recall").into(),
            Route::Compare(..) => self.t("原文对照", "Compare").into(),
            Route::Shelf(Filter::All, Some(src), _) => self
                .d
                .nav
                .sources
                .iter()
                .find(|s| &s.id == src)
                .map(|s| s.title.clone())
                .unwrap_or_else(|| self.t("全部收藏", "Library").into()),
            Route::Shelf(Filter::All, None, _) => self.t("全部收藏", "Library").into(),
            Route::Shelf(Filter::Unread, _, _) => self.t("稍后阅读", "Unread").into(),
            Route::Shelf(Filter::Pinned, _, _) => self.t("置顶", "Pinned").into(),
            Route::Shelf(Filter::Topic(tid), _, _) => self
                .d
                .nav
                .topics
                .iter()
                .find(|t| &t.id == tid)
                .map(|t| t.title.clone())
                .unwrap_or_else(|| self.t("所选专题", "Selected Topic").into()),
            Route::Search(..) => self.t("搜索", "Search").into(),
            Route::History(..) => self.t("全部对话", "All Chats").into(),
            Route::Capture => self.t("新建收藏", "New Clip").into(),
            Route::Inbox(_) => self.t("订阅收件", "Feeds").into(),
            Route::Vault(..) => self.vault_label().to_owned(),
            Route::Browser(..) => self.t("浏览器剪藏", "Browser Clips").into(),
            Route::Updates(_) => self.t("合并收件", "Feeds Digest").into(),
            Route::Batch => self.t("批量收藏", "Batch Collect").into(),
            Route::NewChat | Route::Restart { .. } => self.t("新对话", "New Chat").into(),
            Route::Read(..) | Route::Beside(..) | Route::Surrounding(..) => match &self.d.page {
                Page::Article(a) => a.title.clone(),
                _ => self.t("阅读", "Reader").into(),
            },
            Route::Chat(_) => match &self.d.page {
                Page::Chat(c) => c.title.clone(),
                _ => self.t("对话", "Chat").into(),
            },
            Route::Settings(_) => self.t("AI 与用量", "AI & Usage").into(),
            Route::Activity(_) => self.t("整理进度", "Activity").into(),
        }
    }
    fn nav_row(
        &self,
        id: impl Into<ElementId>,
        icon: &str,
        text: &str,
        count: Option<usize>,
        route: Route,
    ) -> Stateful<Div> {
        let p = self.p;
        let selected = match (&route, &self.d.route) {
            (Route::Shelf(Filter::All, None, _), Route::Shelf(f, _, _))
                if !matches!(f, Filter::Topic(_)) =>
            {
                true
            }
            (Route::Shelf(f, s1, _), Route::Shelf(g, s2, _)) => f == g && s1 == s2,
            (Route::Today(..), Route::Today(..))
            | (Route::Inbox(_), Route::Inbox(_) | Route::Updates(_))
            | (Route::Browser(..), Route::Browser(..))
            | (Route::Notebook(..), Route::Notebook(..) | Route::Review(..) | Route::Compare(..))
            | (Route::Settings(_), Route::Settings(_))
            | (Route::Activity(_), Route::Activity(_)) => true,
            _ => route == self.d.route,
        };
        press(id, Act::Go(route), self.cx)
            .flex()
            .items_center()
            .w_full()
            .h(px(35.))
            .flex_shrink_0()
            .gap(px(10.))
            .px(px(10.))
            .rounded(px(9.))
            .border_1()
            .border_color(gpui::transparent_black())
            .when(selected, |e| {
                e.bg(rgb(if p.dark { p.hover } else { p.paper }))
                    .border_color(rgb(p.line))
            })
            .when(!selected, |e| e.hover(move |s| s.bg(rgb(p.hover))))
            .child(glyph(icon, 16., if selected { p.text } else { p.muted }))
            .child(
                type_size(13.5, if selected { p.text } else { p.ink })
                    .flex_1()
                    .truncate()
                    .child(text.to_owned())
                    .when(selected, |e| e.font_weight(FontWeight::MEDIUM)),
            )
            .when_some(count, |e, n| {
                e.child(type_size(12., p.hint).flex_shrink_0().child(n.to_string()))
            })
    }
    fn disabled_icon(&self, id: &'static str, name: &str, label: &'static str) -> Stateful<Div> {
        let p = self.p;
        div()
            .id(id)
            .size(px(29.))
            .rounded(px(7.))
            .flex()
            .items_center()
            .justify_center()
            .flex_shrink_0()
            .opacity(0.32)
            .cursor_default()
            .tooltip(move |w, cx| Tooltip::new(label).build(w, cx))
            .child(glyph(name, 16., p.ink))
    }
    pub(super) fn sidebar(&self) -> Div {
        let d = self.d;
        let p = self.p;
        let nav = &d.nav;
        let show_activity_pill = nav.active_tasks_count > 0
            || nav.pending_actions_count > 0
            || matches!(d.route, Route::Activity(_));
        let activity_pill_label = match (nav.active_tasks_count, nav.pending_actions_count) {
            (a, pend) if a > 0 && pend > 0 => match d.locale {
                UiLocale::ZhCn => format!("{a} 进行中 · {pend} 待确认"),
                UiLocale::EnUs => format!("{a} active · {pend} pending"),
            },
            (_, pend) if pend > 0 => match d.locale {
                UiLocale::ZhCn => format!("{pend} 项待确认"),
                UiLocale::EnUs => format!("{pend} pending"),
            },
            (a, _) if a > 0 => match d.locale {
                UiLocale::ZhCn => format!("{a} 项整理中"),
                UiLocale::EnUs => format!("{a} running"),
            },
            _ => self.t("整理进度", "Activity").to_owned(),
        };
        let activity_active = matches!(d.route, Route::Activity(_));
        let activity_accent = nav.pending_actions_count > 0 || nav.active_tasks_count > 0;
        let edition_badge = nav
            .features
            .edition_badge
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty());
        col()
            .w(px(self.side_w))
            .flex_shrink_0()
            .bg(rgb(p.side))
            .border_r_1()
            .border_color(rgb(p.line))
            .child(
                row()
                    .w_full()
                    .px(px(12.))
                    .h(px(52.))
                    .flex_shrink_0()
                    .gap(px(2.))
                    .child(fill().h_full().window_control_area(WindowControlArea::Drag))
                    .child(self.icon(
                        "side-hide",
                        "panel-left",
                        self.t("收起侧栏   ⌘B", "Hide Sidebar   ⌘B"),
                        Act::ToggleSide,
                    ))
                    .child(self.icon(
                        "find",
                        "search",
                        self.t("搜索   ⌘K", "Search   ⌘K"),
                        Act::Search,
                    ))
                    .child(self.icon(
                        "compose",
                        "square-pen",
                        self.t("新对话   ⇧⌘N", "New Chat   ⇧⌘N"),
                        Act::Go(Route::NewChat),
                    )),
            )
            .child(
                col()
                    .id("navigation")
                    .flex_1()
                    .min_h_0()
                    .overflow_y_scroll()
                    .px(px(10.))
                    .gap(px(2.))
                    .child(self.nav_row(
                        "today",
                        "sunrise",
                        self.t("今日选读", "Today"),
                        None,
                        Route::Today(0, 0),
                    ))
                    .child(self.nav_row(
                        "home",
                        "library-big",
                        self.t("全部收藏", "Library"),
                        Some(nav.total),
                        Route::home(),
                    ))
                    .child(self.nav_row(
                        "notebook",
                        "notebook-pen",
                        self.t("摘录本", "Notebook"),
                        Some(nav.notebook_count),
                        Route::notebook(),
                    ))
                    .child(self.nav_row(
                        "inbox",
                        "rss",
                        self.t("订阅收件", "Feeds"),
                        None,
                        Route::Inbox(None),
                    ))
                    .child(self.nav_row(
                        "browser",
                        "globe",
                        self.t("浏览器剪藏", "Browser Clips"),
                        None,
                        Route::Browser("all", 1, None),
                    ))
                    .child(
                        row()
                            .mt(px(18.))
                            .pl(px(11.))
                            .pr(px(3.))
                            .flex_shrink_0()
                            .child(title(12., p.hint).child(self.t("专题", "Topics")))
                            .child(fill())
                            .child(self.icon(
                                "add-topic",
                                "plus",
                                self.t("新建专题", "New Topic"),
                                Act::NewTopic,
                            )),
                    )
                    .children(nav.topics.iter().enumerate().map(|(i, t)| {
                        self.nav_row(
                            ("topic", i),
                            "folder",
                            &t.title,
                            Some(t.count),
                            Route::Shelf(Filter::Topic(t.id.clone()), None, 1),
                        )
                    }))
                    .when(nav.topics.is_empty(), |e| {
                        e.child(
                            press("create-topic", Act::NewTopic, self.cx)
                                .px(px(11.))
                                .py(px(5.))
                                .text_color(rgb(p.muted))
                                .child(self.t("创建第一个专题", "Create your first topic")),
                        )
                    })
                    .child(
                        row()
                            .mt(px(20.))
                            .pl(px(11.))
                            .pr(px(3.))
                            .flex_shrink_0()
                            .child(title(12., p.hint).child(self.t("最近对话", "Recent Chats")))
                            .child(fill())
                            .when(!nav.chats.is_empty(), |e| {
                                e.child(
                                    press(
                                        "chat-history",
                                        Act::Go(Route::History(String::new(), 1)),
                                        self.cx,
                                    )
                                    .px(px(6.))
                                    .py(px(3.))
                                    .rounded(px(6.))
                                    .hover(move |s| s.bg(rgb(p.hover)))
                                    .child(type_size(12., p.muted).child(self.t("全部", "All"))),
                                )
                            })
                            .child(self.icon(
                                "new-chat",
                                "plus",
                                self.t("新对话", "New Chat"),
                                Act::Go(Route::NewChat),
                            )),
                    )
                    .children(nav.chats.iter().enumerate().map(|(i, t)| {
                        self.nav_row(
                            ("chat", i),
                            "message-circle",
                            &t.title,
                            None,
                            Route::Chat(t.id.clone()),
                        )
                    }))
                    .when(nav.chats.is_empty(), |e| {
                        e.child(type_size(12.5, p.hint).px(px(11.)).py(px(5.)).child(
                            self.t("提问后，对话会保存在这里。", "Your chats will appear here."),
                        ))
                    }),
            )
            .when(show_activity_pill, |el| {
                let tip = self.t("整理进度   ⇧⌘A", "Activity   ⇧⌘A");
                el.child(
                    div().px(px(11.)).pb(px(6.)).flex_shrink_0().child(
                        press("activity", Act::Go(Route::Activity(1)), self.cx)
                            .flex()
                            .items_center()
                            .w_full()
                            .gap(px(7.))
                            .px(px(9.))
                            .py(px(5.))
                            .rounded(px(8.))
                            .border_1()
                            .border_color(rgb(if activity_active {
                                p.line
                            } else if activity_accent {
                                p.wash
                            } else {
                                p.line
                            }))
                            .bg(rgb(if activity_active {
                                if p.dark { p.hover } else { p.paper }
                            } else if activity_accent {
                                p.wash
                            } else {
                                p.soft
                            }))
                            .hover(move |s| s.opacity(0.9))
                            .tooltip(move |w, cx| Tooltip::new(tip).build(w, cx))
                            .child(glyph(
                                "activity",
                                13.5,
                                if activity_accent { p.accent } else { p.muted },
                            ))
                            .child(
                                type_size(12., if activity_accent { p.accent } else { p.ink })
                                    .flex_1()
                                    .truncate()
                                    .font_weight(FontWeight::MEDIUM)
                                    .child(activity_pill_label),
                            ),
                    ),
                )
            })
            .child(
                col()
                    .mx(px(11.))
                    .py(px(10.))
                    .gap(px(4.))
                    .border_t_1()
                    .border_color(rgb(p.line))
                    .flex_shrink_0()
                    .child(
                        row()
                            .w_full()
                            .child(fill().child({
                                let active = matches!(&self.d.route, Route::Settings(_));
                                press("usage", Act::OpenSettings(AiTab::Usage), self.cx)
                                    .flex()
                                    .items_center()
                                    .w_full()
                                    .h(px(35.))
                                    .flex_shrink_0()
                                    .gap(px(10.))
                                    .px(px(10.))
                                    .rounded(px(9.))
                                    .border_1()
                                    .border_color(gpui::transparent_black())
                                    .when(active, |e| {
                                        e.bg(rgb(if p.dark { p.hover } else { p.paper }))
                                            .border_color(rgb(p.line))
                                    })
                                    .when(!active, |e| e.hover(move |s| s.bg(rgb(p.hover))))
                                    .child(glyph(
                                        "chart-no-axes-column",
                                        16.,
                                        if active { p.text } else { p.muted },
                                    ))
                                    .child(
                                        type_size(13.5, if active { p.text } else { p.ink })
                                            .flex_1()
                                            .truncate()
                                            .child(self.t("AI 与用量", "AI & Usage"))
                                            .when(active, |e| e.font_weight(FontWeight::MEDIUM)),
                                    )
                            }))
                            .child(self.icon(
                                "appearance",
                                if p.dark { "sun" } else { "moon" },
                                self.t("切换深浅色", "Toggle Appearance"),
                                Act::Theme,
                            )),
                    )
                    .when_some(edition_badge, |el, badge| {
                        el.child(
                            row()
                                .px(px(10.))
                                .child(type_size(10.5, p.hint).truncate().child(badge.to_owned())),
                        )
                    }),
            )
    }
    pub(super) fn toolbar(&self, side: bool) -> Div {
        let d = self.d;
        let p = self.p;
        let back_disabled = d.past.is_empty() && d.panel.is_none();
        let forward_disabled = d.future.is_empty();
        row()
            .h(px(52.))
            .w_full()
            .gap(px(2.))
            .px(px(15.))
            .flex_shrink_0()
            .border_b_1()
            .border_color(rgb(p.line))
            .when(!side, |e| {
                e.pl(px(86.)).child(self.icon(
                    "side-open",
                    "panel-left",
                    self.t("切换侧栏   ⌘B", "Toggle Sidebar   ⌘B"),
                    Act::ToggleSide,
                ))
            })
            .child(if back_disabled {
                self.disabled_icon("back", "chevron-left", self.t("后退   ⌘[", "Back   ⌘["))
            } else {
                self.icon(
                    "back",
                    "chevron-left",
                    self.t("后退   ⌘[", "Back   ⌘["),
                    Act::Back,
                )
            })
            .child(if forward_disabled {
                self.disabled_icon(
                    "forward",
                    "chevron-right",
                    self.t("前进   ⌘]", "Forward   ⌘]"),
                )
            } else {
                self.icon(
                    "forward",
                    "chevron-right",
                    self.t("前进   ⌘]", "Forward   ⌘]"),
                    Act::Forward,
                )
            })
            .child(
                row()
                    .flex_1()
                    .h_full()
                    .gap(px(8.))
                    .px(px(9.))
                    .window_control_area(WindowControlArea::Drag)
                    .child(title(13., p.ink).truncate().child(self.title_text()))
                    .when(d.sample, |e| {
                        e.child(self.pill(self.t("体验库", "Sample"), p.muted, p.soft))
                    })
                    .when(d.in_session_sample, |e| {
                        e.child(self.button(
                            "exit-sample-vault",
                            self.t("返回我的资料库", "Back to My Library"),
                            Act::ExitSampleVault,
                            false,
                        ))
                    }),
            )
            .when(!side, |e| {
                e.child(self.icon(
                    "find-alt",
                    "search",
                    self.t("搜索   ⌘K", "Search   ⌘K"),
                    Act::Search,
                ))
                .child(self.icon(
                    "chat-alt",
                    "square-pen",
                    self.t("新对话   ⇧⌘N", "New Chat   ⇧⌘N"),
                    Act::Go(Route::NewChat),
                ))
            })
            .when_some(
                match &d.page {
                    Page::Chat(c) if !d.sample => Some(c),
                    _ => None,
                },
                |e, c| {
                    e.child(self.icon(
                        "restart",
                        "messages-square",
                        self.t(
                            "沿用当前资料范围，开始新对话",
                            "Start a new chat with this scope",
                        ),
                        Act::Go(Route::Restart {
                            session: c.id.clone(),
                            label: c.label.clone(),
                        }),
                    ))
                },
            )
            .child(self.icon(
                "refresh",
                "refresh-cw",
                self.t("刷新   ⌘R", "Refresh   ⌘R"),
                Act::Reload,
            ))
            .when(
                !matches!(d.route, Route::Capture | Route::Batch | Route::Shelf(..)),
                |e| {
                    e.child(self.icon(
                        "add",
                        "plus",
                        self.t("新建收藏   ⌘N", "New Clip   ⌘N"),
                        Act::Go(Route::Capture),
                    ))
                },
            )
    }
    pub(super) fn search_box(&self) -> Div {
        let p = self.p;
        row()
            .justify_center()
            .w_full()
            .pt(px(20.))
            .px(px(32.))
            .flex_shrink_0()
            .child(
                row()
                    .max_w(px(754.))
                    .w_full()
                    .h(px(46.))
                    .rounded(px(12.))
                    .gap(px(9.))
                    .px(px(14.))
                    .bg(rgb(p.soft))
                    .border_1()
                    .border_color(rgb(p.line))
                    .child(glyph("search", 18., p.muted))
                    .child(
                        fill().child(
                            Input::new(&self.d.search)
                                .appearance(false)
                                .cleanable(true)
                                .aria_label(if matches!(self.d.route, Route::History(..)) {
                                    self.t("搜索对话", "Search chats")
                                } else if matches!(self.d.route, Route::Notebook(..)) {
                                    self.t("搜索摘录和笔记", "Search clippings and notes")
                                } else {
                                    self.t("搜索收藏", "Search clips")
                                }),
                        ),
                    )
                    .when(self.d.route.topic().is_some(), |e| {
                        e.child(
                            self.pill(self.scope_name(), p.accent, p.wash)
                                .max_w(px(160.))
                                .audit_landmark("search-topic-pill"),
                        )
                    })
                    .audit_landmark("search-box"),
            )
    }
}
