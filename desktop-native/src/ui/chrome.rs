use super::*;

impl Ui<'_, '_> {
    pub(super) fn scope_name(&self) -> String {
        if let Route::Restart { label, .. } = &self.d.route {
            return label.clone();
        }
        match self.d.ask_scope() {
            Some(AskScope::Capture { .. }) => return "本篇收藏".into(),
            Some(AskScope::Session(_)) => {
                return self
                    .d
                    .current_chat()
                    .map(|c| c.label.clone())
                    .unwrap_or_else(|| "当前对话".into());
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
                .unwrap_or_else(|| "所选专题".into());
        }
        "全部收藏".into()
    }
    pub(super) fn title_text(&self) -> String {
        match &self.d.route {
            Route::Today(..) => "今日选读".into(),
            Route::Notebook(..) => "摘录本".into(),
            Route::Review(..) => "回想原文".into(),
            Route::Compare(..) => "原文对照".into(),
            Route::Shelf(Filter::All, Some(src), _) => self
                .d
                .nav
                .sources
                .iter()
                .find(|s| &s.id == src)
                .map(|s| s.title.clone())
                .unwrap_or_else(|| "全部收藏".into()),
            Route::Shelf(Filter::All, None, _) => "全部收藏".into(),
            Route::Shelf(Filter::Unread, _, _) => "稍后阅读".into(),
            Route::Shelf(Filter::Pinned, _, _) => "置顶".into(),
            Route::Shelf(Filter::Topic(tid), _, _) => self
                .d
                .nav
                .topics
                .iter()
                .find(|t| &t.id == tid)
                .map(|t| t.title.clone())
                .unwrap_or_else(|| "所选专题".into()),
            Route::Search(..) => "搜索".into(),
            Route::History(..) => "全部对话".into(),
            Route::Capture => "新建收藏".into(),
            Route::Inbox(_) => "订阅收件".into(),
            Route::Vault(..) => self.vault_label().to_owned(),
            Route::Browser(..) => "浏览器剪藏".into(),
            Route::Updates(_) => "合并收件".into(),
            Route::Batch => "批量收藏".into(),
            Route::NewChat | Route::Restart { .. } => "新对话".into(),
            Route::Read(..) | Route::Beside(..) | Route::Surrounding(..) => match &self.d.page {
                Page::Article(a) => a.title.clone(),
                _ => "阅读".into(),
            },
            Route::Chat(_) => match &self.d.page {
                Page::Chat(c) => c.title.clone(),
                _ => "对话".into(),
            },
            Route::Settings(_) => "AI 与用量".into(),
            Route::Activity(_) => "整理进度".into(),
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
    pub(super) fn sidebar(&self) -> Div {
        let d = self.d;
        let p = self.p;
        let nav = &d.nav;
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
                    .child(self.icon("side-hide", "panel-left", "收起侧栏   ⌘B", Act::ToggleSide))
                    .child(self.icon("find", "search", "搜索   ⌘K", Act::Search))
                    .child(self.icon(
                        "compose",
                        "square-pen",
                        "新对话   ⇧⌘N",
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
                    .child(self.nav_row("today", "sunrise", "今日选读", None, Route::Today(0, 0)))
                    .child(self.nav_row(
                        "home",
                        "library-big",
                        "全部收藏",
                        Some(nav.total),
                        Route::home(),
                    ))
                    .child(self.nav_row(
                        "unread",
                        "book-open",
                        "稍后阅读",
                        Some(nav.unread),
                        Route::Shelf(Filter::Unread, None, 1),
                    ))
                    .child(self.nav_row(
                        "pinned",
                        "pin",
                        "置顶",
                        Some(nav.pinned),
                        Route::Shelf(Filter::Pinned, None, 1),
                    ))
                    .child(self.nav_row(
                        "notebook",
                        "notebook-pen",
                        "摘录本",
                        Some(nav.notebook_count),
                        Route::notebook(),
                    ))
                    .child(self.nav_row("inbox", "rss", "订阅收件", None, Route::Inbox(None)))
                    .child(self.nav_row(
                        "browser",
                        "globe",
                        "浏览器剪藏",
                        None,
                        Route::Browser("all", 1, None),
                    ))
                    .child(self.nav_row(
                        "activity",
                        "activity",
                        "整理进度",
                        (nav.pending_actions_count > 0).then_some(nav.pending_actions_count),
                        Route::Activity(1),
                    ))
                    .when(nav.pending_actions_count > 0, |e| {
                        e.child(
                            press("pending-badge-banner", Act::Go(Route::Activity(1)), self.cx)
                                .mx(px(4.))
                                .px(px(9.))
                                .py(px(5.))
                                .rounded(px(8.))
                                .bg(rgb(p.wash))
                                .hover(move |s| s.opacity(0.88))
                                .child(
                                    type_size(11.5, p.accent)
                                        .font_weight(FontWeight::MEDIUM)
                                        .child(format!(
                                            "{} 项操作待确认 →",
                                            nav.pending_actions_count
                                        )),
                                ),
                        )
                    })
                    .when(!nav.sources.is_empty(), |e| {
                        e.child(
                            row()
                                .mt(px(16.))
                                .pl(px(11.))
                                .pr(px(3.))
                                .flex_shrink_0()
                                .child(title(12., p.hint).child("按来源")),
                        )
                        .children(nav.sources.iter().enumerate().map(|(i, s)| {
                            let active = matches!(
                                &self.d.route,
                                Route::Shelf(Filter::All, Some(cur), _) if cur == &s.id
                            );
                            let target = if active {
                                Route::home()
                            } else {
                                Route::Shelf(Filter::All, Some(s.id.clone()), 1)
                            };
                            let (fg, _) = self.source_palette(&s.id);
                            press(("source-nav", i), Act::Go(target), self.cx)
                                .flex()
                                .items_center()
                                .w_full()
                                .h(px(32.))
                                .flex_shrink_0()
                                .gap(px(9.))
                                .px(px(10.))
                                .rounded(px(8.))
                                .border_1()
                                .border_color(gpui::transparent_black())
                                .when(active, |e| {
                                    e.bg(rgb(if p.dark { p.hover } else { p.paper }))
                                        .border_color(rgb(p.line))
                                })
                                .when(!active, |e| e.hover(move |st| st.bg(rgb(p.hover))))
                                .child(self.brand_glyph(&s.id, 13.5, fg))
                                .child(
                                    type_size(13., if active { p.text } else { p.ink })
                                        .flex_1()
                                        .truncate()
                                        .child(if s.id == "x" && s.title == "X" {
                                            "动态帖".to_owned()
                                        } else {
                                            s.title.clone()
                                        })
                                        .when(active, |e| e.font_weight(FontWeight::MEDIUM)),
                                )
                                .child(
                                    type_size(11.5, p.hint)
                                        .flex_shrink_0()
                                        .child(s.count.to_string()),
                                )
                        }))
                    })
                    .child(
                        row()
                            .mt(px(18.))
                            .pl(px(11.))
                            .pr(px(3.))
                            .flex_shrink_0()
                            .child(title(12., p.hint).child("专题"))
                            .child(fill())
                            .child(self.icon("add-topic", "plus", "新建专题", Act::NewTopic)),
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
                                .child("创建第一个专题"),
                        )
                    })
                    .child(
                        row()
                            .mt(px(20.))
                            .pl(px(11.))
                            .pr(px(3.))
                            .flex_shrink_0()
                            .child(title(12., p.hint).child("最近对话"))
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
                                    .child(type_size(12., p.muted).child("全部")),
                                )
                            })
                            .child(self.icon(
                                "new-chat",
                                "plus",
                                "新对话",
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
                        e.child(
                            type_size(12.5, p.hint)
                                .px(px(11.))
                                .py(px(5.))
                                .child("提问后，对话会保存在这里。"),
                        )
                    }),
            )
            .child(
                row()
                    .mx(px(11.))
                    .py(px(11.))
                    .border_t_1()
                    .border_color(rgb(p.line))
                    .flex_shrink_0()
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
                                    .child("AI 与用量")
                                    .when(active, |e| e.font_weight(FontWeight::MEDIUM)),
                            )
                    }))
                    .child(self.icon(
                        "appearance",
                        if p.dark { "sun" } else { "moon" },
                        "切换深浅色",
                        Act::Theme,
                    )),
            )
    }
    pub(super) fn toolbar(&self, side: bool) -> Div {
        let d = self.d;
        let p = self.p;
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
                    "切换侧栏   ⌘B",
                    Act::ToggleSide,
                ))
            })
            .child(
                self.icon("back", "chevron-left", "后退   ⌘[", Act::Back)
                    .when(d.past.is_empty() && d.panel.is_none(), |e| {
                        e.opacity(0.32).cursor_default()
                    }),
            )
            .child(
                self.icon("forward", "chevron-right", "前进   ⌘]", Act::Forward)
                    .when(d.future.is_empty(), |e| e.opacity(0.32).cursor_default()),
            )
            .child(
                row()
                    .flex_1()
                    .h_full()
                    .gap(px(8.))
                    .px(px(9.))
                    .window_control_area(WindowControlArea::Drag)
                    .child(title(13., p.ink).truncate().child(self.title_text()))
                    .when(d.sample, |e| e.child(self.pill("体验库", p.muted, p.soft)))
                    .when(d.in_session_sample, |e| {
                        e.child(self.button(
                            "exit-sample-vault",
                            "返回我的资料库",
                            Act::ExitSampleVault,
                            false,
                        ))
                    }),
            )
            .when(!side, |e| {
                e.child(self.icon("find-alt", "search", "搜索   ⌘K", Act::Search))
                    .child(self.icon(
                        "chat-alt",
                        "square-pen",
                        "新对话   ⇧⌘N",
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
                        "沿用当前资料范围，开始新对话",
                        Act::Go(Route::Restart {
                            session: c.id.clone(),
                            label: c.label.clone(),
                        }),
                    ))
                },
            )
            .child(self.icon("refresh", "refresh-cw", "刷新   ⌘R", Act::Reload))
            .when(
                !matches!(d.route, Route::Capture | Route::Batch | Route::Shelf(..)),
                |e| e.child(self.icon("add", "plus", "新建收藏   ⌘N", Act::Go(Route::Capture))),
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
                                    "搜索对话"
                                } else if matches!(self.d.route, Route::Notebook(..)) {
                                    "搜索摘录和笔记"
                                } else {
                                    "搜索收藏"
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
