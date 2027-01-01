//! Manage public sources. Only explicit actions may use the network.
use super::*;

impl Ui<'_, '_> {
    pub(super) fn inbox(&self, list: &SourceList) -> Div {
        let p = self.p;
        let d = self.d;
        let c = &d.collect;
        if let Route::Updates(group) = d.route {
            return self.updates(list, group);
        }
        if let Route::Inbox(Some(url)) = &d.route {
            return self.feed(list, url);
        }
        let count = list.sources.len();
        self.column()
            .max_w(px(788.))
            .pt(px(38.))
            .gap(px(16.))
            .child(
                row()
                    .gap(px(9.))
                    .child(title(25., p.text).child("订阅收件"))
                    .child(fill())
                    .when(count > 0, |e| {
                        e.child(self.button("digest", "合并收件", Act::Go(Route::Updates(0)), true))
                    })
                    .when(!d.sample, |e| {
                        e.child(self.button("opml", "导入 OPML…", Act::Pick, false))
                    })
                    .when(list.path.is_some(), |e| {
                        e.child(self.icon(
                            "show-opml",
                            "folder",
                            "在访达中显示订阅清单",
                            Act::Collect(Collect::ShowFile),
                        ))
                    }),
            )
            .child(type_size(14., p.muted).child(if d.sample {
                "用本机示例试读一份目录。体验库只登记入口，不读取外部网站。"
            } else {
                "先读目录，喜欢的文章再收进资料库。打开未读过的来源或主动刷新时联网。"
            }))
            .when(!d.sample, |e| {
                e.child(
                    row()
                        .gap(px(9.))
                        .child(
                            row()
                                .flex_1()
                                .rounded(px(11.))
                                .border_1()
                                .border_color(rgb(p.line))
                                .px(px(12.))
                                .py(px(4.))
                                .gap(px(7.))
                                .child(glyph("rss", 17., p.amber))
                                .child(
                                    fill().child(
                                        Input::new(&c.source)
                                            .aria_label("订阅地址")
                                            .appearance(false)
                                            .cleanable(true)
                                            .disabled(d.collecting()),
                                    ),
                                ),
                        )
                        .child(self.button(
                            "preview-feed",
                            if d.reading_index().is_some() {
                                "读取中…"
                            } else {
                                "预览目录"
                            },
                            Act::Collect(Collect::Preview),
                            true,
                        )),
                )
            })
            .when(count == 0, |e| {
                e.child(
                    col()
                        .mt(px(13.))
                        .p(px(21.))
                        .rounded(px(14.))
                        .bg(rgb(p.soft))
                        .gap(px(9.))
                        .child(row().gap(px(9.)).child(glyph("rss", 18., p.amber)).child(
                            title(16., p.text).child(if d.sample {
                                "城市来信 · 示例"
                            } else {
                                "从一份公开订阅开始"
                            }),
                        ))
                        .child(type_size(14., p.muted).child(if d.sample {
                            "沿着河岸散步，记下城市和阅读中的小事。"
                        } else {
                            "可以先读 Rust 官方博客，也可以把已有的 OPML 清单拖进窗口。"
                        }))
                        .child(
                            row().child(
                                self.button(
                                    "try-feed",
                                    if d.sample {
                                        "预览示例目录"
                                    } else {
                                        "预览 Rust Blog"
                                    },
                                    Act::Collect(Collect::View(
                                        if d.sample {
                                            "https://journal.example/feed.xml"
                                        } else {
                                            "https://blog.rust-lang.org/feed.xml"
                                        }
                                        .into(),
                                    )),
                                    false,
                                ),
                            ),
                        ),
                )
            })
            .when(count > 0, |e| {
                e.child(
                    col()
                        .mt(px(11.))
                        .child(
                            title(13., p.muted)
                                .mb(px(9.))
                                .child(format!("我的订阅    {count}")),
                        )
                        .children(list.sources.iter().enumerate().map(|(n, source)| {
                            let busy = d.reading_index() == Some(source.url.as_str());
                            let message = if busy {
                                "读取中…".into()
                            } else if let Some(feed) = c.feed(&source.url) {
                                format!("{} 条  ·  {}", feed.items.len(), feed.fetched)
                            } else {
                                "读取目录".into()
                            };
                            row()
                                .gap(px(8.))
                                .py(px(7.))
                                .border_t_1()
                                .border_color(rgb(p.line))
                                .child(
                                    press(
                                        ("open-feed", n),
                                        Act::Collect(Collect::View(source.url.clone())),
                                        self.cx,
                                    )
                                    .flex()
                                    .items_center()
                                    .gap(px(13.))
                                    .flex_1()
                                    .min_w_0()
                                    .p(px(8.))
                                    .rounded(px(10.))
                                    .hover(move |e| e.bg(rgb(p.hover)))
                                    .child(glyph("rss", 18., p.amber))
                                    .child(
                                        col()
                                            .flex_1()
                                            .gap(px(2.))
                                            .child(
                                                title(15., p.text)
                                                    .truncate()
                                                    .child(source.title.clone()),
                                            )
                                            .child(
                                                type_size(12.5, p.muted)
                                                    .truncate()
                                                    .child(source.url.clone()),
                                            ),
                                    )
                                    .child(type_size(12., p.muted).child(message)),
                                )
                                .child(self.icon(
                                    ("manage-feed", n),
                                    "sliders-horizontal",
                                    "管理订阅，无需联网",
                                    Act::Go(Route::Inbox(Some(source.url.clone()))),
                                ))
                        })),
                )
            })
    }

    fn feed(&self, list: &SourceList, url: &str) -> Div {
        let d = self.d;
        let p = self.p;
        let feed = d.collect.feed(url);
        let saved = list.sources.iter().find(|item| item.url == url);
        let fetching = d.reading_index().is_some();
        let source = feed.map(|f| &f.source).or(saved);
        let label = source.map(|s| s.title.as_str()).unwrap_or("订阅预览");
        let mut page = self
            .column()
            .max_w(px(798.))
            .gap(px(13.))
            .child(
                row()
                    .gap(px(8.))
                    .child(self.icon(
                        "feed-list",
                        "arrow-left",
                        "我的订阅",
                        Act::Go(Route::Inbox(None)),
                    ))
                    .child(title(13., p.muted).child("我的订阅"))
                    .child(fill())
                    .child(self.button(
                        "feed-refresh",
                        if fetching {
                            "读取中…"
                        } else if feed.is_none() {
                            "读取目录"
                        } else {
                            "刷新目录"
                        },
                        Act::Collect(Collect::Refresh),
                        false,
                    ))
                    .when(saved.is_none() && source.is_some(), |e| {
                        e.child(self.button(
                            "follow-feed",
                            "订阅",
                            Act::Collect(Collect::Follow(true)),
                            true,
                        ))
                    })
                    .when(saved.is_some(), |e| {
                        e.child(self.button(
                            "remove-feed",
                            "已订阅",
                            Act::Collect(Collect::Remove(true)),
                            false,
                        ))
                    }),
            )
            .when(d.collect.confirm_remove, |e| {
                e.child(
                    row()
                        .w_full()
                        .flex_wrap()
                        .gap(px(8.))
                        .p(px(12.))
                        .bg(rgb(p.soft))
                        .rounded(px(10.))
                        .child(
                            type_size(13., p.ink)
                                .flex_1()
                                .min_w_0()
                                .child("移出订阅后，已收藏的文章仍会保留。"),
                        )
                        .child(self.button(
                            "keep-feed",
                            "取消",
                            Act::Collect(Collect::Remove(false)),
                            false,
                        ))
                        .child(
                            self.button(
                                "confirm-remove",
                                "移出订阅",
                                Act::Collect(Collect::Follow(false)),
                                false,
                            )
                            .text_color(rgb(p.error)),
                        )
                        .audit_landmark("inbox-banner"),
                )
            })
            .child(
                col()
                    .gap(px(4.))
                    .child(title(25., p.text).line_clamp(2).child(label.to_owned()))
                    .child(
                        row()
                            .gap(px(7.))
                            .child(glyph("rss", 14., p.amber))
                            .child(
                                type_size(13., p.muted)
                                    .truncate()
                                    .flex_1()
                                    .child(url.to_owned()),
                            )
                            .child(self.icon(
                                "copy-feed",
                                "copy",
                                "复制订阅地址",
                                Act::Copy(url.to_owned()),
                            )),
                    ),
            );
        if let Some(message) = d.collect.updates.errors.get(url) {
            page = page.child(type_size(13., p.amber).child(if feed.is_some() {
                format!("上次刷新失败，以下为此前的目录。{message}")
            } else {
                message.clone()
            }));
        }
        let Some(index) = feed else {
            return page.child(type_size(14., p.muted).child("点“读取目录”查看最近发布的文章。"));
        };
        let visible = index
            .items
            .iter()
            .enumerate()
            .filter(|(_, r)| !d.collect.unseen_only || r.id.is_none());
        let fresh = index.items.iter().filter(|r| r.id.is_none()).count();
        let stats = format!(
            "{} 更新    {} 条 · 未收藏 {fresh}",
            index.fetched,
            index.items.len()
        );
        let filter = d.collect.unseen_only;
        page = page
            .child(
                row()
                    .w_full()
                    .flex_wrap()
                    .gap(px(9.))
                    .child(type_size(13., p.muted).flex_1().min_w_0().child(stats))
                    .child(
                        self.button(
                            "unseen",
                            if filter {
                                "显示全部"
                            } else {
                                "只看未收藏"
                            },
                            Act::Collect(Collect::Filter(!filter)),
                            false,
                        )
                        .audit_landmark("unseen"),
                    )
                    .audit_landmark("inbox-stats"),
            )
            .child(type_size(12.5, p.muted).child(if d.sample {
                "体验库只保存网站入口。"
            } else if d.nav.ai_ready {
                "收藏文章会按当前 AI 设置整理，可能产生模型用量。"
            } else {
                "目录仅在本窗口保留。收藏后可离线查看已获取的正文。"
            }))
            .when(index.skipped > 0, |e| {
                e.child(type_size(12., p.amber).child(format!(
                    "已略过 {} 条重复、已移出或没有可用链接的内容。",
                    index.skipped
                )))
            });
        if index.items.is_empty() || (filter && fresh == 0) {
            return page.child(self.empty(
                "inbox",
                if index.items.is_empty() {
                    "暂时没有可用文章"
                } else {
                    "每篇文章都已有记录"
                },
                "稍后刷新看看，或选择其他订阅。",
            ));
        }
        page.child(col().children(visible.map(|(i, r)| self.feed_item(url, i, i, r))))
    }

    pub(super) fn feed_item(&self, url: &str, n: usize, slot: usize, r: &LinkRow) -> Div {
        let p = self.p;
        let d = self.d;
        let pending = d.running_job() == Some(&Job::Feed(url.to_owned(), n));
        row()
            .items_start()
            .gap(px(15.))
            .py(px(16.))
            .border_t_1()
            .border_color(rgb(p.line))
            .child(
                col()
                    .flex_1()
                    .gap(px(6.))
                    .child(title(16., p.text).line_clamp(2).child(r.title.clone()))
                    .when(!r.summary.is_empty(), |e| {
                        e.child(
                            type_size(14., p.ink)
                                .line_height(px(22.))
                                .line_clamp(2)
                                .child(r.summary.clone()),
                        )
                    })
                    .child(
                        row()
                            .w_full()
                            .gap(px(10.))
                            .when(!r.date.is_empty(), |e| {
                                e.child(type_size(12., p.muted).child(r.date.clone()))
                            })
                            .child(
                                type_size(12., p.muted)
                                    .truncate()
                                    .flex_1()
                                    .child(r.url.clone()),
                            )
                            .child(self.icon(
                                ("copy-article", slot),
                                "copy",
                                "复制文章链接",
                                Act::Copy(r.url.clone()),
                            )),
                    )
                    .when_some(r.result.clone(), |e, s| {
                        e.child(
                            type_size(
                                12.5,
                                match r.status {
                                    Check::Attention => p.amber,
                                    Check::Saved => p.good,
                                    _ => p.error,
                                },
                            )
                            .child(s),
                        )
                    }),
            )
            .map(|e| {
                if let Some(id) = &r.id {
                    e.child(self.open_collected(slot, id))
                } else if pending {
                    e.child(type_size(13., p.muted).child("收藏中…"))
                } else {
                    e.child(self.button(
                        ("save-article", slot),
                        if d.sample {
                            "登记入口"
                        } else if r.status == Check::File {
                            "登记链接"
                        } else {
                            "收藏"
                        },
                        Act::Collect(Collect::Mark(url.to_owned(), n)),
                        false,
                    ))
                }
            })
    }
}
