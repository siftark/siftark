use super::*;
use gpui_component::label::Label;

impl Ui<'_, '_> {
    pub(super) fn notebook(&self, list: &Listing<Clipping>) -> Div {
        let Route::Notebook(text, kind, _) = &self.d.route else {
            unreachable!()
        };
        let p = self.p;
        self.column()
            .gap(px(12.))
            .child(
                row()
                    .w_full()
                    .flex_wrap()
                    .gap(px(9.))
                    .mb(px(4.))
                    .child(title(22., p.text).flex_shrink_0().child("摘录本"))
                    .child(
                        type_size(13., p.muted)
                            .flex_shrink_0()
                            .child(format!("{} 条", list.total)),
                    )
                    .child(fill())
                    .child(
                        row().bg(rgb(p.soft)).rounded(px(9.)).p(px(3.)).children(
                            [
                                ("all", "全部"),
                                ("extract", "原文摘录"),
                                ("comment", "我的笔记"),
                            ]
                            .into_iter()
                            .map(|(k, s)| {
                                self.segment(k, s, *kind == k, Route::Notebook(text.clone(), k, 1))
                            }),
                        ),
                    ),
            )
            .when_some(self.d.first_passage.as_ref(), |d, left| {
                d.child(
                    row()
                        .gap(px(9.))
                        .p(px(9.))
                        .bg(rgb(p.soft))
                        .rounded(px(9.))
                        .child(glyph("columns-2", 16., p.accent))
                        .child(
                            type_size(13., p.ink)
                                .flex_1()
                                .truncate()
                                .child(format!("已选《{}》 · 再选一段对照", left.title)),
                        )
                        .child(self.button("unpair", "取消", Act::Pair(None), false)),
                )
            })
            .when(list.total == 0, |d| {
                d.child(self.empty(
                    "notebook-pen",
                    "这里还没有内容",
                    if text.is_empty() {
                        "阅读时把鼠标移到段落上，可以摘录或批注。"
                    } else {
                        "换个关键词，或切换上方的范围。"
                    },
                ))
            })
            .children(list.items.iter().enumerate().map(|(i, n)| {
                col()
                    .flex_shrink_0()
                    .gap(px(9.))
                    .pb(px(12.))
                    .pt(px(5.))
                    .border_b_1()
                    .border_color(rgb(p.line))
                    .child(
                        row()
                            .gap(px(9.))
                            .child(glyph(
                                if n.body.is_empty() {
                                    "highlighter"
                                } else {
                                    "notebook-pen"
                                },
                                14.,
                                p.muted,
                            ))
                            .child(
                                press(("origin", i), Act::Locate(n.target.clone()), self.cx)
                                    .overflow_hidden()
                                    .child(title(14., p.text).truncate().child(n.title.clone())),
                            )
                            .when_some(n.position, |d, num| {
                                d.child(
                                    type_size(12., p.hint)
                                        .flex_shrink_0()
                                        .child(format!("第 {num} 段")),
                                )
                            })
                            .child(fill())
                            .child(type_size(12., p.hint).flex_shrink_0().child(n.date.clone())),
                    )
                    .when_some(n.quote.as_ref(), |d, s| {
                        d.child(
                            press(("quote-source", i), Act::Locate(n.target.clone()), self.cx)
                                .border_l_2()
                                .border_color(rgb(p.amber))
                                .pl(px(13.))
                                .py(px(1.))
                                .child(
                                    type_size(15., p.ink)
                                        .line_height(px(25.))
                                        .line_clamp(4)
                                        .child(s.clone()),
                                ),
                        )
                    })
                    .when(!n.body.is_empty(), |d| {
                        d.child(type_size(14., p.ink).line_clamp(4).child(n.body.clone()))
                    })
                    .child(
                        row()
                            .gap(px(10.))
                            .child(type_size(12., p.muted).truncate().child(n.host.clone()))
                            .child(fill())
                            .when(n.quote.is_some(), |d| {
                                let choice = match &self.d.first_passage {
                                    Some(first) if first.id == n.id => "已选",
                                    Some(_) => "与它对照",
                                    None => "对照",
                                };
                                d.child(self.button(
                                    ("pair", i),
                                    choice,
                                    Act::Pair(Some(n.id.clone())),
                                    self.d.first_passage.is_some(),
                                ))
                                .child(self.button(
                                    ("review", i),
                                    "回想原文",
                                    Act::Go(Route::Review(n.id.clone())),
                                    false,
                                ))
                            })
                            .child(self.button(
                                ("view-note", i),
                                if n.quote.is_some() {
                                    "回到原文"
                                } else {
                                    "打开笔记"
                                },
                                Act::OpenHit(n.target.clone(), Panel::Notes, Some(n.id.clone())),
                                false,
                            ))
                            .child(self.icon(
                                ("copy-note", i),
                                "copy",
                                "复制摘录与笔记",
                                Act::Copy(n.clipboard_text()),
                            )),
                    )
            }))
            .child(self.pages(list, |page| Route::Notebook(text.clone(), kind, page)))
    }

    pub(super) fn compare(&self, pair: &Comparison) -> Div {
        let p = self.p;
        let flip = Act::Go(Route::Compare(pair.right.id.clone(), pair.left.id.clone()));
        let copy = Act::Copy(format!(
            "A\n{}\n\nB\n{}",
            pair.left.clipboard_text(),
            pair.right.clipboard_text()
        ));
        self.column()
            .max_w(px(1060.))
            .pt(px(35.))
            .gap(px(21.))
            .child(
                row()
                    .gap(px(9.))
                    .child(title(23., p.text).child("原文对照"))
                    .child(fill())
                    .child(self.icon("flip", "arrow-left-right", "互换位置", flip))
                    .child(self.button("copy-pair", "复制两段", copy, false))
                    .child(self.button("back-notes", "摘录本", Act::Go(Route::notebook()), false)),
            )
            .child(
                row()
                    .items_stretch()
                    .gap(px(18.))
                    .when(self.compact, |e| e.flex_col())
                    .child(self.passage(&pair.left, 0))
                    .child(self.passage(&pair.right, 1)),
            )
    }

    fn passage(&self, entry: &Clipping, i: usize) -> Div {
        let p = self.p;
        let (key, ink, bg) = if i == 0 {
            ("A", p.accent, p.wash)
        } else {
            ("B", p.amber, p.quote)
        };
        let date = entry
            .captured
            .chars()
            .take(16)
            .collect::<String>()
            .replace('T', " ");
        col()
            .when(self.compact, |e| e.w_full())
            .when(!self.compact, |e| e.flex_1())
            .border_1()
            .border_color(rgb(p.line))
            .rounded(px(14.))
            .p(px(18.))
            .gap(px(13.))
            .child(
                row()
                    .gap(px(7.))
                    .child(self.pill(key, ink, bg))
                    .child(
                        type_size(12.5, p.muted)
                            .truncate()
                            .flex_1()
                            .child(entry.host.clone()),
                    )
                    .child(self.icon(
                        ("source-pair", i),
                        "arrow-up-right",
                        "查看原文与上下文",
                        Act::Go(Route::Surrounding(entry.target.clone())),
                    )),
            )
            .child(
                title(18., p.text)
                    .line_height(px(26.))
                    .child(entry.title.clone()),
            )
            .child(
                row()
                    .gap(px(9.))
                    .child(
                        type_size(12., p.muted)
                            .truncate()
                            .child(format!("收录于 {date}")),
                    )
                    .when_some(entry.position, |d, n| {
                        d.child(title(12., ink).flex_shrink_0().child(format!("第 {n} 段")))
                    }),
            )
            .child(div().h(px(1.)).bg(rgb(p.line)))
            .child(
                Label::new(entry.quote.clone().unwrap_or_default())
                    .w_full()
                    .selectable(true)
                    .text_size(px(16.))
                    .line_height(px(28.))
                    .text_color(rgb(p.text)),
            )
            .when(!entry.body.is_empty(), |e| {
                e.child(
                    col()
                        .bg(rgb(p.soft))
                        .rounded(px(9.))
                        .gap(px(6.))
                        .p(px(12.))
                        .child(title(12., p.muted).child("我的笔记"))
                        .child(type_size(14., p.ink).child(entry.body.clone())),
                )
            })
            .when(entry.clipped, |d| {
                d.child(type_size(13., p.amber).child("这里是节选，可回原文继续读。"))
            })
            .child(
                row()
                    .mt(px(4.))
                    .gap(px(8.))
                    .child(self.button(
                        ("pair-context", i),
                        "看上下文",
                        Act::Go(Route::Surrounding(entry.target.clone())),
                        false,
                    ))
                    .child(fill())
                    .child(self.icon(
                        ("pair-copy", i),
                        "copy",
                        "复制这段和出处",
                        Act::Copy(entry.clipboard_text()),
                    )),
            )
    }

    pub(super) fn review(&self, review: &Review) -> Div {
        let n = &review.card;
        let p = self.p;
        let revealed = self.d.revealed;
        self.column()
            .max_w(px(744.))
            .pt(px(if self.compact { 23. } else { 36. }))
            .gap(px(if self.compact { 13. } else { 17. }))
            .child(
                row()
                    .gap(px(8.))
                    .child(glyph("notebook-pen", 16., p.amber))
                    .child(
                        type_size(13., p.muted)
                            .child(format!("回想原文    {} / {}", n.sequence, review.total)),
                    )
                    .child(fill())
                    .child(self.button("to-notes", "摘录本", Act::Go(Route::notebook()), false))
                    .when(revealed, |d| {
                        let (label, route) = if let Some(next) = &n.next_id {
                            ("下一条", Route::Review(next.clone()))
                        } else {
                            ("回到今日", Route::Today(0, 0))
                        };
                        d.child(self.button("next-review", label, Act::Go(route), true))
                    }),
            )
            .child(title(23., p.text).child(n.title.clone()))
            .child(type_size(15., p.ink).child(if n.body.is_empty() {
                "这段话最值得留下的是什么？".into()
            } else {
                format!("当时的笔记    {}", n.body)
            }))
            .child(
                Textarea::new(&self.d.response)
                    .aria_label("我的理解")
                    .h(px(if self.compact { 95. } else { 119. })),
            )
            .child(
                row()
                    .w_full()
                    .flex_wrap()
                    .gap(px(10.))
                    .child(
                        type_size(12.5, p.muted)
                            .flex_1()
                            .min_w_0()
                            .child("草稿随窗口关闭而清空。保存后写入本地摘录本。"),
                    )
                    .when(review.hint.is_some(), |d| {
                        d.child(self.button(
                            "hint",
                            if self.d.review_hint {
                                "收起译文"
                            } else {
                                "译文提示"
                            },
                            Act::ToggleHint,
                            false,
                        ))
                    })
                    .child(self.button("save-answer", "存为批注", Act::SaveReflection, false))
                    .child(
                        self.button(
                            "show-original",
                            if revealed {
                                "收起原文"
                            } else {
                                "核对原文"
                            },
                            Act::RevealQuote,
                            !revealed,
                        )
                        .audit_landmark("show-original"),
                    )
                    .audit_landmark("review-actions"),
            )
            .when_some(
                review.hint.as_ref().filter(|_| self.d.review_hint),
                |d, text| {
                    d.child(
                        col()
                            .bg(rgb(p.soft))
                            .p(px(17.))
                            .gap(px(8.))
                            .rounded(px(12.))
                            .flex_shrink_0()
                            .child(type_size(12.5, p.muted).child("已保存的译文"))
                            .child(
                                type_size(15., p.ink)
                                    .line_height(px(25.))
                                    .child(text.clone()),
                            ),
                    )
                },
            )
            .when(revealed, |d| {
                d.child(
                    col()
                        .bg(rgb(p.soft))
                        .p(px(20.))
                        .gap(px(13.))
                        .rounded(px(13.))
                        .flex_shrink_0()
                        .child(
                            row()
                                .gap(px(7.))
                                .child(glyph("quote", 16., p.amber))
                                .child(
                                    type_size(13., p.muted)
                                        .max_w(relative(0.45))
                                        .truncate()
                                        .child(n.host.clone()),
                                )
                                .when_some(n.position, |d, num| {
                                    d.child(
                                        type_size(13., p.muted).child(format!("·   第 {num} 段")),
                                    )
                                })
                                .child(fill())
                                .when(!self.d.sample, |d| {
                                    d.child(self.button(
                                        "ask-review",
                                        "问这段",
                                        Act::AskReview,
                                        false,
                                    ))
                                })
                                .child(self.button(
                                    "review-source",
                                    "看上下文",
                                    Act::Go(Route::Surrounding(n.target.clone())),
                                    false,
                                )),
                        )
                        .child(
                            Label::new(n.quote.clone().unwrap_or_default())
                                .w_full()
                                .selectable(true)
                                .text_size(px(16.))
                                .line_height(px(28.)),
                        )
                        .when(n.clipped, |e| {
                            e.child(
                                type_size(12.5, p.muted)
                                    .child("这里显示开头部分，可以打开原文继续读。"),
                            )
                        }),
                )
            })
    }
}

impl Clipping {
    fn clipboard_text(&self) -> String {
        let mut text = String::new();
        if let Some(quote) = &self.quote {
            text.push_str(quote);
            text.push_str("\n\n");
        }
        if !self.body.is_empty() {
            text.push_str("笔记  ");
            text.push_str(&self.body);
            text.push_str("\n\n");
        }
        if self.clipped {
            text.push_str("（节选）\n");
        }
        text.push_str(&format!("《{}》  {}", self.title, self.host));
        if !self.captured.is_empty() {
            text.push_str(&format!("  收录于 {}", self.captured));
        }
        if let Some(n) = self.position {
            text.push_str(&format!("  第 {n} 段"));
        }
        text
    }
}
