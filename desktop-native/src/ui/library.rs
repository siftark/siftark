use super::*;

impl Ui<'_, '_> {
    fn list_header(&self, n: usize, unit: &str) -> Div {
        row()
            .mb(px(17.))
            .mt(px(3.))
            .gap(px(11.))
            .w_full()
            .child(title(25., self.p.text).truncate().child(self.title_text()))
            .child(
                type_size(13., self.p.hint)
                    .flex_shrink_0()
                    .mt(px(6.))
                    .child(format!("{n} {unit}")),
            )
            .child(fill())
    }
    pub(super) fn pages<T>(&self, l: &Listing<T>, route: impl Fn(usize) -> Route) -> Div {
        let p = self.p;
        row()
            .mt(px(17.))
            .justify_center()
            .gap(px(12.))
            .flex_shrink_0()
            .when(l.pages > 1, |e| {
                e.when(l.page > 1, |e| {
                    e.child(self.button("prev", "上一页", Act::Go(route(l.page - 1)), false))
                })
                .child(type_size(13., p.muted).child(format!("{} / {}", l.page, l.pages)))
                .when(l.page < l.pages, |e| {
                    e.child(self.button("next", "下一页", Act::Go(route(l.page + 1)), false))
                })
            })
    }
    fn source_filter_bar(&self, filter: &Filter, active_source: Option<&str>) -> AnyElement {
        let p = self.p;
        if self.d.nav.sources.is_empty() {
            return div().into_any_element();
        }
        let chip = |id: ElementId, label: String, src: Option<&str>, selected: bool| {
            let target = Route::Shelf(filter.clone(), src.map(str::to_owned), 1);
            let fg = src.map(|s| self.source_palette(s).0).unwrap_or(p.text);
            press(id, Act::Go(target), self.cx)
                .flex()
                .items_center()
                .flex_shrink_0()
                .gap(px(3.5))
                .h(px(24.))
                .px(px(6.5))
                .rounded(px(7.))
                .border_1()
                .border_color(rgb(if selected { p.accent } else { p.line }))
                .bg(rgb(if selected {
                    if p.dark { p.wash } else { p.paper }
                } else {
                    p.paper
                }))
                .hover(move |s| s.bg(rgb(p.hover)))
                .when_some(src, |e, s| e.child(self.brand_glyph(s, 10.5, fg)))
                .child(
                    div()
                        .text_size(px(11.))
                        .line_height(px(14.))
                        .font_weight(if selected {
                            FontWeight::MEDIUM
                        } else {
                            FontWeight::NORMAL
                        })
                        .text_color(rgb(if selected { p.text } else { p.muted }))
                        .child(label),
                )
        };
        row()
            .id("source-filter-bar")
            .w_full()
            .overflow_x_scroll()
            .gap(px(4.))
            .mb(px(10.))
            .pb(px(2.))
            .child(chip(
                "source-chip-all".into(),
                "全部".into(),
                None,
                active_source.is_none(),
            ))
            .children(self.d.nav.sources.iter().enumerate().map(|(i, s)| {
                let hide_x = s.id == "x" && s.title == "X";
                chip(
                    ("source-chip", i).into(),
                    if hide_x {
                        String::new()
                    } else {
                        s.title.clone()
                    },
                    Some(s.id.as_str()),
                    active_source == Some(s.id.as_str()),
                )
            }))
            .into_any_element()
    }
    fn shelf_combo_filters(&self) -> Div {
        let p = self.p;
        let sort_label = match (self.d.shelf_sort, self.d.shelf_order) {
            ("created", "asc") => "最早收藏",
            ("captured", "desc") => "最近抓存",
            ("title", "asc") => "标题 A–Z",
            _ => "最新收藏",
        };
        let next_sort = match (self.d.shelf_sort, self.d.shelf_order) {
            ("created", "desc") => ("created", "asc"),
            ("created", "asc") => ("captured", "desc"),
            ("captured", "desc") => ("title", "asc"),
            _ => ("created", "desc"),
        };
        let chip = |id: &'static str, label: String, active: bool, act: Act| {
            press(id, act, self.cx)
                .flex()
                .items_center()
                .flex_shrink_0()
                .h(px(22.))
                .px(px(7.))
                .rounded(px(6.))
                .border_1()
                .border_color(rgb(if active { p.accent } else { p.line }))
                .bg(rgb(if active {
                    if p.dark { p.wash } else { p.paper }
                } else {
                    p.soft
                }))
                .text_size(px(11.))
                .text_color(rgb(if active { p.accent } else { p.muted }))
                .child(label)
        };
        row()
            .gap(px(5.))
            .flex_wrap()
            .mb(px(8.))
            .child(chip(
                "combo-unread",
                "仅未读".into(),
                self.d.shelf_unread,
                Act::ToggleShelfUnread,
            ))
            .child(chip(
                "combo-pinned",
                "仅置顶".into(),
                self.d.shelf_pinned,
                Act::ToggleShelfPinned,
            ))
            .child(chip(
                "combo-sort",
                format!("排序：{sort_label}"),
                self.d.shelf_sort != "created" || self.d.shelf_order != "desc",
                Act::SetShelfSort(next_sort.0, next_sort.1),
            ))
            .when_some(self.d.shelf_tag.as_ref(), |r, t| {
                r.child(chip(
                    "combo-tag-clear",
                    format!("标签：{t} ×"),
                    true,
                    Act::SetShelfTag(None),
                ))
            })
    }

    fn search_filter_chips(&self) -> Div {
        let p = self.p;
        let rs = self.d.search_read_status;
        row()
            .gap(px(5.))
            .flex_wrap()
            .mb(px(10.))
            .child(self.button(
                "search-filter-all",
                "全部",
                Act::SetSearchReadFilter(None),
                rs.is_none(),
            ))
            .child(self.button(
                "search-filter-unread",
                "未读",
                Act::SetSearchReadFilter(Some("unread")),
                rs == Some("unread"),
            ))
            .child(self.button(
                "search-filter-read",
                "已读",
                Act::SetSearchReadFilter(Some("read")),
                rs == Some("read"),
            ))
            .when_some(self.d.search_tag.as_ref(), |r, t| {
                r.child(self.button(
                    "search-filter-tag-clear",
                    format!("标签：{t} ×"),
                    Act::SetSearchTagFilter(None),
                    true,
                ))
            })
            .child(fill())
            .child(
                press(
                    "search-settings-link",
                    Act::OpenSettings(AiTab::General),
                    self.cx,
                )
                .child(type_size(11.5, p.muted).child("搜索与模型设置")),
            )
    }

    fn magazine_card(&self, i: usize, item: &Entry, split_mode: bool) -> Stateful<Div> {
        let p = self.p;
        let selected = split_mode
            && self
                .d
                .split_selected
                .as_ref()
                .is_some_and(|sel| sel.id == item.id);
        let source_kind = if item.source_kind.is_empty() {
            if item.kind == "post" {
                "x"
            } else if item.kind == "image" {
                "image"
            } else {
                "web"
            }
        } else {
            item.source_kind.as_str()
        };
        let badge_label = if item.source_label.is_empty() {
            item.host.as_str()
        } else {
            item.source_label.as_str()
        };
        let display_headline = if item.headline.is_empty() {
            item.title.as_str()
        } else {
            item.headline.as_str()
        };
        let byline = if source_kind == "image" {
            item.author.as_deref().unwrap_or("本地图片")
        } else {
            item.author.as_deref().unwrap_or(item.host.as_str())
        };
        let excerpt_raw = item.excerpt.trim();
        let headline_trimmed = display_headline.trim();
        let excerpt_text = if excerpt_raw.is_empty()
            || (source_kind == "image" && excerpt_raw == "本地图片")
            || excerpt_raw == headline_trimmed
        {
            ""
        } else if source_kind == "x" {
            let prefix = headline_trimmed.trim_end_matches('…');
            let rest = if let Some(after) = excerpt_raw.strip_prefix(prefix) {
                after.trim_start_matches([' ', '…', '。', '，', ',', '.', '、', '·'])
            } else {
                ""
            };
            if rest.chars().count() > 6 {
                rest
            } else if headline_trimmed.starts_with(excerpt_raw) || excerpt_raw.starts_with(prefix) {
                ""
            } else {
                excerpt_raw
            }
        } else {
            excerpt_raw
        };
        let target = Target {
            id: item.id.clone(),
            capture: item.capture.clone(),
            doc: None,
        };
        let truncate_chars = |raw: &str, max_chars: usize| -> String {
            if raw.chars().count() <= max_chars {
                return raw.to_owned();
            }
            let mut out: String = raw.chars().take(max_chars.saturating_sub(1)).collect();
            out.push('…');
            out
        };
        let card_headline = truncate_chars(display_headline, if split_mode { 38 } else { 64 });
        let card_excerpt = truncate_chars(excerpt_text, if split_mode { 56 } else { 96 });
        let action = if split_mode {
            Act::SelectCard(target)
        } else {
            Act::Go(Route::Read(target, None))
        };
        press(("entry", i), action, self.cx)
            .flex()
            .flex_col()
            .w_full()
            .flex_shrink_0()
            .gap(px(8.))
            .p(px(12.))
            .rounded(px(12.))
            .bg(rgb(p.paper))
            .border_1()
            .border_color(rgb(if selected { p.accent } else { p.line }))
            .when(selected, |e| e.shadow_sm())
            .when(!selected, |e| e.hover(move |s| s.border_color(rgb(p.hint))))
            .child(
                row()
                    .w_full()
                    .gap(px(8.))
                    .child(self.avatar_badge(
                        item.avatar.as_deref(),
                        item.author.as_deref(),
                        source_kind,
                        24.,
                    ))
                    .child(
                        col()
                            .flex_1()
                            .gap(px(0.))
                            .child(
                                div()
                                    .text_size(px(12.5))
                                    .line_height(px(16.))
                                    .font_weight(FontWeight::MEDIUM)
                                    .text_color(rgb(p.text))
                                    .truncate()
                                    .child(byline.to_owned()),
                            )
                            .when_some(
                                item.handle.as_deref().filter(|h| !byline.contains(*h)),
                                |e, h| {
                                    e.child(
                                        div()
                                            .text_size(px(11.))
                                            .line_height(px(14.))
                                            .text_color(rgb(p.hint))
                                            .truncate()
                                            .child(format!("@{h}")),
                                    )
                                },
                            ),
                    )
                    .when(source_kind != "image" || byline != badge_label, |e| {
                        e.child(self.source_chip(source_kind, badge_label))
                    })
                    .when(item.pinned, |e| e.child(glyph("pin", 12., p.accent)))
                    .when(!item.read, |e| {
                        e.child(
                            div()
                                .size(px(6.))
                                .rounded_full()
                                .bg(rgb(p.accent))
                                .flex_shrink_0(),
                        )
                    }),
            )
            .child(
                div()
                    .w_full()
                    .text_size(px(14.5))
                    .line_height(px(21.))
                    .font_weight(FontWeight::SEMIBOLD)
                    .text_color(rgb(p.text))
                    .line_clamp(2)
                    .text_ellipsis()
                    .child(card_headline),
            )
            .when(!excerpt_text.is_empty(), |e| {
                e.child(
                    type_size(12.5, p.muted)
                        .w_full()
                        .line_height(px(18.5))
                        .line_clamp(2)
                        .text_ellipsis()
                        .child(card_excerpt),
                )
            })
            .when_some(item.thumbnail.as_ref(), |e, thumb_path| {
                let is_video = item.kind == "video";
                let thumb_h = card_thumbnail_height(is_video, split_mode, self.stream_w);
                let fit = if item.thumbnail_contain {
                    ObjectFit::Contain
                } else {
                    ObjectFit::Cover
                };
                e.child(
                    row()
                        .relative()
                        .justify_center()
                        .w_full()
                        .when(is_video && !split_mode, |el| el.max_w(px(360.)))
                        .h(px(thumb_h))
                        .rounded(px(8.))
                        .overflow_hidden()
                        .bg(rgb(p.media_bg))
                        .border_1()
                        .border_color(rgb(p.line))
                        .child(
                            img(std::path::PathBuf::from(thumb_path))
                                .when(!item.thumbnail_contain, |el| el.w_full())
                                .when(item.thumbnail_contain, |el| el.max_w_full())
                                .h(px(thumb_h))
                                .rounded(px(8.))
                                .object_fit(fit)
                                .with_fallback(|| div().into_any_element()),
                        )
                        .when(item.media_count > 1, |frame| {
                            frame.child(
                                div()
                                    .absolute()
                                    .right(px(6.))
                                    .bottom(px(6.))
                                    .px(px(6.))
                                    .py(px(1.5))
                                    .rounded(px(5.))
                                    .bg(rgba(0x14151bcc))
                                    .text_size(px(10.5))
                                    .text_color(rgb(0xf3f3f5))
                                    .child(format!("{} 图", item.media_count)),
                            )
                        }),
                )
            })
            .child(
                row()
                    .w_full()
                    .gap(px(6.))
                    .child(
                        type_size(11.5, p.hint)
                            .flex_shrink_0()
                            .child(item.date.clone()),
                    )
                    .when(item.reply_count > 0, |e| {
                        e.child(type_size(11.5, p.hint).child("·")).child(
                            type_size(11.5, p.muted)
                                .flex_shrink_0()
                                .child(format!("{} 条作者回复", item.reply_count)),
                        )
                    })
                    .child(fill())
                    .when(!item.status_label.is_empty(), |e| {
                        let (ink, bg) = match item.status.as_str() {
                            "working" | "running" | "queued" => (p.accent, p.wash),
                            "failed" | "error" => (p.error, p.soft),
                            "waiting"
                            | "pending"
                            | "awaiting_authorization"
                            | "needs_content"
                            | "needs_reparse"
                            | "partial" => (p.amber, p.soft),
                            _ => (p.muted, p.soft),
                        };
                        e.child(
                            div()
                                .px(px(5.5))
                                .py(px(1.))
                                .rounded(px(5.))
                                .bg(rgb(bg))
                                .text_size(px(10.5))
                                .text_color(rgb(ink))
                                .flex_shrink_0()
                                .max_w(px(120.))
                                .truncate()
                                .child(item.status_label.clone()),
                        )
                    })
                    .when(
                        !self.d.sample && self.d.nav.features.vault_enabled && item.x_bookmark,
                        |e| {
                            e.child(
                                div()
                                    .px(px(5.5))
                                    .py(px(1.))
                                    .rounded(px(5.))
                                    .bg(rgb(p.soft))
                                    .text_size(px(10.5))
                                    .text_color(rgb(p.muted))
                                    .flex_shrink_0()
                                    .child("深度资料"),
                            )
                        },
                    )
                    .when(item.summary, |e| e.child(glyph("sparkles", 11.5, p.muted))),
            )
            .when(
                !item.status_label.is_empty()
                    && (matches!(
                        item.status.as_str(),
                        "working" | "waiting" | "failed" | "running" | "queued"
                    ) || item.progress.is_some()),
                |e| {
                    let tone = match item.status.as_str() {
                        "working" | "running" | "queued" => p.accent,
                        "failed" | "error" => p.error,
                        _ => p.amber,
                    };
                    e.child(self.progress_bar(item.progress, tone, 3.))
                },
            )
    }
    fn shelf_empty(&self, filter: &Filter, source: Option<&str>) -> Div {
        if source.is_some() {
            return self.empty(
                "filter",
                "这个来源下还没有收藏",
                "可以切换其他来源，或点「全部」查看全部内容。",
            );
        }
        match filter {
            Filter::All => col()
                .w_full()
                .items_center()
                .gap(px(14.))
                .child(self.empty(
                    "bookmark-plus",
                    "把值得再读的内容留在这里",
                    "用 ⌘N 收藏链接、图片或本地文件，或先打开内置示例库体验完整工作流。",
                ))
                .when(!self.d.sample, |e| {
                    e.child(
                        row()
                            .flex_wrap()
                            .justify_center()
                            .gap(px(8.))
                            .child(self.button(
                                "open-sample-vault",
                                "体验内置示例库",
                                Act::OpenSampleVault,
                                true,
                            ))
                            .when(self.d.sample_partial_error, |r| {
                                r.child(self.button(
                                    "reset-sample-vault",
                                    "重置体验库目录",
                                    Act::ResetSampleVault,
                                    false,
                                ))
                            })
                            .child(self.button(
                                "empty-collect",
                                "新建收藏",
                                Act::Go(Route::Capture),
                                false,
                            ))
                            .child(self.button(
                                "empty-mcp",
                                "连接 AI 助手 (MCP)",
                                Act::OpenMcpSetup,
                                false,
                            )),
                    )
                }),
            Filter::Topic(_) => self.empty(
                "folder-open",
                "这个专题还没有收藏",
                "打开一篇收藏，点右侧文件夹，把它加入专题。",
            ),
            Filter::Unread => self.empty(
                "book-open-check",
                "已读完",
                "新收藏和标为未读的资料会出现在这里。",
            ),
            Filter::Pinned => self.empty(
                "pin",
                "还没有置顶",
                "在阅读时点击图钉，常用内容就会放在最前面。",
            ),
        }
    }
    pub(super) fn shelf_stream(&self, l: &Listing<Entry>) -> Div {
        let Route::Shelf(filter, source, _) = &self.d.route else {
            unreachable!()
        };
        let p = self.p;
        col()
            .w_full()
            .px(px(14.))
            .pt(px(16.))
            .pb(px(22.))
            .flex_shrink_0()
            .child(
                row()
                    .w_full()
                    .gap(px(8.))
                    .mb(px(10.))
                    .child(title(17., p.text).truncate().child(self.title_text()))
                    .child(
                        type_size(12., p.hint)
                            .flex_shrink_0()
                            .child(format!("{} 条", l.total)),
                    )
                    .child(fill())
                    .when(self.d.route.topic().is_some() && l.total > 0, |e| {
                        e.child(self.icon(
                            "export-topic",
                            "download",
                            "导出专题",
                            Act::OpenExport(false),
                        ))
                    })
                    .child(self.button("collect", "＋ 收藏", Act::Go(Route::Capture), true)),
            )
            .child(self.source_filter_bar(filter, source.as_deref()))
            .when(
                self.d.route.topic().is_some()
                    || self.d.shelf_unread
                    || self.d.shelf_pinned
                    || self.d.shelf_sort != "created"
                    || self.d.shelf_order != "desc"
                    || self.d.shelf_tag.is_some(),
                |el| el.child(self.shelf_combo_filters()),
            )
            .when(l.items.is_empty(), |el| {
                el.child(self.shelf_empty(filter, source.as_deref()))
            })
            .child(
                col().w_full().gap(px(9.)).children(
                    l.items
                        .iter()
                        .enumerate()
                        .map(|(i, item)| self.magazine_card(i, item, true)),
                ),
            )
            .child(self.pages(l, |n| Route::Shelf(filter.clone(), source.clone(), n)))
    }
    pub(super) fn shelf(&self, l: &Listing<Entry>) -> Div {
        let Route::Shelf(filter, source, _) = &self.d.route else {
            unreachable!()
        };
        self.column()
            .child(
                self.list_header(l.total, "条")
                    .when(self.d.route.topic().is_some() && l.total > 0, |e| {
                        e.child(self.icon(
                            "export-topic",
                            "download",
                            "导出专题",
                            Act::OpenExport(false),
                        ))
                    })
                    .child(self.button("collect", "＋  收藏", Act::Go(Route::Capture), true)),
            )
            .child(self.source_filter_bar(filter, source.as_deref()))
            .when(
                self.d.route.topic().is_some()
                    || self.d.shelf_unread
                    || self.d.shelf_pinned
                    || self.d.shelf_sort != "created"
                    || self.d.shelf_order != "desc"
                    || self.d.shelf_tag.is_some(),
                |el| el.child(self.shelf_combo_filters()),
            )
            .when(l.items.is_empty(), |el| {
                el.child(self.shelf_empty(filter, source.as_deref()))
            })
            .child(
                col().w_full().gap(px(10.)).children(
                    l.items
                        .iter()
                        .enumerate()
                        .map(|(i, item)| self.magazine_card(i, item, false)),
                ),
            )
            .child(self.pages(l, |n| Route::Shelf(filter.clone(), source.clone(), n)))
    }
    fn marked(&self, text: &str, query: &str) -> StyledText {
        let plain = StyledText::new(text.to_owned());
        if query.is_empty() {
            return plain;
        }
        // SQLite lower() folds ASCII only, so offsets stay UTF-8 byte offsets.
        plain.with_highlights(
            text.to_ascii_lowercase()
                .match_indices(&query.to_ascii_lowercase())
                .map(|(start, word)| {
                    (
                        start..start + word.len(),
                        HighlightStyle {
                            background_color: Some(rgb(self.p.quote).into()),
                            color: Some(rgb(self.p.text).into()),
                            ..Default::default()
                        },
                    )
                }),
        )
    }

    pub(super) fn history(&self, list: &Listing<ConversationEntry>) -> Div {
        let Route::History(query, _) = &self.d.route else {
            unreachable!()
        };
        let p = self.p;
        self.column()
            .child(self.list_header(list.total, "段").child(self.button(
                "start-chat",
                "＋  新对话",
                Act::Go(Route::NewChat),
                true,
            )))
            .when(list.items.is_empty(), |e| {
                e.child(if query.is_empty() {
                    self.empty(
                        "message-circle",
                        "还没有对话",
                        "提问后可以在这里继续，也可以从一篇收藏开始。",
                    )
                } else {
                    self.empty(
                        "search",
                        "没有找到相关对话",
                        "可以试试问题、回答或专题里的一小段文字。",
                    )
                })
            })
            .children(list.items.iter().enumerate().map(|(i, item)| {
                let state = match item.state.as_deref() {
                    Some("queued" | "running") => Some(("回答中", p.accent)),
                    Some("cancelled") => Some(("已停止", p.muted)),
                    Some("failed" | "interrupted") => Some(("未完成", p.amber)),
                    _ => None,
                };
                press(
                    ("past-chat", i),
                    Act::Go(Route::Chat(item.id.clone())),
                    self.cx,
                )
                .flex()
                .items_start()
                .gap(px(14.))
                .flex_shrink_0()
                .mx(px(-11.))
                .px(px(11.))
                .py(px(16.))
                .border_b_1()
                .border_color(rgb(p.line))
                .hover(move |e| e.bg(rgb(p.hover)))
                .child(glyph("message-circle", 17., p.muted).mt(px(3.)))
                .child(
                    col()
                        .flex_1()
                        .gap(px(5.))
                        .child(
                            row()
                                .gap(px(7.))
                                .child(
                                    title(15., p.text)
                                        .truncate()
                                        .flex_1()
                                        .child(self.marked(&item.title, query)),
                                )
                                .when_some(state, |e, (name, color)| {
                                    e.child(type_size(12., color).flex_shrink_0().child(name))
                                })
                                .child(
                                    type_size(12., p.hint)
                                        .flex_shrink_0()
                                        .child(item.date.clone()),
                                ),
                        )
                        .when(!item.excerpt.is_empty(), |e| {
                            e.child(
                                type_size(13.5, p.muted)
                                    .w_full()
                                    .line_clamp(2)
                                    .child(self.marked(&item.excerpt, query)),
                            )
                        })
                        .child(
                            type_size(12., p.hint)
                                .w_full()
                                .truncate()
                                .child(self.marked(&item.label, query)),
                        ),
                )
            }))
            .child(self.pages(list, |n| Route::History(query.clone(), n)))
    }

    pub(super) fn hits(&self, h: &Hits) -> Div {
        let p = self.p;
        let Route::Search(q, topic, _, mode) = &self.d.route else {
            unreachable!()
        };
        let semantic = *mode == SearchMode::Semantic;
        let next = if semantic {
            SearchMode::Keyword
        } else {
            SearchMode::Semantic
        };
        let status = if semantic && h.mode.starts_with("hybrid_") {
            "本地语义与关键词"
        } else if semantic {
            "语义索引未参与，仅显示关键词"
        } else {
            "关键词"
        };
        self.column()
            .child(
                row()
                    .gap(px(8.))
                    .mb(px(9.))
                    .child(
                        type_size(13., p.muted)
                            .flex_shrink_0()
                            .child(format!("{} 处匹配", h.total)),
                    )
                    .when(!self.d.sample, |e| {
                        e.child(type_size(12.5, p.muted).truncate().child(status))
                            .when(semantic && !h.mode.starts_with("hybrid_"), |r| {
                                r.child(
                                    press(
                                        "search-semantic-setup",
                                        Act::OpenSettings(AiTab::General),
                                        self.cx,
                                    )
                                    .child(
                                        type_size(12., p.accent)
                                            .flex_shrink_0()
                                            .child("去下载/重建索引 →"),
                                    ),
                                )
                            })
                            .child(fill())
                            .child(self.button(
                                "search-mode",
                                if semantic {
                                    "只搜关键词"
                                } else {
                                    "语义搜索"
                                },
                                Act::Go(Route::Search(q.clone(), topic.clone(), None, next)),
                                false,
                            ))
                    }),
            )
            .child(self.search_filter_chips())
            .when(h.shifted, |e| {
                e.child(type_size(13., p.amber).child("翻页期间收藏有变化，建议回到首页重新搜索。"))
            })
            .when(h.items.is_empty(), |e| {
                e.child(self.empty(
                    "text-search",
                    "没有找到相关内容",
                    "换一个关键词，或在全部收藏里搜索。",
                ))
            })
            .children(h.items.iter().enumerate().map(|(i, item)| {
                let action = if item.tag {
                    Act::OpenHit(item.target.clone(), Panel::Details, None)
                } else if let Some(note) = &item.note {
                    Act::OpenHit(item.target.clone(), Panel::Notes, Some(note.clone()))
                } else {
                    Act::Locate(item.target.clone())
                };
                press(("result", i), action, self.cx)
                    .flex()
                    .flex_col()
                    .flex_shrink_0()
                    .gap(px(7.))
                    .py(px(15.))
                    .px(px(11.))
                    .mx(px(-11.))
                    .border_b_1()
                    .border_color(rgb(p.line))
                    .hover(move |s| s.bg(rgb(p.soft)).rounded(px(10.)))
                    .child(
                        row()
                            .gap(px(8.))
                            .child(glyph("file-text", 15., p.hint))
                            .child(title(15.5, p.text).truncate().child(item.title.clone()))
                            .when(item.origin == "user_note", |e| {
                                e.child(self.pill(
                                    if item.tag { "标签" } else { "笔记" },
                                    p.muted,
                                    p.soft,
                                ))
                            }),
                    )
                    .child(
                        type_size(14., p.ink)
                            .line_clamp(3)
                            .child(self.marked(&item.excerpt, q)),
                    )
            }))
            .when_some(h.next.clone(), |e, cur| {
                e.child(row().mt(px(20.)).justify_center().child(self.button(
                    "more",
                    "下一页",
                    Act::Go(Route::Search(q.clone(), topic.clone(), Some(cur), *mode)),
                    false,
                )))
            })
    }
    pub(super) fn activity(&self, l: &Listing<Activity>) -> Div {
        let p = self.p;
        let active_filter = self.d.activity_filter;
        let (active_n, completed_n, all_n) =
            activity_filter_counts(&l.counts, l.total, active_filter);
        let filter_pill = |id: &'static str, filter: ActivityFilter, label: String| {
            let selected = active_filter == filter;
            press(id, Act::SetActivityFilter(filter), self.cx)
                .flex()
                .items_center()
                .flex_shrink_0()
                .h(px(28.))
                .px(px(11.))
                .rounded(px(8.))
                .border_1()
                .border_color(rgb(if selected { p.accent } else { p.line }))
                .bg(rgb(if selected {
                    if p.dark { p.wash } else { p.paper }
                } else {
                    p.soft
                }))
                .hover(move |s| s.bg(rgb(p.hover)))
                .text_size(px(12.5))
                .font_weight(if selected {
                    FontWeight::MEDIUM
                } else {
                    FontWeight::NORMAL
                })
                .text_color(rgb(if selected { p.accent } else { p.muted }))
                .child(label)
        };
        let (empty_head, empty_hint) = match active_filter {
            ActivityFilter::Active => (
                "暂无进行中或待处理的任务",
                "新收藏的抓取、转写和整理任务会实时显示在这里。",
            ),
            ActivityFilter::Completed => (
                "暂无已完成记录",
                "完成整理的资料会归档在这里，方便随时回看。",
            ),
            ActivityFilter::All => ("暂无整理记录", "新收藏的获取和摘要进度会显示在这里。"),
        };
        self.column()
            .child(self.list_header(all_n, "条"))
            .child(
                row()
                    .w_full()
                    .flex_wrap()
                    .gap(px(6.))
                    .mb(px(14.))
                    .child(filter_pill(
                        "activity-filter-active",
                        ActivityFilter::Active,
                        format!("进行中与待处理 ({active_n})"),
                    ))
                    .child(filter_pill(
                        "activity-filter-completed",
                        ActivityFilter::Completed,
                        format!("已完成 ({completed_n})"),
                    ))
                    .child(filter_pill(
                        "activity-filter-all",
                        ActivityFilter::All,
                        format!("全部 ({all_n})"),
                    )),
            )
            .when(!l.actions.is_empty(), |e| {
                e.child(
                    col()
                        .gap(px(8.))
                        .mb(px(14.))
                        .child(title(14., p.text).child("待确认与转写任务"))
                        .children(
                            l.actions
                                .iter()
                                .map(|card| self.action_card("activity-tx", card)),
                        ),
                )
            })
            .when(l.items.is_empty(), |e| {
                e.child(self.empty("circle-check", empty_head, empty_hint))
            })
            .children(l.items.iter().enumerate().map(|(i, item)| {
                let (tone, badge_bg) = match item.tone.as_str() {
                    "green" => (p.good, p.soft),
                    "amber" => (p.amber, p.soft),
                    "blue" => (p.accent, p.wash),
                    "red" => (p.error, p.soft),
                    _ => (p.muted, p.soft),
                };
                let badge_text = if !item.stage_label.is_empty() {
                    item.stage_label.clone()
                } else {
                    item.label.clone()
                };
                let is_active_item = matches!(
                    item.status.as_str(),
                    "working" | "waiting" | "running" | "queued"
                );
                let computed_progress = item.progress.or_else(|| {
                    (item.stage_total > 0).then(|| item.stage_step as f32 / item.stage_total as f32)
                });
                let show_bar = is_active_item || computed_progress.is_some();
                let step_note = if let Some(pct) = item.progress.filter(|v| v.is_finite()) {
                    format!("{}%", (pct.clamp(0.0, 1.0) * 100.0).round() as u32)
                } else if item.stage_total > 0 {
                    format!("步骤 {}/{}", item.stage_step, item.stage_total)
                } else {
                    String::new()
                };
                let row_target = Target {
                    id: item.resource_id.clone(),
                    capture: item.capture_id.clone(),
                    doc: None,
                };
                let cta = if self.d.sample {
                    None
                } else {
                    activity_action_spec(&item.action_kind, &item.retry_stage).map(
                        |(label, primary)| {
                            let act = match activity_retry_command(item) {
                                Some((op, payload)) => Act::Command(op, payload),
                                None => match item.action_kind.as_str() {
                                    "start_local_transcription" => Act::StartLocalTranscription(
                                        item.resource_id.clone(),
                                        item.capture_id.clone(),
                                    ),
                                    "reparse_video" => Act::ReparseVideo(item.resource_id.clone()),
                                    "configure" => Act::OpenSettings(AiTab::Transcription),
                                    _ => Act::Locate(row_target.clone()),
                                },
                            };
                            (label, primary, act)
                        },
                    )
                };
                press(("progress", i), Act::Locate(row_target), self.cx)
                    .flex()
                    .items_center()
                    .gap(px(12.))
                    .flex_shrink_0()
                    .w_full()
                    .py(px(12.))
                    .px(px(12.))
                    .mb(px(6.))
                    .rounded(px(10.))
                    .border_1()
                    .border_color(rgb(p.line))
                    .bg(rgb(p.paper))
                    .hover(move |s| s.bg(rgb(p.soft)))
                    .child(
                        div()
                            .size(px(7.))
                            .rounded_full()
                            .flex_shrink_0()
                            .bg(rgb(tone)),
                    )
                    .child(
                        col()
                            .flex_1()
                            .min_w_0()
                            .gap(px(5.))
                            .child(
                                row()
                                    .w_full()
                                    .min_w_0()
                                    .gap(px(8.))
                                    .child(
                                        title(14.5, p.text)
                                            .flex_1()
                                            .min_w_0()
                                            .truncate()
                                            .child(item.title.clone()),
                                    )
                                    .when(!badge_text.is_empty(), |r| {
                                        r.child(self.pill(badge_text, tone, badge_bg))
                                    }),
                            )
                            .when(!item.message.is_empty(), |c| {
                                c.child(
                                    type_size(12.5, p.muted)
                                        .w_full()
                                        .line_clamp(2)
                                        .child(item.message.clone()),
                                )
                            })
                            .when(show_bar, |c| {
                                c.child(
                                    row()
                                        .w_full()
                                        .min_w_0()
                                        .gap(px(8.))
                                        .child(fill().child(self.progress_bar(
                                            computed_progress,
                                            tone,
                                            3.,
                                        )))
                                        .when(!step_note.is_empty(), |r| {
                                            r.child(
                                                type_size(11., p.hint)
                                                    .flex_shrink_0()
                                                    .child(step_note),
                                            )
                                        }),
                                )
                            }),
                    )
                    .when_some(cta, |r, (label, primary, act)| {
                        r.child(self.button(("activity-cta", i), label, act, primary))
                    })
                    .when(
                        self.d.sample
                            || activity_action_spec(&item.action_kind, &item.retry_stage).is_none(),
                        |r| r.child(glyph("chevron-right", 14., p.hint)),
                    )
            }))
            .child(self.pages(l, Route::Activity))
    }
}

pub(crate) fn activity_filter_counts(
    counts: &ActivityCounts,
    total: usize,
    active_filter: ActivityFilter,
) -> (usize, usize, usize) {
    if counts.all == 0 && counts.active == 0 && counts.completed == 0 && total > 0 {
        match active_filter {
            ActivityFilter::Active => (total, 0, total),
            ActivityFilter::Completed => (0, total, total),
            ActivityFilter::All => (0, 0, total),
        }
    } else {
        (counts.active, counts.completed, counts.all)
    }
}

pub(crate) fn activity_action_spec(
    action_kind: &str,
    retry_stage: &str,
) -> Option<(&'static str, bool)> {
    match action_kind {
        "start_local_transcription" => Some(("开始本地转写", true)),
        "reparse_video" => Some(("重新解析", false)),
        "configure" => Some(("检查转写设置", false)),
        "retry_stage" | "retry" if !retry_stage.trim().is_empty() => Some(("重试", false)),
        "confirm" => Some(("去确认", true)),
        _ => None,
    }
}

pub(crate) fn activity_retry_command(item: &Activity) -> Option<(&'static str, serde_json::Value)> {
    let stage = item.retry_stage.trim();
    match item.action_kind.as_str() {
        "retry_stage" if !stage.is_empty() => Some((
            "retry_stage",
            json!({
                "rid": item.resource_id,
                "stage": stage,
                "capture": item.capture_id,
            }),
        )),
        "retry" if stage == "capture" => {
            Some(("retry", json!({"rid": item.resource_id, "refetch": true})))
        }
        "retry" if !stage.is_empty() => Some((
            "retry_stage",
            json!({
                "rid": item.resource_id,
                "stage": stage,
                "capture": item.capture_id,
            }),
        )),
        _ => None,
    }
}

pub(crate) fn card_thumbnail_height(is_video: bool, split_mode: bool, stream_w: f32) -> f32 {
    if !is_video {
        return 124.;
    }
    if split_mode {
        ((stream_w - 54.).max(180.) * 9. / 16.).round()
    } else {
        202.
    }
}

#[cfg(test)]
mod tests {
    use super::{
        Activity, ActivityCounts, ActivityFilter, activity_action_spec, activity_filter_counts,
        activity_retry_command, card_thumbnail_height, json,
    };

    #[test]
    fn activity_filter_counts_fall_back_when_counts_absent() {
        let empty = ActivityCounts::default();
        assert_eq!(
            activity_filter_counts(&empty, 3, ActivityFilter::Active),
            (3, 0, 3)
        );
        assert_eq!(
            activity_filter_counts(&empty, 2, ActivityFilter::Completed),
            (0, 2, 2)
        );
        let populated = ActivityCounts {
            active: 2,
            completed: 5,
            all: 7,
        };
        assert_eq!(
            activity_filter_counts(&populated, 2, ActivityFilter::Active),
            (2, 5, 7)
        );
    }

    #[test]
    fn activity_action_spec_maps_known_kinds() {
        assert_eq!(
            activity_action_spec("start_local_transcription", ""),
            Some(("开始本地转写", true))
        );
        assert_eq!(
            activity_action_spec("reparse_video", ""),
            Some(("重新解析", false))
        );
        assert_eq!(
            activity_action_spec("configure", ""),
            Some(("检查转写设置", false))
        );
        assert_eq!(
            activity_action_spec("retry_stage", "index"),
            Some(("重试", false))
        );
        assert_eq!(activity_action_spec("retry_stage", ""), None);
        assert_eq!(activity_action_spec("retry", ""), None);
        assert_eq!(
            activity_action_spec("retry", "capture"),
            Some(("重试", false))
        );
        assert_eq!(activity_action_spec("confirm", ""), Some(("去确认", true)));
        assert_eq!(activity_action_spec("", ""), None);
    }

    #[test]
    fn activity_retry_command_never_refetches_non_capture_stages() {
        let make = |action_kind: &str, retry_stage: &str| Activity {
            resource_id: "r1".into(),
            title: "Item".into(),
            message: String::new(),
            label: String::new(),
            tone: "red".into(),
            status: "failed".into(),
            stage_step: 0,
            stage_total: 0,
            progress: None,
            stage_label: String::new(),
            action_kind: action_kind.into(),
            retry_stage: retry_stage.into(),
            capture_id: Some("c1".into()),
        };

        for stage in ["index", "summarize", "translate"] {
            let (op, args) = activity_retry_command(&make("retry_stage", stage)).expect("cmd");
            assert_eq!(op, "retry_stage");
            assert_eq!(args, json!({"rid": "r1", "stage": stage, "capture": "c1"}));
            assert!(args.get("refetch").is_none());

            // Defensive check even if an older payload sends action_kind="retry" with a non-capture stage.
            let (op2, args2) = activity_retry_command(&make("retry", stage)).expect("cmd");
            assert_eq!(op2, "retry_stage");
            assert!(args2.get("refetch").is_none());
        }

        // Empty retry_stage must never silently turn into refetch: true.
        assert!(activity_retry_command(&make("retry_stage", "")).is_none());
        assert!(activity_retry_command(&make("retry", "")).is_none());
        assert!(activity_retry_command(&make("configure", "")).is_none());
        assert!(activity_retry_command(&make("configure", "capture")).is_none());

        let (cap_op, cap_args) =
            activity_retry_command(&make("retry", "capture")).expect("capture retry");
        assert_eq!(cap_op, "retry");
        assert_eq!(cap_args, json!({"rid": "r1", "refetch": true}));

        let (cap_stage_op, cap_stage_args) =
            activity_retry_command(&make("retry_stage", "capture")).expect("capture stage retry");
        assert_eq!(cap_stage_op, "retry_stage");
        assert_eq!(
            cap_stage_args,
            json!({"rid": "r1", "stage": "capture", "capture": "c1"})
        );
    }

    #[test]
    fn card_thumbnail_height_uses_native_16_by_9_for_videos() {
        assert_eq!(card_thumbnail_height(false, true, 384.), 124.);
        assert_eq!(card_thumbnail_height(false, false, 384.), 124.);
        assert_eq!(card_thumbnail_height(true, true, 384.), 186.);
        assert_eq!(card_thumbnail_height(true, true, 328.), 154.);
        assert_eq!(card_thumbnail_height(true, false, 384.), 202.);
    }
}
