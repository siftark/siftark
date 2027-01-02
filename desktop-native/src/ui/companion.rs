use super::*;
use crate::i18n::{self, UiLocale};

fn companion_video_status(locale: UiLocale, a: &Article) -> Option<(String, bool, bool)> {
    if a.needs_reparse {
        return Some((
            i18n::t(
                locale,
                "旧版文本 · 建议重新解析",
                "Legacy text · Reparse recommended",
            )
            .into(),
            false,
            false,
        ));
    }
    if let Some(tx) = &a.transcription {
        let active_action = tx
            .action
            .as_ref()
            .is_some_and(|act| matches!(act.state.as_str(), "confirmed" | "queued" | "running"));
        if tx.chunk_total > 0
            && (active_action || matches!(tx.state.as_str(), "running" | "queued"))
        {
            let label = match locale {
                UiLocale::ZhCn => format!("正在转写 {}/{} 段", tx.chunk_done, tx.chunk_total),
                UiLocale::EnUs => format!("Transcribing {}/{}", tx.chunk_done, tx.chunk_total),
            };
            return Some((label, true, false));
        }
        if let Some(act) = tx
            .action
            .as_ref()
            .filter(|act| matches!(act.state.as_str(), "confirmed" | "queued" | "running"))
        {
            let label = match (act.segment, act.total_segments) {
                (Some(s), Some(t)) if t > 0 => match locale {
                    UiLocale::ZhCn => format!("正在转写 {s}/{t} 段"),
                    UiLocale::EnUs => format!("Transcribing {s}/{t}"),
                },
                _ => i18n::t(locale, "正在转写…", "Transcribing…").into(),
            };
            return Some((label, true, false));
        }
        if tx.can_start_local || tx.can_request_local {
            let label = if a
                .video_metadata
                .as_ref()
                .is_some_and(|v| !v.description.trim().is_empty())
                || !a.docs.is_empty()
            {
                i18n::t(
                    locale,
                    "待转写 · 仅含标题/简介",
                    "Pending transcript · Title & description only",
                )
            } else {
                i18n::t(locale, "待转写 · 尚未生成文字稿", "Pending transcript")
            };
            return Some((label.into(), false, tx.can_start_local));
        }
    }
    if let Some(sp) = a.stage_progress.as_ref().filter(|sp| {
        matches!(
            sp.status.as_str(),
            "working" | "waiting" | "running" | "queued"
        )
    }) {
        let label = if !sp.label.is_empty() {
            sp.label.clone()
        } else {
            i18n::t(locale, "正在整理…", "Processing…").into()
        };
        return Some((label, true, false));
    }
    if a.is_video_like() && !a.readable {
        let label = if a
            .video_metadata
            .as_ref()
            .is_some_and(|v| !v.description.trim().is_empty())
        {
            i18n::t(
                locale,
                "待转写 · 仅含标题/简介",
                "Pending transcript · Title & description only",
            )
        } else {
            i18n::t(locale, "待转写 · 尚未生成文字稿", "Pending transcript")
        };
        return Some((label.into(), false, false));
    }
    None
}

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
                    .child(
                        title(14., p.text)
                            .ml(px(4.))
                            .child(self.t("伴读", "Companion")),
                    )
                    .child(fill())
                    .when_some(chat, |e, c| {
                        e.child(self.icon(
                            "open-thread",
                            "arrow-up-right",
                            self.t("单独查看对话", "Open full chat"),
                            Act::Go(Route::Chat(c.id.clone())),
                        ))
                        .child(self.icon(
                            "fresh-context",
                            "square-pen",
                            self.t("本篇的其他对话与新问题", "Other chats & new question"),
                            Act::Companion(None),
                        ))
                    })
                    .child(self.icon(
                        "close-companion",
                        "x",
                        self.t("收起伴读", "Close companion"),
                        Act::CloseCompanion,
                    )),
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
                                .child(
                                    type_size(12., p.muted)
                                        .child(self.t("当前版本", "Current version")),
                                )
                                .child(fill())
                                .when(self.d.sample, |d| {
                                    d.child(
                                        type_size(12., p.muted)
                                            .child(self.t("本地示例", "Local sample")),
                                    )
                                })
                                .when(!self.d.sample, |d| {
                                    d.child(
                                        press(
                                            "thread-model",
                                            Act::Ai(AiAction::Tab(AiTab::Models)),
                                            self.cx,
                                        )
                                        .max_w(relative(0.58))
                                        .child(
                                            type_size(12., p.muted)
                                                .truncate()
                                                .child(self.t("AI 设置", "AI Settings")),
                                        ),
                                    )
                                }),
                        )
                        .child(title(14., p.ink).truncate().child(a.title.clone()))
                        .when_some(
                            companion_video_status(self.d.locale, a),
                            |c, (status_text, is_working, show_start)| {
                                let (ink, bg) = if is_working {
                                    (p.accent, p.wash)
                                } else {
                                    (p.amber, p.paper)
                                };
                                c.child(
                                    row()
                                        .w_full()
                                        .flex_wrap()
                                        .gap(px(6.))
                                        .pt(px(2.))
                                        .child(self.pill(status_text, ink, bg))
                                        .when(show_start && !self.d.sample, |r| {
                                            r.child(self.button(
                                                "companion-start-local-tx",
                                                self.t("开始本地转写", "Start Local Transcription"),
                                                Act::StartLocalTranscription(
                                                    a.id.clone(),
                                                    a.capture.clone(),
                                                ),
                                                true,
                                            ))
                                        }),
                                )
                            },
                        ),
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
                            .child(self.t(
                                "体验库只读示例对话。完整版可对本篇提问。",
                                "Sample vault chats are read-only. Ask about any clip in your own library.",
                            )),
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
                e.child(title(13., p.muted).child(self.t("本篇对话", "Chats for this clip")))
                    .children(a.threads.iter().enumerate().map(|(i, thread)| {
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
                    }))
            })
            .when(d.sample && a.threads.is_empty(), |e| {
                e.child(
                    title(16., p.ink)
                        .child(self.t("这篇还没有示例对话", "No sample chat for this clip yet")),
                )
                .child(type_size(14., p.muted).child(self.t(
                    "在最近对话里打开一个例子，点来源就能回到对应原文。",
                    "Open a recent sample chat and click any citation to jump to its source.",
                )))
                .child(self.button(
                    "browse-samples",
                    self.t("查看对话", "View Chats"),
                    Act::Go(Route::History(String::new(), 1)),
                    false,
                ))
            })
            .when(!d.sample, |e| {
                let is_untranscribed_video = a.is_video_like() && !a.readable;
                e.child(title(16., p.text).mt(px(14.)).child(if is_untranscribed_video {
                    self.t("基于当前信息提问", "Ask from available info")
                } else {
                    self.t("从原文开始", "Start from the source")
                }))
                .child(type_size(13., p.muted).line_height(px(21.)).child(
                    if is_untranscribed_video {
                        self.t(
                            "当前尚未生成完整文字稿，可以先基于标题和简介提问，或点击上方按钮开始本地转写。",
                            "No full transcript yet. Ask about the title and description, or start local transcription above.",
                        )
                    } else {
                        self.t(
                            "把鼠标移到一段文字上，点对话图标即可带上这段原文。发出前可以修改问题。",
                            "Hover any paragraph and click the chat icon to quote it. You can edit before sending.",
                        )
                    },
                ))
                .children(
                    [
                        self.t(
                            "这篇文章的主要观点是什么？",
                            "What are the main arguments in this piece?",
                        ),
                        self.t(
                            "哪些原文最能支持这些观点？",
                            "Which passages best support these claims?",
                        ),
                        self.t(
                            "作者提到了什么条件或限制？",
                            "What caveats or limitations does the author mention?",
                        ),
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
                    type_size(12.5, p.amber).line_height(px(21.)).child(self.t(
                        "需要先启用 AI。未发出的草稿会保留在本机窗口中。",
                        "Enable AI in Settings first. Unsent drafts stay in this window.",
                    )),
                )
            })
    }
}
