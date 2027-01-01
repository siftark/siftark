//! Two deliberately separate steps: look at a list and capture a selected article.
use super::*;

impl Ui<'_, '_> {
    pub(super) fn intake_head(&self, batch: bool) -> Div {
        let p = self.p;
        row()
            .gap(px(7.))
            .child(title(25., p.text).child(if batch {
                "批量收藏"
            } else {
                "新建收藏"
            }))
            .child(fill())
            .child(self.button(
                "intake-mode",
                if batch {
                    "单条收藏"
                } else {
                    "批量收藏"
                },
                Act::Go(if batch { Route::Capture } else { Route::Batch }),
                false,
            ))
            .child(self.icon(
                "view-inbox",
                "rss",
                "订阅收件   ⌘4",
                Act::Go(Route::Inbox(None)),
            ))
    }

    pub(super) fn open_collected(&self, n: usize, id: &str) -> Stateful<Div> {
        self.button(
            ("view-clip", n),
            "打开",
            Act::Go(Route::Read(Target::latest(id), None)),
            false,
        )
    }

    fn batch_row(&self, n: usize, r: &LinkRow) -> Div {
        let d = self.d;
        let p = self.p;
        let running = d.running_job() == Some(&Job::Batch(n));
        let name = if r.url.is_empty() {
            format!("第 {} 条", n + 1)
        } else {
            r.url.clone()
        };
        let (tag, color) = if running {
            ("正在收藏…", p.accent)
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
                Check::Saved => ("已在收藏中", p.good),
                Check::Attention => ("请打开记录查看处理结果", p.amber),
                Check::Duplicate => ("与本批前面的链接重复", p.muted),
                Check::Invalid => ("未识别到单条公开链接，请检查地址和登录参数", p.error),
                Check::Removed => ("曾移出收藏，本次跳过", p.muted),
                Check::Short if d.sample => ("体验库不展开短链接", p.muted),
                Check::Short => ("收藏时展开短链接", p.amber),
                _ if d.sample => ("只登记网站入口", p.muted),
                Check::New => ("待收藏", p.muted),
                Check::File => ("文件直链 · 只登记链接", p.amber),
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
                        "选择或跳过",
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
        let head = self
            .column()
            .max_w(px(752.))
            .pt(px(38.))
            .gap(px(13.))
            .child(self.intake_head(true));
        if c.rows.is_empty() {
            return head
                .child(
                    type_size(14., p.muted).child("每行一条链接。先在本机查重，确认后再逐条收藏。"),
                )
                .child(
                    Textarea::new(&c.lines)
                        .aria_label("多条链接")
                        .h(px(225.))
                        .disabled(d.collecting()),
                )
                .child(
                    row()
                        .w_full()
                        .flex_wrap()
                        .gap(px(9.))
                        .child(glyph("lock-keyhole", 14., p.hint))
                        .child(
                            type_size(12.5, p.muted)
                                .flex_1()
                                .min_w_0()
                                .child("检查链接时不访问网站。"),
                        )
                        .child(self.button(
                            "plan",
                            if d.collecting() {
                                "处理中…"
                            } else {
                                "检查链接"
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
        let issues = if pending > 0 {
            format!("     待处理 {pending}")
        } else {
            String::new()
        };
        let running = matches!(d.running_job(), Some(Job::Batch(_)));
        let mut controls = row().w_full().flex_wrap().gap(px(8.)).child(
            type_size(13., p.ink)
                .flex_1()
                .min_w_0()
                .truncate()
                .child(format!(
                    "共 {} 条     已收藏 {saved}{issues}     已选 {selected}",
                    c.rows.len()
                )),
        );
        if running {
            controls = controls
                .child(type_size(13., p.muted).child(format!("剩余 {} 条", c.remaining())))
                .when(c.remaining() > 0, |e| {
                    e.child(self.button("pause", "这条后暂停", Act::Collect(Collect::Stop), false))
                });
        } else {
            controls = controls
                .child(self.button("edit-lines", "编辑链接", Act::Collect(Collect::Edit), false))
                .when(eligible == 0, |e| {
                    e.child(self.button(
                        "clear-batch",
                        "新一批",
                        Act::Collect(Collect::Fresh),
                        true,
                    ))
                })
                .when(eligible > 0, |e| {
                    e.child(self.button(
                        "select-all",
                        if selected == eligible {
                            "取消全选"
                        } else {
                            "全选"
                        },
                        Act::Collect(Collect::Select(selected != eligible)),
                        false,
                    ))
                })
                .when(selected > 0, |e| {
                    e.child(self.button(
                        "batch-save",
                        format!("收藏 {selected} 条"),
                        Act::Collect(Collect::Run),
                        true,
                    ))
                });
        }
        head.child(controls)
            .child(type_size(12.5, p.muted).child(if d.sample {
                "体验库只登记网站入口。不会获取网页或调用模型。"
            } else if d.nav.ai_ready {
                "按当前设置逐条获取并整理，可能产生模型用量。文件只登记，转写与视觉分析需单独授权。"
            } else {
                "只收勾选的链接。文件直链只登记，视频转写和视觉分析需单独授权。"
            }))
            .child(
                col()
                    .border_t_1()
                    .border_color(rgb(p.line))
                    .children(c.rows.iter().enumerate().map(|(n, r)| self.batch_row(n, r))),
            )
    }
}
