//! Two deliberately separate steps: look at a list and capture a selected article.
use super::*;
use crate::i18n::UiLocale;

impl Ui<'_, '_> {
    pub(super) fn intake_head(&self, batch: bool) -> Div {
        let p = self.p;
        row()
            .w_full()
            .flex_wrap()
            .gap(px(7.))
            .child(title(25., p.text).child(if batch {
                self.t("批量收藏", "Batch Collect")
            } else {
                self.t("新建收藏", "New Clip")
            }))
            .child(fill())
            .child(self.button(
                "intake-mode",
                if batch {
                    self.t("单条收藏", "Single Clip")
                } else {
                    self.t("批量收藏", "Batch Collect")
                },
                Act::Go(if batch { Route::Capture } else { Route::Batch }),
                false,
            ))
            .child(self.icon(
                "view-inbox",
                "rss",
                self.t("订阅收件   ⌘4", "Subscriptions   ⌘4"),
                Act::Go(Route::Inbox(None)),
            ))
    }

    pub(super) fn open_collected(&self, n: usize, id: &str) -> Stateful<Div> {
        self.button(
            ("view-clip", n),
            self.t("打开", "Open"),
            Act::Go(Route::Read(Target::latest(id), None)),
            false,
        )
    }

    fn batch_row(&self, n: usize, r: &LinkRow) -> Div {
        let d = self.d;
        let p = self.p;
        let running = d.running_job() == Some(&Job::Batch(n));
        let name = if r.url.is_empty() {
            match d.locale {
                UiLocale::ZhCn => format!("第 {} 条", n + 1),
                UiLocale::EnUs => format!("Item {}", n + 1),
            }
        } else {
            r.url.clone()
        };
        let (tag, color) = if running {
            (self.t("正在收藏…", "Clipping…"), p.accent)
        } else if let Some(message) = r.result.as_deref() {
            (
                message,
                match r.status {
                    Check::Attention => p.amber,
                    Check::Saved => p.muted,
                    _ => p.error,
                },
            )
        } else {
            match r.status {
                Check::Saved => (self.t("已在收藏中", "Already in library"), p.good),
                Check::Attention => (
                    self.t("请打开记录查看处理结果", "Open clip to inspect status"),
                    p.amber,
                ),
                Check::Duplicate => (
                    self.t(
                        "与本批前面的链接重复",
                        "Duplicate of an earlier URL in this batch",
                    ),
                    p.muted,
                ),
                Check::Invalid => (
                    self.t(
                        "未识别到单条公开链接，请检查地址和登录参数",
                        "Not a valid public URL — check the address",
                    ),
                    p.error,
                ),
                Check::Removed => (
                    self.t("曾移出收藏，本次跳过", "Previously removed; skipped"),
                    p.muted,
                ),
                Check::Short if d.sample => (
                    self.t(
                        "体验库不展开短链接",
                        "Short links are not expanded in sample mode",
                    ),
                    p.muted,
                ),
                Check::Short => (
                    self.t("收藏时展开短链接", "Short link will expand on capture"),
                    p.amber,
                ),
                _ if d.sample => (self.t("只登记网站入口", "Register bookmark only"), p.muted),
                Check::New => (self.t("待收藏", "Ready to clip"), p.muted),
                Check::File => (
                    self.t("文件直链 · 只登记链接", "Direct file URL · link only"),
                    p.amber,
                ),
            }
        };
        row()
            .w_full()
            .gap(px(10.))
            .py(px(11.))
            .border_b_1()
            .border_color(rgb(p.line))
            .map(|e| {
                if r.available(d.sample) && !running {
                    e.child(self.icon(
                        ("choose-link", n),
                        if r.selected {
                            "square-check-big"
                        } else {
                            "square"
                        },
                        self.t("选择或跳过", "Select or skip"),
                        Act::Collect(Collect::Toggle(n)),
                    ))
                } else {
                    e.child(
                        row()
                            .w(px(29.))
                            .justify_center()
                            .flex_shrink_0()
                            .child(glyph(
                                if running {
                                    "clock"
                                } else if r.status == Check::Attention {
                                    "circle-alert"
                                } else if r.id.is_some() {
                                    "check"
                                } else {
                                    "minus"
                                },
                                16.,
                                color,
                            )),
                    )
                }
            })
            .child(
                col()
                    .flex_1()
                    .gap(px(3.))
                    .child(type_size(14., p.text).truncate().child(name))
                    .child(type_size(12.5, color).child(tag.to_owned())),
            )
            .when_some(r.id.as_ref(), |e, id| e.child(self.open_collected(n, id)))
    }

    pub(super) fn batch(&self) -> Div {
        let p = self.p;
        let d = self.d;
        let c = &d.collect;
        let locale = d.locale;
        let head = self
            .column()
            .max_w(px(752.))
            .pt(px(38.))
            .gap(px(13.))
            .child(self.intake_head(true));
        if c.rows.is_empty() {
            return head
                .child(type_size(14., p.muted).child(self.t(
                    "每行一条链接。先在本机查重，确认后再逐条收藏。",
                    "One URL per line. Deduplicates locally first, then clips each selected item.",
                )))
                .child(
                    Textarea::new(&c.lines)
                        .aria_label(self.t("多条链接", "Multiple URLs"))
                        .h(px(225.))
                        .disabled(d.collecting()),
                )
                .child(
                    row()
                        .w_full()
                        .flex_wrap()
                        .gap(px(9.))
                        .child(glyph("lock-keyhole", 14., p.hint))
                        .child(type_size(12.5, p.muted).flex_1().min_w_0().child(self.t(
                            "检查链接时不访问网站。",
                            "Checking links stays offline and makes no web requests.",
                        )))
                        .child(self.button(
                            "plan",
                            if d.collecting() {
                                self.t("处理中…", "Checking…")
                            } else {
                                self.t("检查链接", "Check Links")
                            },
                            Act::Collect(Collect::Plan),
                            true,
                        )),
                );
        }
        let selected = c.selected();
        let eligible = c.rows.iter().filter(|r| r.available(d.sample)).count();
        let saved = c.rows.iter().filter(|r| r.status == Check::Saved).count();
        let pending = c
            .rows
            .iter()
            .filter(|r| r.status == Check::Attention)
            .count();
        let summary_text = match locale {
            UiLocale::ZhCn => {
                let issues = if pending > 0 {
                    format!("     待处理 {pending}")
                } else {
                    String::new()
                };
                format!(
                    "共 {} 条     已收藏 {saved}{issues}     已选 {selected}",
                    c.rows.len()
                )
            }
            UiLocale::EnUs => {
                let issues = if pending > 0 {
                    format!(" · {pending} attention")
                } else {
                    String::new()
                };
                format!(
                    "{} total · {saved} saved{issues} · {selected} selected",
                    c.rows.len()
                )
            }
        };
        let running = matches!(d.running_job(), Some(Job::Batch(_)));
        let mut controls = row().w_full().flex_wrap().gap(px(8.)).child(
            type_size(13., p.ink)
                .flex_1()
                .min_w_0()
                .truncate()
                .child(summary_text),
        );
        if running {
            let rem = c.remaining();
            let rem_label = match locale {
                UiLocale::ZhCn => format!("剩余 {rem} 条"),
                UiLocale::EnUs => format!("{rem} remaining"),
            };
            controls = controls
                .child(type_size(13., p.muted).child(rem_label))
                .when(rem > 0, |e| {
                    e.child(self.button(
                        "pause",
                        self.t("这条后暂停", "Pause After Current"),
                        Act::Collect(Collect::Stop),
                        false,
                    ))
                });
        } else {
            let save_label = match locale {
                UiLocale::ZhCn => format!("收藏 {selected} 条"),
                UiLocale::EnUs => format!("Clip {selected}"),
            };
            controls = controls
                .child(self.button(
                    "edit-lines",
                    self.t("编辑链接", "Edit URLs"),
                    Act::Collect(Collect::Edit),
                    false,
                ))
                .when(eligible == 0, |e| {
                    e.child(self.button(
                        "clear-batch",
                        self.t("新一批", "New Batch"),
                        Act::Collect(Collect::Fresh),
                        true,
                    ))
                })
                .when(eligible > 0, |e| {
                    e.child(self.button(
                        "select-all",
                        if selected == eligible {
                            self.t("取消全选", "Deselect All")
                        } else {
                            self.t("全选", "Select All")
                        },
                        Act::Collect(Collect::Select(selected != eligible)),
                        false,
                    ))
                })
                .when(selected > 0, |e| {
                    e.child(self.button("batch-save", save_label, Act::Collect(Collect::Run), true))
                });
        }
        head.child(controls)
            .child(type_size(12.5, p.muted).child(if d.sample {
                self.t(
                    "体验库只登记网站入口。不会获取网页或调用模型。",
                    "Sample mode registers bookmarks only. No web pages are fetched and no models are called.",
                )
            } else if d.nav.ai_ready {
                self.t(
                    "按当前设置逐条获取并整理，可能产生模型用量。文件只登记，转写与视觉分析需单独授权。",
                    "Fetches and processes selected items using your current AI settings (may incur model usage). Files register links only; transcription and visual analysis require separate approval.",
                )
            } else {
                self.t(
                    "只收勾选的链接。文件直链只登记，视频转写和视觉分析需单独授权。",
                    "Clips checked URLs only. Direct file links register only; transcription and visual analysis require separate approval.",
                )
            }))
            .child(
                col()
                    .border_t_1()
                    .border_color(rgb(p.line))
                    .children(c.rows.iter().enumerate().map(|(n, r)| self.batch_row(n, r))),
            )
    }
}
