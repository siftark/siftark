use super::*;
use std::sync::{Arc, OnceLock};

fn cover(renderer: SvgRenderer) -> Arc<RenderImage> {
    static WINDOW: OnceLock<Arc<RenderImage>> = OnceLock::new();
    WINDOW
        .get_or_init(|| {
            Image::from_bytes(
                ImageFormat::Svg,
                include_bytes!("../../art/reading-window.svg").to_vec(),
            )
            .to_image_data(renderer)
            .expect("embedded reading illustration")
        })
        .clone()
}

pub(crate) fn prepare_cover(cx: &App) {
    let renderer = cx.svg_renderer();
    cx.background_executor()
        .spawn(async move {
            cover(renderer);
        })
        .detach();
}

impl ReadingPick {
    fn open(&self) -> Act {
        if self.passage {
            Act::Go(Route::Surrounding(self.target.clone()))
        } else {
            Act::StartReading(self.start())
        }
    }
    fn detail(&self) -> String {
        if self.passage {
            format!(
                "{}   ·   全文约 {} 分钟",
                self.host,
                self.minutes.unwrap_or(1)
            )
        } else if let Some(n) = self.position {
            format!("{}   ·   第 {n} 段", self.host)
        } else {
            format!("{}   ·   约 {} 分钟", self.host, self.minutes.unwrap_or(1))
        }
    }
}

impl Ui<'_, '_> {
    pub(super) fn segment(
        &self,
        id: &'static str,
        text: impl Into<SharedString>,
        active: bool,
        target: Route,
    ) -> Stateful<Div> {
        let p = self.p;
        press(id, Act::Go(target), self.cx)
            .h(px(27.))
            .px(px(if self.compact { 8. } else { 12. }))
            .flex()
            .items_center()
            .justify_center()
            .text_size(px(12.5))
            .rounded(px(7.))
            .flex_shrink_0()
            .text_color(rgb(if active { p.text } else { p.muted }))
            .when(active, |d| {
                d.bg(rgb(if p.dark { p.hover } else { p.paper }))
                    .shadow_sm()
                    .font_weight(FontWeight::MEDIUM)
            })
            .when(!active, |d| d.hover(move |s| s.text_color(rgb(p.text))))
            .child(text.into())
    }

    fn feature(&self, article: &ReadingPick, swap: Option<Route>) -> Stateful<Div> {
        let p = self.p;
        let compact = self.compact;
        let (bg, fg, muted) = if p.dark {
            (0x233332, 0xc2ded3, 0xa2b9ae)
        } else {
            (0xf0f4ee, 0x306457, 0x516e65)
        };
        let lead = if article.passage {
            "长文试读"
        } else if article.position.is_some() {
            "接着读"
        } else if article.read {
            "值得重读"
        } else if article.pinned {
            "从置顶开始"
        } else {
            "从这篇开始"
        };
        press("feature", article.open(), self.cx)
            .flex()
            .items_center()
            .w_full()
            .rounded(px(17.))
            .overflow_hidden()
            .bg(rgb(bg))
            .px(px(if compact { 18. } else { 26. }))
            .py(px(18.))
            .flex_shrink_0()
            .gap(px(if compact { 10. } else { 16. }))
            .child(
                col()
                    .flex_1()
                    .gap(px(7.))
                    .child(
                        row()
                            .gap(px(7.))
                            .child(glyph(
                                if article.position.is_some() {
                                    "bookmark"
                                } else {
                                    "book-open"
                                },
                                14.,
                                fg,
                            ))
                            .child(title(12.5, fg).flex_shrink_0().child(lead))
                            .child(type_size(12., muted).truncate().child(article.detail())),
                    )
                    .child(
                        title(if compact { 19. } else { 23. }, p.text)
                            .line_clamp(2)
                            .child(article.title.clone()),
                    )
                    .child(
                        type_size(14., p.ink)
                            .line_height(px(23.))
                            .line_clamp(2)
                            .child(article.excerpt.clone()),
                    )
                    .child(
                        row()
                            .mt(px(9.))
                            .gap(px(7.))
                            .child(self.button(
                                "start-reading",
                                if article.passage {
                                    "先读一段"
                                } else if article.position.is_some() {
                                    "继续阅读"
                                } else {
                                    "开始阅读"
                                },
                                article.open(),
                                true,
                            ))
                            .when_some(swap, |d, r| {
                                d.child(
                                    press("next-feature", Act::Go(r), self.cx)
                                        .flex()
                                        .items_center()
                                        .gap(px(5.))
                                        .px(px(10.))
                                        .h(px(30.))
                                        .rounded(px(7.))
                                        .hover(move |s| {
                                            s.bg(rgb(if p.dark { 0x354846 } else { 0xe0e9de }))
                                        })
                                        .child(glyph("shuffle", 14., fg))
                                        .child(type_size(12.5, fg).child("换一篇")),
                                )
                            }),
                    ),
            )
            .child(
                img(cover(self.cx.svg_renderer()))
                    .w(px(if compact { 140. } else { 250. }))
                    .h(px(if compact { 120. } else { 160. }))
                    .flex_shrink_0()
                    .object_fit(ObjectFit::Contain),
            )
    }

    pub(super) fn today(&self, day: &Daily) -> Div {
        let Route::Today(minutes, offset) = self.d.route else {
            unreachable!()
        };
        let p = self.p;
        let feature = day
            .resume
            .as_ref()
            .or_else(|| day.picks.first())
            .or(day.passage.as_ref());
        let others = day
            .picks
            .iter()
            .skip(usize::from(day.resume.is_none()))
            .take(3);
        let more = if day.resume.is_some() {
            "也可以读"
        } else {
            "再读几篇"
        };
        let count = if day.passage.is_some() {
            day.readable
        } else {
            day.eligible
        };
        let swap = (count > 1).then(|| Route::Today(minutes, (offset + 1) % count));
        let queue = col()
            .flex_1()
            .gap(px(2.))
            .child(
                row()
                    .gap(px(8.))
                    .h(px(30.))
                    .mb(px(5.))
                    .child(title(16., p.text).child(if others.len() > 0 {
                        more
                    } else {
                        "阅读清单"
                    }))
                    .child(fill())
                    .when(day.resume.is_some(), |d| {
                        d.when_some(swap.clone(), |e, r| {
                            e.child(self.icon("more-picks", "shuffle", "换一组", Act::Go(r)))
                        })
                    })
                    .child(
                        press("all-reading", Act::Go(Route::home()), self.cx)
                            .flex()
                            .items_center()
                            .gap(px(2.))
                            .child(type_size(12.5, p.muted).child("全部收藏"))
                            .child(glyph("chevron-right", 13., p.hint)),
                    ),
            )
            .when(others.len() == 0, |d| {
                d.child(type_size(13.5, p.muted).py(px(12.)).child(if minutes > 0 {
                    "没有更短的文章。可先读一段，或放宽时长。"
                } else {
                    "收藏下一篇文章后，会在这里看到更多选择。"
                }))
            })
            .children(others.enumerate().map(|(i, a)| {
                press(("also-read", i), a.open(), self.cx)
                    .flex()
                    .items_center()
                    .gap(px(13.))
                    .py(px(11.))
                    .px(px(6.))
                    .mx(px(-6.))
                    .rounded(px(8.))
                    .hover(move |s| s.bg(rgb(p.soft)))
                    .child(
                        type_size(12.5, p.hint)
                            .flex_shrink_0()
                            .font_family("Menlo")
                            .child(format!("{:02}", i + 1)),
                    )
                    .child(
                        col()
                            .flex_1()
                            .gap(px(3.))
                            .child(title(14.5, p.ink).truncate().child(a.title.clone()))
                            .child(
                                row()
                                    .gap(px(7.))
                                    .when(a.pinned, |d| d.child(glyph("pin", 12., p.amber)))
                                    .when(a.read, |d| {
                                        d.child(
                                            type_size(12., p.good).flex_shrink_0().child("已读"),
                                        )
                                    })
                                    .child(type_size(12.5, p.muted).truncate().child(a.detail())),
                            ),
                    )
                    .child(glyph("arrow-up-right", 14., p.hint))
            }));
        let reminder = col()
            .gap(px(10.))
            .p(px(17.))
            .bg(rgb(if p.dark { 0x302d27 } else { 0xfaf6ed }))
            .rounded(px(13.))
            .flex_shrink_0()
            .when(!self.compact, |e| e.w(px(267.)))
            .child(
                row()
                    .gap(px(8.))
                    .child(glyph("notebook-pen", 17., p.amber))
                    .child(title(14., p.ink).child("回看摘录"))
                    .child(fill())
                    .when(day.review_count > 0, |e| {
                        e.child(type_size(12., p.muted).child(format!("{} 段", day.review_count)))
                    }),
            )
            .when_some(day.recall.as_ref(), |e, n| {
                e.child(
                    type_size(15., p.text)
                        .line_height(px(24.))
                        .line_clamp(3)
                        .child(if !n.body.is_empty() {
                            n.body.clone()
                        } else {
                            n.quote.clone().unwrap_or_default()
                        }),
                )
                .child(type_size(12.5, p.muted).truncate().child(n.title.clone()))
                .child(
                    row()
                        .mt(px(4.))
                        .gap(px(10.))
                        .child(self.button(
                            "recall",
                            "回想原文",
                            Act::Go(Route::Review(n.id.clone())),
                            false,
                        ))
                        .child(
                            press("recall-origin", Act::Locate(n.target.clone()), self.cx)
                                .child(type_size(13., p.amber).child("看出处")),
                        ),
                )
            })
            .when(day.recall.is_none(), |e| {
                e.child(
                    type_size(14., p.ink)
                        .line_height(px(23.))
                        .child("读到想记住的话，把鼠标移到段落上，点荧光笔就能摘录原文。"),
                )
                .child(
                    press("recall-open", Act::Go(Route::notebook()), self.cx)
                        .child(type_size(13., p.amber).child("打开摘录本")),
                )
            });
        self.column()
            .max_w(px(898.))
            .gap(px(19.))
            .child(
                row()
                    .w_full()
                    .gap(px(9.))
                    .child(
                        title(if self.compact { 18. } else { 22. }, p.text)
                            .truncate()
                            .child(day.date.clone()),
                    )
                    .child(fill())
                    .child(
                        row()
                            .bg(rgb(p.soft))
                            .rounded(px(9.))
                            .p(px(3.))
                            .child(self.segment(
                                "any-length",
                                "不限",
                                minutes == 0,
                                Route::Today(0, 0),
                            ))
                            .child(self.segment(
                                "five",
                                "5 分钟内",
                                minutes == 5,
                                Route::Today(5, 0),
                            ))
                            .child(self.segment(
                                "fifteen",
                                "15 分钟内",
                                minutes == 15,
                                Route::Today(15, 0),
                            ))
                            .id("budget-hint")
                            .tooltip(|w, cx| {
                                Tooltip::new("每篇按约 400 字/分钟估算。保留上次阅读位置。")
                                    .build(w, cx)
                            }),
                    ),
            )
            .when_some(feature, |d, a| {
                d.child(self.feature(a, swap.filter(|_| day.resume.is_none())))
            })
            .when(feature.is_none(), |d| {
                d.child(
                    col()
                        .items_center()
                        .gap(px(12.))
                        .pb(px(12.))
                        .child(
                            img(cover(self.cx.svg_renderer()))
                                .w(px(218.))
                                .h(px(134.))
                                .object_fit(ObjectFit::Contain),
                        )
                        .child(title(19., p.text).child(if day.readable > 0 {
                            "没有符合时长的文章"
                        } else {
                            "从一篇想读的文章开始"
                        }))
                        .child(type_size(14., p.muted).child(if day.readable > 0 {
                            "放宽时间，就能看到其余的选读。"
                        } else {
                            "有了可读正文，就能在这里选读和续读。"
                        }))
                        .child(if day.readable > 0 {
                            self.button(
                                "remove-budget",
                                "查看全部时长",
                                Act::Go(Route::Today(0, 0)),
                                true,
                            )
                            .into_any_element()
                        } else if self.d.sample {
                            self.button("collect-first", "新建收藏", Act::Go(Route::Capture), true)
                                .into_any_element()
                        } else {
                            row()
                                .flex_wrap()
                                .justify_center()
                                .gap(px(8.))
                                .child(self.button(
                                    "today-open-sample",
                                    "体验内置示例库",
                                    Act::OpenSampleVault,
                                    true,
                                ))
                                .when(self.d.sample_partial_error, |r| {
                                    r.child(self.button(
                                        "today-reset-sample",
                                        "重置体验库目录",
                                        Act::ResetSampleVault,
                                        false,
                                    ))
                                })
                                .child(self.button(
                                    "today-pick-vault",
                                    "选择已有资料库",
                                    Act::ChooseLibraryRoot,
                                    false,
                                ))
                                .child(self.button(
                                    "today-open-mcp",
                                    "连接 AI 助手 (MCP)",
                                    Act::OpenMcpSetup,
                                    false,
                                ))
                                .child(self.button(
                                    "collect-first",
                                    "新建收藏",
                                    Act::Go(Route::Capture),
                                    false,
                                ))
                                .into_any_element()
                        }),
                )
            })
            .when(feature.is_some() || day.recall.is_some(), |d| {
                d.child(
                    div()
                        .flex()
                        .items_start()
                        .gap(px(27.))
                        .w_full()
                        .when(self.compact, |e| e.flex_col().items_stretch())
                        .child(queue)
                        .child(reminder),
                )
            })
    }
}
