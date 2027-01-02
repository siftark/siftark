use super::*;
use crate::i18n::UiLocale;
use gpui_component::label::Label;

impl Ui<'_, '_> {
    pub(super) fn notebook(&self, list: &Listing<Clipping>) -> Div {
        let Route::Notebook(text, kind, _) = &self.d.route else {
            unreachable!()
        };
        let p = self.p;
        let locale = self.d.locale;
        let total_label = match locale {
            UiLocale::ZhCn => format!("{} 条", list.total),
            UiLocale::EnUs => {
                if list.total == 1 {
                    "1 item".into()
                } else {
                    format!("{} items", list.total)
                }
            }
        };
        self.column()
            .gap(px(12.))
            .child(
                row()
                    .w_full()
                    .flex_wrap()
                    .gap(px(9.))
                    .mb(px(4.))
                    .child(
                        title(22., p.text)
                            .flex_shrink_0()
                            .child(self.t("摘录本", "Notebook")),
                    )
                    .child(type_size(13., p.muted).flex_shrink_0().child(total_label))
                    .child(fill())
                    .child(
                        row().bg(rgb(p.soft)).rounded(px(9.)).p(px(3.)).children(
                            [
                                ("all", self.t("全部", "All")),
                                ("extract", self.t("原文摘录", "Highlights")),
                                ("comment", self.t("我的笔记", "Notes")),
                            ]
                            .into_iter()
                            .map(|(k, s)| {
                                self.segment(k, s, *kind == k, Route::Notebook(text.clone(), k, 1))
                            }),
                        ),
                    ),
            )
            .when_some(self.d.first_passage.as_ref(), |d, left| {
                let banner = match locale {
                    UiLocale::ZhCn => format!("已选《{}》 · 再选一段对照", left.title),
                    UiLocale::EnUs => {
                        format!(
                            "Selected “{}” · Pick another passage to compare",
                            left.title
                        )
                    }
                };
                d.child(
                    row()
                        .flex_wrap()
                        .gap(px(9.))
                        .p(px(9.))
                        .bg(rgb(p.soft))
                        .rounded(px(9.))
                        .child(glyph("columns-2", 16., p.accent))
                        .child(type_size(13., p.ink).flex_1().truncate().child(banner))
                        .child(self.button(
                            "unpair",
                            self.t("取消", "Cancel"),
                            Act::Pair(None),
                            false,
                        )),
                )
            })
            .when(list.total == 0, |d| {
                d.child(self.empty(
                    "notebook-pen",
                    self.t("这里还没有内容", "Nothing in your notebook yet"),
                    if text.is_empty() {
                        self.t(
                            "阅读时把鼠标移到段落上，可以摘录或批注。",
                            "Hover any paragraph while reading to highlight or add a note.",
                        )
                    } else {
                        self.t(
                            "换个关键词，或切换上方的范围。",
                            "Try another keyword or switch the filter above.",
                        )
                    },
                ))
            })
            .children(list.items.iter().enumerate().map(|(i, n)| {
                let selected_pair = self
                    .d
                    .first_passage
                    .as_ref()
                    .is_some_and(|first| first.id == n.id);
                let pairing_active = self.d.first_passage.is_some();
                let pair_tip = if selected_pair {
                    self.t("已选为对照项（点击取消）", "Selected for compare")
                } else if pairing_active {
                    self.t("与已选摘录对照", "Compare with selected passage")
                } else {
                    self.t("原文对照", "Compare passages")
                };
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
                                let para = match locale {
                                    UiLocale::ZhCn => format!("第 {num} 段"),
                                    UiLocale::EnUs => format!("Para {num}"),
                                };
                                d.child(type_size(12., p.hint).flex_shrink_0().child(para))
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
                            .w_full()
                            .flex_wrap()
                            .gap(px(8.))
                            .child(type_size(12., p.muted).truncate().child(n.host.clone()))
                            .child(fill())
                            .child(self.button(
                                ("view-note", i),
                                if n.quote.is_some() {
                                    self.t("回到原文", "Open")
                                } else {
                                    self.t("打开笔记", "Open Note")
                                },
                                Act::OpenHit(n.target.clone(), Panel::Notes, Some(n.id.clone())),
                                false,
                            ))
                            .when(n.quote.is_some(), |d| {
                                d.child(self.button(
                                    ("review", i),
                                    self.t("回想", "Recall"),
                                    Act::Go(Route::Review(n.id.clone())),
                                    false,
                                ))
                                .child(
                                    press(("pair", i), Act::Pair(Some(n.id.clone())), self.cx)
                                        .size(px(29.))
                                        .rounded(px(7.))
                                        .flex()
                                        .items_center()
                                        .justify_center()
                                        .flex_shrink_0()
                                        .when(selected_pair || pairing_active, |el| {
                                            el.bg(rgb(p.wash))
                                        })
                                        .hover(move |s| s.bg(rgb(p.hover)))
                                        .tooltip(move |w, cx| Tooltip::new(pair_tip).build(w, cx))
                                        .child(glyph(
                                            "columns-2",
                                            15.,
                                            if selected_pair || pairing_active {
                                                p.accent
                                            } else {
                                                p.muted
                                            },
                                        )),
                                )
                            })
                            .child(self.icon(
                                ("copy-note", i),
                                "copy",
                                self.t("复制摘录与笔记", "Copy highlight & note"),
                                Act::Copy(n.clipboard_text(locale)),
                            )),
                    )
            }))
            .child(self.pages(list, |page| Route::Notebook(text.clone(), kind, page)))
    }

    pub(super) fn compare(&self, pair: &Comparison) -> Div {
        let p = self.p;
        let locale = self.d.locale;
        let flip = Act::Go(Route::Compare(pair.right.id.clone(), pair.left.id.clone()));
        let copy = Act::Copy(format!(
            "A\n{}\n\nB\n{}",
            pair.left.clipboard_text(locale),
            pair.right.clipboard_text(locale)
        ));
        self.column()
            .max_w(px(1060.))
            .pt(px(35.))
            .gap(px(21.))
            .child(
                row()
                    .w_full()
                    .flex_wrap()
                    .gap(px(9.))
                    .child(title(23., p.text).child(self.t("原文对照", "Compare Passages")))
                    .child(fill())
                    .child(self.icon(
                        "flip",
                        "arrow-left-right",
                        self.t("互换位置", "Swap sides"),
                        flip,
                    ))
                    .child(self.button("copy-pair", self.t("复制两段", "Copy Both"), copy, false))
                    .child(self.button(
                        "back-notes",
                        self.t("摘录本", "Notebook"),
                        Act::Go(Route::notebook()),
                        false,
                    )),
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
        let locale = self.d.locale;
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
        let captured_label = match locale {
            UiLocale::ZhCn => format!("收录于 {date}"),
            UiLocale::EnUs => format!("Captured {date}"),
        };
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
                        self.t("查看原文与上下文", "View source in context"),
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
                    .child(type_size(12., p.muted).truncate().child(captured_label))
                    .when_some(entry.position, |d, n| {
                        let para = match locale {
                            UiLocale::ZhCn => format!("第 {n} 段"),
                            UiLocale::EnUs => format!("Para {n}"),
                        };
                        d.child(title(12., ink).flex_shrink_0().child(para))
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
                        .child(title(12., p.muted).child(self.t("我的笔记", "My Note")))
                        .child(type_size(14., p.ink).child(entry.body.clone())),
                )
            })
            .when(entry.clipped, |d| {
                d.child(type_size(13., p.amber).child(self.t(
                    "这里是节选，可回原文继续读。",
                    "Showing an excerpt — open the source to read the full passage.",
                )))
            })
            .child(
                row()
                    .mt(px(4.))
                    .gap(px(8.))
                    .child(self.button(
                        ("pair-context", i),
                        self.t("看上下文", "View Context"),
                        Act::Go(Route::Surrounding(entry.target.clone())),
                        false,
                    ))
                    .child(fill())
                    .child(self.icon(
                        ("pair-copy", i),
                        "copy",
                        self.t("复制这段和出处", "Copy passage & citation"),
                        Act::Copy(entry.clipboard_text(locale)),
                    )),
            )
    }

    pub(super) fn review(&self, review: &Review) -> Div {
        let n = &review.card;
        let p = self.p;
        let locale = self.d.locale;
        let revealed = self.d.revealed;
        let counter_label = match locale {
            UiLocale::ZhCn => format!("回想原文    {} / {}", n.sequence, review.total),
            UiLocale::EnUs => format!("Recall   {} / {}", n.sequence, review.total),
        };
        let prompt_line = if n.body.is_empty() {
            self.t(
                "这段话最值得留下的是什么？",
                "What made this passage worth remembering?",
            )
            .into()
        } else {
            match locale {
                UiLocale::ZhCn => format!("当时的笔记    {}", n.body),
                UiLocale::EnUs => format!("Your note   {}", n.body),
            }
        };
        self.column()
            .max_w(px(744.))
            .pt(px(if self.compact { 23. } else { 36. }))
            .gap(px(if self.compact { 13. } else { 17. }))
            .child(
                row()
                    .w_full()
                    .flex_wrap()
                    .gap(px(8.))
                    .child(glyph("notebook-pen", 16., p.amber))
                    .child(type_size(13., p.muted).child(counter_label))
                    .child(fill())
                    .child(self.button(
                        "to-notes",
                        self.t("摘录本", "Notebook"),
                        Act::Go(Route::notebook()),
                        false,
                    ))
                    .when(revealed, |d| {
                        let (label, route) = if let Some(next) = &n.next_id {
                            (self.t("下一条", "Next"), Route::Review(next.clone()))
                        } else {
                            (self.t("回到今日", "Back to Today"), Route::Today(0, 0))
                        };
                        d.child(self.button("next-review", label, Act::Go(route), true))
                    }),
            )
            .child(title(23., p.text).child(n.title.clone()))
            .child(type_size(15., p.ink).child(prompt_line))
            .child(
                Textarea::new(&self.d.response)
                    .aria_label(self.t("我的理解", "My reflection"))
                    .h(px(if self.compact { 95. } else { 119. })),
            )
            .child(
                row()
                    .w_full()
                    .flex_wrap()
                    .gap(px(10.))
                    .child(type_size(12.5, p.muted).flex_1().min_w_0().child(self.t(
                        "草稿随窗口关闭而清空。保存后写入本地摘录本。",
                        "Draft clears when the window closes. Save to add it to your local notebook.",
                    )))
                    .when(review.hint.is_some(), |d| {
                        d.child(self.button(
                            "hint",
                            if self.d.review_hint {
                                self.t("收起译文", "Hide Translation")
                            } else {
                                self.t("译文提示", "Translation Hint")
                            },
                            Act::ToggleHint,
                            false,
                        ))
                    })
                    .child(self.button(
                        "save-answer",
                        self.t("存为批注", "Save Note"),
                        Act::SaveReflection,
                        false,
                    ))
                    .child(
                        self.button(
                            "show-original",
                            if revealed {
                                self.t("收起原文", "Hide Original")
                            } else {
                                self.t("核对原文", "Reveal Original")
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
                            .child(
                                type_size(12.5, p.muted)
                                    .child(self.t("已保存的译文", "Saved Translation")),
                            )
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
                                .w_full()
                                .flex_wrap()
                                .gap(px(7.))
                                .child(glyph("quote", 16., p.amber))
                                .child(
                                    type_size(13., p.muted)
                                        .max_w(relative(0.45))
                                        .truncate()
                                        .child(n.host.clone()),
                                )
                                .when_some(n.position, |d, num| {
                                    let para = match locale {
                                        UiLocale::ZhCn => format!("·   第 {num} 段"),
                                        UiLocale::EnUs => format!("· Para {num}"),
                                    };
                                    d.child(type_size(13., p.muted).child(para))
                                })
                                .child(fill())
                                .when(!self.d.sample, |d| {
                                    d.child(self.button(
                                        "ask-review",
                                        self.t("问这段", "Ask About This"),
                                        Act::AskReview,
                                        false,
                                    ))
                                })
                                .child(self.button(
                                    "review-source",
                                    self.t("看上下文", "View Context"),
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
                            e.child(type_size(12.5, p.muted).child(self.t(
                                "这里显示开头部分，可以打开原文继续读。",
                                "Showing the beginning of the passage — open the source to read more.",
                            )))
                        }),
                )
            })
    }
}

impl Clipping {
    fn clipboard_text(&self, locale: UiLocale) -> String {
        let mut text = String::new();
        if let Some(quote) = &self.quote {
            text.push_str(quote);
            text.push_str("\n\n");
        }
        if !self.body.is_empty() {
            text.push_str(crate::i18n::t(locale, "笔记  ", "Note: "));
            text.push_str(&self.body);
            text.push_str("\n\n");
        }
        if self.clipped {
            text.push_str(crate::i18n::t(locale, "（节选）\n", "(Excerpt)\n"));
        }
        match locale {
            UiLocale::ZhCn => text.push_str(&format!("《{}》  {}", self.title, self.host)),
            UiLocale::EnUs => text.push_str(&format!("{} — {}", self.title, self.host)),
        }
        if !self.captured.is_empty() {
            match locale {
                UiLocale::ZhCn => text.push_str(&format!("  收录于 {}", self.captured)),
                UiLocale::EnUs => text.push_str(&format!(" · Captured {}", self.captured)),
            }
        }
        if let Some(n) = self.position {
            match locale {
                UiLocale::ZhCn => text.push_str(&format!("  第 {n} 段")),
                UiLocale::EnUs => text.push_str(&format!(" · Para {n}")),
            }
        }
        text
    }
}
