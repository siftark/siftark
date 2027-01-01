use super::*;

impl Ui<'_, '_> {
    pub(super) fn companion(&self, narrow: bool) -> Div {
        let d = self.d;
        let p = self.p;
        let article = if let Page::Article(a) = &d.page {
            Some(a.as_ref())
        } else {
            None
        };
        let chat = article.and_then(|a| a.chat.as_ref());
        let writable =
            !d.sample && chat.is_none_or(|c| !c.full || c.active.as_ref().is_some_and(Run::busy));
        col()
            .w(px(if narrow { 342. } else { 378. }))
            .flex_shrink_0()
            .bg(rgb(p.paper))
            .border_l_1()
            .border_color(rgb(p.line))
            .child(
                row()
                    .h(px(52.))
                    .pl(px(17.))
                    .pr(px(11.))
                    .gap(px(4.))
                    .flex_shrink_0()
                    .border_b_1()
                    .border_color(rgb(p.line))
                    .child(glyph("messages-square", 16., p.ink))
                    .child(title(14., p.text).ml(px(4.)).child("伴读"))
                    .child(fill())
                    .when_some(chat, |e, c| {
                        e.child(self.icon(
                            "open-thread",
                            "arrow-up-right",
                            "单独查看对话",
                            Act::Go(Route::Chat(c.id.clone())),
                        ))
                        .child(self.icon(
                            "fresh-context",
                            "square-pen",
                            "本篇的其他对话与新问题",
                            Act::Companion(None),
                        ))
                    })
                    .child(self.icon("close-companion", "x", "收起伴读", Act::CloseCompanion)),
            )
            .when_some(article, |d, a| {
                d.child(
                    col()
                        .px(px(18.))
                        .py(px(12.))
                        .gap(px(5.))
                        .bg(rgb(p.side))
                        .flex_shrink_0()
                        .child(
                            row()
                                .gap(px(5.))
                                .child(glyph("book-open", 14., p.muted))
                                .child(type_size(12., p.muted).child("当前版本"))
                                .child(fill())
                                .when(self.d.sample, |d| {
                                    d.child(type_size(12., p.muted).child("本地示例"))
                                })
                                .when(!self.d.sample, |d| {
                                    d.child(
                                        press(
                                            "thread-model",
                                            Act::Ai(AiAction::Tab(AiTab::Models)),
                                            self.cx,
                                        )
                                        .max_w(relative(0.58))
                                        .child(type_size(12., p.muted).truncate().child("AI 设置")),
                                    )
                                }),
                        )
                        .child(title(14., p.ink).truncate().child(a.title.clone())),
                )
                .child(
                    col()
                        .id("side-chat")
                        .track_scroll(&self.d.chat_scroll)
                        .overflow_y_scroll()
                        .flex_1()
                        .min_h_0()
                        .child(if let Some(c) = chat {
                            self.conversation(c)
                        } else {
                            self.companion_start(a)
                        }),
                )
                .when(writable, |e| e.child(self.composer()))
                .when(self.d.sample, |e| {
                    e.child(
                        type_size(12.5, p.muted)
                            .px(px(17.))
                            .py(px(15.))
                            .border_t_1()
                            .border_color(rgb(p.line))
                            .child("体验库只读示例对话。完整版可对本篇提问。"),
                    )
                })
            })
    }

    fn companion_start(&self, a: &Article) -> Div {
        let p = self.p;
        let d = self.d;
        col()
            .p(px(18.))
            .gap(px(12.))
            .flex_shrink_0()
            .when(!a.threads.is_empty(), |e| {
                e.child(title(13., p.muted).child("本篇对话")).children(
                    a.threads.iter().enumerate().map(|(i, thread)| {
                        press(
                            ("thread", i),
                            Act::Companion(Some(thread.id.clone())),
                            self.cx,
                        )
                        .flex()
                        .items_center()
                        .gap(px(9.))
                        .rounded(px(10.))
                        .p(px(12.))
                        .bg(rgb(p.soft))
                        .hover(move |s| s.bg(rgb(p.hover)))
                        .child(glyph("message-circle", 15., p.ink))
                        .child(
                            type_size(14., p.ink)
                                .flex_1()
                                .line_clamp(2)
                                .child(thread.title.clone()),
                        )
                        .child(glyph("chevron-right", 14., p.hint))
                    }),
                )
            })
            .when(d.sample && a.threads.is_empty(), |e| {
                e.child(title(16., p.ink).child("这篇还没有示例对话"))
                    .child(
                        type_size(14., p.muted)
                            .child("在最近对话里打开一个例子，点来源就能回到对应原文。"),
                    )
                    .child(self.button(
                        "browse-samples",
                        "查看对话",
                        Act::Go(Route::History(String::new(), 1)),
                        false,
                    ))
            })
            .when(!d.sample, |e| {
                e.child(title(16., p.text).mt(px(14.)).child("从原文开始"))
                    .child(type_size(13., p.muted).line_height(px(21.)).child(
                        "把鼠标移到一段文字上，点对话图标即可带上这段原文。发出前可以修改问题。",
                    ))
                    .children(
                        [
                            "这篇文章的主要观点是什么？",
                            "哪些原文最能支持这些观点？",
                            "作者提到了什么条件或限制？",
                        ]
                        .into_iter()
                        .enumerate()
                        .map(|(i, q)| {
                            press(("prompt", i), Act::Edit(q.into()), self.cx)
                                .flex()
                                .w_full()
                                .min_w_0()
                                .gap(px(9.))
                                .items_center()
                                .p(px(12.))
                                .rounded(px(10.))
                                .border_1()
                                .border_color(rgb(p.line))
                                .hover(move |s| s.bg(rgb(p.soft)))
                                .child(type_size(13.5, p.ink).flex_1().min_w_0().child(q))
                                .child(glyph("arrow-up-right", 14., p.muted))
                        }),
                    )
            })
            .when(!d.sample && !d.chat_ready(), |e| {
                e.child(
                    type_size(12.5, p.amber)
                        .line_height(px(21.))
                        .child("需要先启用 AI。未发出的草稿会保留在本机窗口中。"),
                )
            })
    }
}
