use super::*;
use crate::i18n::UiLocale;
use gpui_component::label::Label;
use std::ops::Range;

// The stored source list is per-message. An arbitrary URL from a model is never actionable.
// Supports both Chinese `[来源1]` (historical & ZH sessions) and English `[Source 1]`.
fn cited_targets(text: &str, sources: &[Source]) -> Vec<(Range<usize>, Target)> {
    let mut matches = Vec::new();
    for marker in ["[来源", "[Source "] {
        for (start, prefix) in text.match_indices(marker) {
            let rest = &text[start + prefix.len()..];
            let Some((digits, _)) = rest.split_once(']') else {
                continue;
            };
            if digits.is_empty() || !digits.bytes().all(|b| b.is_ascii_digit()) {
                continue;
            }
            let Some(index) = digits.parse::<usize>().ok().and_then(|n| n.checked_sub(1)) else {
                continue;
            };
            let Some(target) = sources.get(index).and_then(|s| s.target.clone()) else {
                continue;
            };
            matches.push((start..start + prefix.len() + digits.len() + 1, target));
        }
    }
    matches.sort_by_key(|(range, _)| range.start);
    matches
}

impl Ui<'_, '_> {
    fn code_block(&self, copy_id: SharedString, lang: &str, code_text: String) -> Div {
        let p = self.p;
        let lang_label = lang.trim();
        col()
            .w_full()
            .rounded(px(9.))
            .bg(rgb(p.soft))
            .border_1()
            .border_color(rgb(p.line))
            .overflow_hidden()
            .child(
                row()
                    .w_full()
                    .px(px(11.))
                    .pt(px(6.))
                    .pb(px(2.))
                    .gap(px(6.))
                    .child(type_size(11., p.hint).font_family("Menlo").child(
                        if lang_label.is_empty() {
                            self.t("代码", "code").to_owned()
                        } else {
                            lang_label.to_owned()
                        },
                    ))
                    .child(fill())
                    .child(self.small_icon(
                        copy_id,
                        "copy",
                        self.t("复制代码", "Copy code"),
                        Act::Copy(code_text.clone()),
                    )),
            )
            .child(
                div().w_full().px(px(11.)).pb(px(10.)).pt(px(2.)).child(
                    Label::new(code_text)
                        .w_full()
                        .selectable(true)
                        .font_family("Menlo")
                        .text_size(px(12.5))
                        .line_height(px(20.))
                        .text_color(rgb(p.ink)),
                ),
            )
    }

    pub(super) fn start_chat(&self) -> Div {
        let p = self.p;
        let restart = matches!(&self.d.route, Route::Restart { .. });
        self.column()
            .pt(px(78.))
            .items_center()
            .child(
                row()
                    .size(px(50.))
                    .rounded(px(16.))
                    .justify_center()
                    .bg(rgb(p.soft))
                    .child(glyph("messages-square", 25., p.ink)),
            )
            .child(
                title(24., p.text).mt(px(17.)).child(self.t(
                    "想从收藏里了解什么？",
                    "What would you like to ask your library?",
                )),
            )
            .child(
                type_size(14., p.muted)
                    .mt(px(7.))
                    .mb(px(24.))
                    .child(if restart {
                        self.t(
                            "沿用上一段对话的资料范围。从新问题开始，之前的对话仍可单独查看。",
                            "Keeps the previous chat scope. Your earlier conversation remains available.",
                        )
                    } else {
                        self.t(
                            "回答会带上原文出处。打开一篇资料或一个专题，可以缩小提问范围。",
                            "Answers cite your saved passages. Open a clip or topic to narrow the scope.",
                        )
                    }),
            )
            .children(
                (if restart {
                    [
                        self.t(
                            "这些资料里有哪些要点值得留意？",
                            "What key takeaways stand out across these clips?",
                        ),
                        self.t(
                            "从原文里挑出最能解释核心观点的例子。",
                            "Pull out the best examples from the sources that explain the core idea.",
                        ),
                    ]
                } else {
                    [
                        self.t(
                            "最近收藏了哪些值得再读的内容？",
                            "Which recent clips are most worth revisiting?",
                        ),
                        self.t(
                            "把几篇相关的收藏放在一起比较，列出不同观点。",
                            "Compare related clips and contrast their perspectives.",
                        ),
                    ]
                })
                .into_iter()
                .enumerate()
                .map(|(i, q)| {
                    press(("suggest", i), Act::Edit(q.to_owned()), self.cx)
                        .flex()
                        .items_center()
                        .justify_between()
                        .mb(px(8.))
                        .w_full()
                        .min_w_0()
                        .max_w(px(440.))
                        .rounded(px(11.))
                        .border_1()
                        .border_color(rgb(p.line))
                        .px(px(14.))
                        .py(px(11.))
                        .gap(px(9.))
                        .hover(move |s| s.bg(rgb(p.soft)))
                        .child(type_size(13.5, p.ink).flex_1().min_w_0().child(q))
                        .child(glyph("arrow-up-left", 15., p.hint))
                }),
            )
    }

    pub(super) fn action_card(&self, prefix: &'static str, card: &ActionCard) -> Div {
        let p = self.p;
        let state_label = match card.state.as_str() {
            "pending_confirmation" => self.t("等待授权", "Awaiting approval"),
            "confirmed" | "queued" => self.t("排队中", "Queued"),
            "running" => match card.stage.as_str() {
                "checking_service" => self.t("检查服务", "Checking service"),
                "fetching_audio" => self.t("获取音频", "Fetching audio"),
                "transcribing" => self.t("分段转写", "Transcribing"),
                "saving_transcript" => self.t("保存文字稿", "Saving transcript"),
                _ => self.t("正在转写", "Transcribing"),
            },
            "completed" => self.t("已完成", "Completed"),
            "partial" => self.t("部分完成", "Partially done"),
            "failed" => self.t("未完成", "Failed"),
            "denied" => self.t("已拒绝", "Declined"),
            "cancelled" => self.t("已取消", "Cancelled"),
            "expired" => self.t("已过期", "Expired"),
            "revoked" => self.t("已撤销", "Revoked"),
            "stale" => self.t("版本已变更", "Capture updated"),
            _ => card.state.as_str(),
        };
        let seg_note = match (card.segment, card.total_segments) {
            (Some(s), Some(t)) if t > 0 => match self.d.locale {
                UiLocale::ZhCn => format!(" · 第 {s}/{t} 段"),
                UiLocale::EnUs => format!(" · {s}/{t}"),
            },
            _ => String::new(),
        };
        let id_base = format!("{prefix}-{}", card.action_id);
        let target = Target {
            id: card.resource_id.clone(),
            capture: if card.capture_id.is_empty() {
                None
            } else {
                Some(card.capture_id.clone())
            },
            doc: None,
        };
        col()
            .w_full()
            .rounded(px(12.))
            .border_1()
            .border_color(rgb(p.line))
            .bg(rgb(p.soft))
            .p(px(12.))
            .gap(px(8.))
            .child(
                row()
                    .flex_wrap()
                    .gap(px(8.))
                    .items_center()
                    .child(glyph("audio-lines", 15., p.accent))
                    .child(
                        title(13.5, p.text)
                            .flex_1()
                            .min_w_0()
                            .truncate()
                            .child(if card.title.is_empty() {
                                self.t("本地转写视频", "Local Video Transcription")
                                    .to_owned()
                            } else {
                                card.title.clone()
                            }),
                    )
                    .child(
                        type_size(11.5, p.muted)
                            .flex_shrink_0()
                            .child(format!("{state_label}{seg_note}")),
                    ),
            )
            .when(card.state == "pending_confirmation", |e| {
                e.child(type_size(12.5, p.ink).line_height(px(19.)).child(
                    if card.summary_text.is_empty() {
                        self.t(
                            "将获取视频音频并在本机使用已配置的转写服务处理。不做画面分析，默认不长期保留音频。",
                            "Fetches video audio and transcribes it locally with your configured service. No visual analysis; temporary audio is removed by default.",
                        )
                        .to_owned()
                    } else {
                        card.summary_text.clone()
                    },
                ))
            })
            .when(card.state == "pending_confirmation", |e| {
                let keep_audio = self.d.action_keep_audio.contains(&card.action_id);
                e.child(
                    row()
                        .gap(px(8.))
                        .flex_wrap()
                        .items_center()
                        .child(
                            press(
                                SharedString::from(format!("{id_base}-keep-audio")),
                                Act::ToggleActionKeepAudio(card.action_id.clone()),
                                self.cx,
                            )
                            .flex()
                            .items_center()
                            .gap(px(5.))
                            .px(px(8.))
                            .py(px(4.))
                            .rounded(px(7.))
                            .border_1()
                            .border_color(rgb(if keep_audio { p.accent } else { p.line }))
                            .bg(rgb(if keep_audio { p.wash } else { p.paper }))
                            .child(
                                type_size(11.5, if keep_audio { p.accent } else { p.muted }).child(
                                    if keep_audio {
                                        self.t("✓ 保留下载音频", "✓ Keep downloaded audio")
                                    } else {
                                        self.t("转写后删除临时音频", "Delete temp audio after")
                                    },
                                ),
                            ),
                        )
                        .when(card.local_ready, |r| {
                            r.child(self.button(
                                SharedString::from(format!("{id_base}-confirm")),
                                self.t("授权并开始本地转写", "Approve & Transcribe Locally"),
                                Act::Command(
                                    "confirm_action",
                                    json!({
                                        "action_id": card.action_id,
                                        "rid": card.resource_id,
                                        "capture": card.capture_id,
                                        "keep_audio": keep_audio
                                    }),
                                ),
                                true,
                            ))
                        })
                        .when(!card.local_ready, |r| {
                            r.child(self.button(
                                SharedString::from(format!("{id_base}-setup")),
                                self.t("配置本地转写", "Configure Transcription"),
                                Act::Ai(AiAction::Tab(AiTab::Transcription)),
                                true,
                            ))
                        })
                        .child(self.button(
                            SharedString::from(format!("{id_base}-reject")),
                            self.t("暂不转写", "Decline"),
                            Act::Command("reject_action", json!({"action_id": card.action_id})),
                            false,
                        ))
                        .when(!card.resource_id.is_empty(), |r| {
                            r.child(self.button(
                                SharedString::from(format!("{id_base}-open")),
                                self.t("查看视频", "Open Video"),
                                Act::Locate(target.clone()),
                                false,
                            ))
                        })
                        .child(self.button(
                            SharedString::from(format!("{id_base}-settings")),
                            self.t("转写设置", "Settings"),
                            Act::Ai(AiAction::Tab(AiTab::Transcription)),
                            false,
                        )),
                )
            })
            .when(
                matches!(card.state.as_str(), "confirmed" | "queued" | "running"),
                |e| {
                    e.child(
                        row()
                            .flex_wrap()
                            .gap(px(8.))
                            .child(self.button(
                                SharedString::from(format!("{id_base}-cancel")),
                                self.t("取消转写", "Cancel"),
                                Act::Command("cancel_action", json!({"action_id": card.action_id})),
                                false,
                            ))
                            .when(!card.resource_id.is_empty(), |r| {
                                r.child(self.button(
                                    SharedString::from(format!("{id_base}-view")),
                                    self.t("查看视频", "Open Video"),
                                    Act::Locate(target.clone()),
                                    false,
                                ))
                            }),
                    )
                },
            )
            .when(card.state == "failed", |e| {
                e.child(
                    row()
                        .gap(px(8.))
                        .flex_wrap()
                        .child(self.button(
                            SharedString::from(format!("{id_base}-retry")),
                            self.t("重新发起转写", "Retry Transcription"),
                            Act::Command(
                                "request_transcription",
                                json!({
                                    "rid": card.resource_id,
                                    "capture": card.capture_id,
                                    "keep_audio": false
                                }),
                            ),
                            true,
                        ))
                        .child(self.button(
                            SharedString::from(format!("{id_base}-txcfg")),
                            self.t("检查服务", "Check Service"),
                            Act::Ai(AiAction::Tab(AiTab::Transcription)),
                            false,
                        )),
                )
            })
            .when(
                matches!(card.state.as_str(), "completed" | "partial")
                    && !card.resource_id.is_empty(),
                |e| {
                    e.child(row().flex_wrap().gap(px(8.)).child(self.button(
                        SharedString::from(format!("{id_base}-read")),
                        self.t("查看文字稿", "View Transcript"),
                        Act::Locate(target),
                        false,
                    )))
                },
            )
    }

    fn answer(&self, index: usize, message: &Message) -> Div {
        let p = self.p;
        let mut rendered_blocks: Vec<AnyElement> = Vec::new();
        let mut in_fence = false;
        let mut fence_lang = String::new();
        let mut fence_buf: Vec<&str> = Vec::new();
        let mut fence_idx: usize = 0;
        for (line_idx, raw_line) in message.text.lines().enumerate() {
            let trimmed = raw_line.trim_start();
            if let Some(after_ticks) = trimmed.strip_prefix("```") {
                if in_fence {
                    let code_text = fence_buf.join("\n");
                    fence_buf.clear();
                    in_fence = false;
                    let copy_id = SharedString::from(format!("copy-code-{index}-{fence_idx}"));
                    fence_idx += 1;
                    rendered_blocks.push(
                        self.code_block(copy_id, &fence_lang, code_text)
                            .into_any_element(),
                    );
                    fence_lang.clear();
                } else {
                    in_fence = true;
                    fence_lang = after_ticks.trim().to_owned();
                }
                continue;
            }
            if in_fence {
                fence_buf.push(raw_line);
                continue;
            }
            if raw_line.trim().is_empty() {
                continue;
            }
            let is_heading = raw_line.starts_with("## ")
                || raw_line.starts_with("### ")
                || raw_line.starts_with("# ");
            let is_table = trimmed.starts_with('|') && trimmed.ends_with('|');
            let base_text = if is_heading {
                raw_line.trim_start_matches('#').trim().to_owned()
            } else if let Some(item) = raw_line.strip_prefix("- ") {
                format!("•  {item}")
            } else {
                raw_line.to_owned()
            };
            let (md_text, mut styles) = if is_table {
                (base_text, Vec::new())
            } else {
                parse_inline_md(&base_text, p)
            };
            let links = cited_targets(&md_text, &message.sources);
            for (range, _) in &links {
                styles.push((
                    range.clone(),
                    HighlightStyle {
                        color: Some(rgb(p.accent).into()),
                        font_weight: Some(FontWeight::MEDIUM),
                        ..Default::default()
                    },
                ));
            }
            let rich = StyledText::new(md_text).with_highlights(styles);
            let view = self.cx.entity().downgrade();
            let inline = InteractiveText::new(
                SharedString::from(format!("reply-{index}-{line_idx}")),
                rich,
            )
            .on_click(
                links.iter().map(|(r, _)| r.clone()).collect(),
                move |n, w, cx| {
                    let _ = view.update(cx, |s, cx| s.act(Act::Locate(links[n].1.clone()), w, cx));
                },
            );
            rendered_blocks.push(
                type_size(if is_table { 13. } else { 15. }, p.text)
                    .line_height(px(if is_table { 22. } else { 26. }))
                    .w_full()
                    .when(is_table, |e| e.font_family("Menlo"))
                    .when(is_heading, |e| {
                        e.font_weight(FontWeight::SEMIBOLD)
                            .text_size(px(18.))
                            .mt(px(6.))
                    })
                    .child(inline)
                    .into_any_element(),
            );
        }
        if !fence_buf.is_empty() {
            let copy_id = SharedString::from(format!("copy-code-{index}-{fence_idx}"));
            rendered_blocks.push(
                self.code_block(copy_id, &fence_lang, fence_buf.join("\n"))
                    .into_any_element(),
            );
        }
        col()
            .gap(px(11.))
            .w_full()
            .flex_shrink_0()
            .child(
                row()
                    .gap(px(8.))
                    .child(glyph("book-open-text", 17., p.muted))
                    .child(title(14., p.text).child(self.t("纸燕", "Siftark")))
                    .when_some(message.model_name.as_ref(), |e, name| {
                        e.child(type_size(12., p.muted).truncate().child(name.clone()))
                    })
                    .child(fill())
                    .child(self.icon(
                        ("copy-answer", index),
                        "copy",
                        self.t("复制回答", "Copy answer"),
                        Act::Copy(message.text.clone()),
                    )),
            )
            .children(rendered_blocks)
            .when(!message.actions.is_empty(), |e| {
                e.child(
                    col().mt(px(4.)).gap(px(8.)).children(
                        message
                            .actions
                            .iter()
                            .map(|card| self.action_card("chat-action", card)),
                    ),
                )
            })
            .when(!message.candidates.is_empty(), |e| {
                e.child(col().mt(px(4.)).gap(px(6.)).children(
                    message.candidates.iter().enumerate().map(|(k, c)| {
                        let target = Target {
                            id: c.resource_id.clone(),
                            capture: c.capture_id.clone(),
                            doc: None,
                        };
                        press(
                            SharedString::from(format!("cand-{index}-{k}")),
                            Act::Locate(target),
                            self.cx,
                        )
                        .flex()
                        .items_center()
                        .justify_between()
                        .w_full()
                        .p(px(10.))
                        .rounded(px(9.))
                        .border_1()
                        .border_color(rgb(p.line))
                        .hover(move |s| s.bg(rgb(p.soft)))
                        .child(
                            col()
                                .flex_1()
                                .min_w_0()
                                .child(title(13., p.text).truncate().child(c.title.clone()))
                                .child(
                                    type_size(11.5, p.muted)
                                        .child(format!("{} · {}", c.platform, c.native_id)),
                                ),
                        )
                        .child(glyph("arrow-up-right", 14., p.muted))
                    }),
                ))
            })
            .when(!message.sources.is_empty(), |e| {
                e.child(col().mt(px(4.)).gap(px(5.)).children(
                    message.sources.iter().enumerate().map(|(j, source)| {
                        let excerpt = source.excerpt.replace('\n', " ");
                        let body = row()
                            .gap(px(10.))
                            .w_full()
                            .p(px(11.))
                            .rounded(px(10.))
                            .bg(rgb(p.soft))
                            .child(
                                type_size(12., p.accent)
                                    .rounded(px(6.))
                                    .bg(rgb(p.paper))
                                    .px(px(7.))
                                    .py(px(3.))
                                    .child((j + 1).to_string()),
                            )
                            .child(
                                col()
                                    .flex_1()
                                    .gap(px(3.))
                                    .child(
                                        row()
                                            .gap(px(9.))
                                            .child(
                                                title(13., p.ink)
                                                    .truncate()
                                                    .child(source.title.clone()),
                                            )
                                            .child(
                                                type_size(12., p.muted)
                                                    .flex_shrink_0()
                                                    .child(source.label.clone()),
                                            ),
                                    )
                                    .child(
                                        type_size(12.5, p.muted)
                                            .line_clamp(2)
                                            .text_ellipsis()
                                            .child(excerpt),
                                    ),
                            );
                        if let Some(t) = &source.target {
                            press(
                                SharedString::from(format!("source-{index}-{j}")),
                                if let Some(x) = &source.x_ref {
                                    Act::Go(Route::Vault(
                                        Some(t.clone()),
                                        x.kind.clone(),
                                        None,
                                        Some(x.evidence_id.clone()),
                                    ))
                                } else {
                                    Act::Locate(t.clone())
                                },
                                self.cx,
                            )
                            .child(body.child(glyph("arrow-up-right", 15., p.muted)))
                            .hover(|s| s.opacity(0.78))
                            .into_any_element()
                        } else {
                            body.into_any_element()
                        }
                    }),
                ))
            })
    }

    pub(super) fn conversation(&self, c: &Chat) -> Div {
        let d = self.d;
        let p = self.p;
        self.column()
            .when(matches!(self.d.route, Route::Beside(..)), |e| {
                e.px(px(17.)).pt(px(20.))
            })
            .gap(px(22.))
            .children(c.messages.iter().enumerate().map(|(i, m)| {
                if m.role == "user" {
                    row().w_full().justify_end().flex_shrink_0().child(
                        div()
                            .max_w(relative(0.82))
                            .rounded(px(17.))
                            .bg(rgb(p.soft))
                            .px(px(17.))
                            .py(px(11.))
                            .child(
                                Label::new(m.text.clone())
                                    .selectable(true)
                                    .text_size(px(15.))
                                    .line_height(px(24.))
                                    .text_color(rgb(p.text)),
                            ),
                    )
                } else {
                    self.answer(i, m)
                }
            }))
            .when_some(
                c.active.as_ref().filter(|r| r.state != "completed"),
                |e, r| {
                    e.child(
                        col()
                            .gap(px(5.))
                            .child(
                                row()
                                    .gap(px(8.))
                                    .child(glyph(
                                        if r.busy() {
                                            "loader-circle"
                                        } else {
                                            "circle-alert"
                                        },
                                        16.,
                                        p.muted,
                                    ))
                                    .child(
                                        title(14., if r.busy() { p.ink } else { p.error })
                                            .flex_1()
                                            .min_w_0()
                                            .child(r.label.clone()),
                                    ),
                            )
                            .when_some(r.detail.clone(), |e, text| {
                                e.child(type_size(13., p.muted).child(text))
                            })
                            .when(!r.busy() && !c.full, |e| {
                                let action = match &r.recovery {
                                    Some(Recovery::Settings) => Some((
                                        self.t("AI 与用量", "AI & Usage"),
                                        Act::Go(Route::Settings(30)),
                                    )),
                                    Some(Recovery::Library) => Some((
                                        self.t("选择收藏", "Browse Library"),
                                        Act::Go(Route::home()),
                                    )),
                                    Some(Recovery::Source { target }) => Some((
                                        self.t("查看原文", "View Source"),
                                        Act::Locate(target.clone()),
                                    )),
                                    Some(Recovery::Restart) => Some((
                                        self.t("新建对话", "New Chat"),
                                        Act::Go(Route::Restart {
                                            session: c.id.clone(),
                                            label: c.label.clone(),
                                        }),
                                    )),
                                    None => None,
                                };
                                let controls = row().flex_wrap().mt(px(7.)).gap(px(8.));
                                #[cfg(feature = "ui-test")]
                                let controls = controls
                                    .on_children_prepainted(crate::ui_test::recovery_bounds);
                                e.child(
                                    controls
                                        .when_some(action, |bar, (text, go)| {
                                            bar.child(self.button("recover", text, go, false))
                                        })
                                        .when_some(
                                            c.messages.iter().rev().find(|m| m.role == "user"),
                                            |bar, m| {
                                                let empty = d
                                                    .composer
                                                    .read(self.cx)
                                                    .value()
                                                    .trim()
                                                    .is_empty();
                                                bar.child(self.button(
                                                    "retry-question",
                                                    if empty {
                                                        self.t("编辑原问题", "Edit Prompt")
                                                    } else {
                                                        self.t("复制原问题", "Copy Prompt")
                                                    },
                                                    if empty {
                                                        Act::Edit(m.text.clone())
                                                    } else {
                                                        Act::Copy(m.text.clone())
                                                    },
                                                    false,
                                                ))
                                            },
                                        ),
                                )
                            }),
                    )
                },
            )
            .when(c.full && !c.active.as_ref().is_some_and(Run::busy), |e| {
                e.child(
                    row()
                        .w_full()
                        .flex_wrap()
                        .gap(px(12.))
                        .child(
                            type_size(14., p.muted).flex_1().min_w_0().child(self.t(
                                "这段对话已达到上限，可沿用相同资料范围继续。",
                                "This chat reached its turn limit. Continue in a new chat with the same scope.",
                            )),
                        )
                        .child(
                            self.button(
                                "renew",
                                self.t("开始新对话", "Start New Chat"),
                                Act::Go(Route::Restart {
                                    session: c.id.clone(),
                                    label: c.label.clone(),
                                }),
                                true,
                            )
                            .audit_landmark("renew"),
                        )
                        .audit_landmark("c-full-banner"),
                )
            })
            .when(!c.events.is_empty(), |e| {
                e.child(
                    press("toggle-steps", Act::ShowSteps, self.cx)
                        .flex()
                        .items_center()
                        .gap(px(6.))
                        .flex_shrink_0()
                        .child(glyph(
                            if d.steps {
                                "chevron-down"
                            } else {
                                "chevron-right"
                            },
                            14.,
                            p.hint,
                        ))
                        .child(
                            type_size(12.5, p.muted)
                                .child(self.t("查看处理记录", "Show processing steps")),
                        ),
                )
            })
            .when(d.steps, |e| {
                e.children(c.events.iter().map(|event| {
                    col()
                        .gap(px(3.))
                        .child(title(13., p.ink).child(event.label.clone()))
                        .child(type_size(12., p.muted).child(event.detail.clone()))
                }))
            })
    }

    pub(super) fn composer(&self) -> Div {
        let d = self.d;
        let p = self.p;
        let beside = matches!(&d.route, Route::Beside(..));
        let running = match &d.page {
            Page::Article(a) => a
                .chat
                .as_ref()
                .and_then(|c| c.active.as_ref())
                .filter(|r| r.busy()),
            Page::Chat(c) => c.active.as_ref().filter(|r| r.busy()),
            _ => None,
        };
        let send = !d.composer.read(self.cx).value().trim().is_empty()
            && !d.busy()
            && d.connected
            && d.ask_scope().is_some();
        let sample = d.sample;
        let batch = Desk::multiple_links(&d.composer.read(self.cx).value()).is_some();
        let link = d.composer_link(self.cx) || batch;
        let needs_setup = !sample && !d.chat_ready();
        let stop_tip = self.t("停止回答", "Stop generating");
        let send_tip = if link {
            self.t("填写收藏信息   ↵", "Save link   ↵")
        } else if sample {
            self.t("搜索   ↵", "Search   ↵")
        } else if needs_setup {
            self.t("发送本机状态问题   ↵", "Check local status   ↵")
        } else {
            self.t("发送   ↵   换行   ⇧↵", "Send   ↵   Newline   ⇧↵")
        };
        row()
            .w_full()
            .justify_center()
            .flex_shrink_0()
            .px(px(if beside { 12. } else { 24. }))
            .pb(px(if beside { 12. } else { 19. }))
            .pt(px(9.))
            .child(
                col()
                    .w_full()
                    .max_w(px(766.))
                    .relative()
                    .when_some(d.ai.menu.filter(|_| !link && !sample), |e, menu| {
                        e.child(self.chat_menu(menu, beside))
                    })
                    .rounded(px(18.))
                    .border_1()
                    .border_color(rgb(p.line))
                    .bg(rgb(p.paper))
                    .shadow_sm()
                    .px(px(13.))
                    .pt(px(7.))
                    .pb(px(10.))
                    .gap(px(7.))
                    .child(
                        Textarea::new(&d.composer)
                            .aria_label(if sample {
                                self.t("在体验库中搜索", "Search sample vault")
                            } else {
                                self.t("向纸燕提问", "Ask Siftark")
                            })
                            .appearance(false)
                            .h(px(if beside { 54. } else { 44. })),
                    )
                    .when(!link && !sample, |e| e.child(self.chat_controls(beside)))
                    .child(
                        row()
                            .w_full()
                            .gap(px(5.))
                            .when(sample || link, |e| {
                                e.child(type_size(12.5, p.muted).truncate().child(if batch {
                                    self.t("批量收藏", "Batch collect")
                                } else if link {
                                    self.t("收藏链接", "Save link")
                                } else {
                                    self.t("搜索体验库", "Search sample vault")
                                }))
                            })
                            .when(!sample && !link, |e| e.child(self.model_picker()))
                            .child(fill())
                            .when(!link && !sample && !beside && needs_setup, |e| {
                                e.child(self.destination())
                            })
                            .map(|e| {
                                if let Some(r) = running {
                                    if !r.can_stop {
                                        return e.child(glyph("loader-circle", 18., p.muted));
                                    }
                                    e.child(
                                        press(
                                            "stop",
                                            Act::Command("cancel", json!({"run":r.run_id})),
                                            self.cx,
                                        )
                                        .flex()
                                        .items_center()
                                        .justify_center()
                                        .flex_shrink_0()
                                        .size(px(32.))
                                        .rounded_full()
                                        .bg(rgb(p.primary))
                                        .tooltip(move |w, cx| Tooltip::new(stop_tip).build(w, cx))
                                        .child(
                                            div()
                                                .size(px(11.))
                                                .rounded(px(2.))
                                                .bg(rgb(p.on_primary)),
                                        ),
                                    )
                                } else if send {
                                    e.child(
                                        press("send", Act::Submit, self.cx)
                                            .flex()
                                            .items_center()
                                            .justify_center()
                                            .flex_shrink_0()
                                            .size(px(32.))
                                            .rounded_full()
                                            .bg(rgb(p.primary))
                                            .tooltip(move |w, cx| {
                                                Tooltip::new(send_tip).build(w, cx)
                                            })
                                            .child(glyph(
                                                if link {
                                                    "bookmark-plus"
                                                } else if sample {
                                                    "search"
                                                } else {
                                                    "arrow-up"
                                                },
                                                18.,
                                                p.on_primary,
                                            )),
                                    )
                                } else {
                                    e.child(
                                        div()
                                            .id("send")
                                            .flex()
                                            .items_center()
                                            .justify_center()
                                            .flex_shrink_0()
                                            .size(px(32.))
                                            .rounded_full()
                                            .bg(rgb(p.hover))
                                            .cursor_default()
                                            .tooltip(move |w, cx| {
                                                Tooltip::new(send_tip).build(w, cx)
                                            })
                                            .child(glyph(
                                                if link {
                                                    "bookmark-plus"
                                                } else if sample {
                                                    "search"
                                                } else {
                                                    "arrow-up"
                                                },
                                                18.,
                                                p.hint,
                                            )),
                                    )
                                }
                            }),
                    )
                    .when(beside && !sample && !link && needs_setup, |e| {
                        e.child(self.destination())
                    }),
            )
    }
}

pub(crate) fn show_split_scope_toggle(
    is_shelf: bool,
    link: bool,
    sample: bool,
    split_mode: bool,
    active_has_capture: bool,
    article_draft_locked: bool,
) -> bool {
    is_shelf && !link && !sample && ((split_mode && active_has_capture) || article_draft_locked)
}

#[cfg(test)]
mod tests {
    use super::{Source, Target, cited_targets};

    fn dummy_source(id: &str) -> Source {
        Source {
            x_ref: None,
            label: String::new(),
            title: String::new(),
            excerpt: String::new(),
            target: Some(Target::latest(id)),
        }
    }

    #[test]
    fn chinese_citations_are_byte_ranges_bound_to_the_original_message() {
        let s = dummy_source("expected");
        let text = "核对[来源1]，越界[来源2][来源0][来源x]，再次核对[来源1]";
        let targets = cited_targets(text, &[s]);
        assert_eq!(targets.len(), 2);
        for (range, target) in targets {
            assert_eq!(&text[range], "[来源1]");
            assert_eq!(target.id, "expected")
        }
    }

    #[test]
    fn english_and_mixed_citations_parse_in_sorted_order() {
        let sources = [dummy_source("first"), dummy_source("second")];
        let text =
            "See [Source 2] and [来源1], invalid [Source 0][Source 3][Source x], again [Source 1].";
        let targets = cited_targets(text, &sources);
        assert_eq!(targets.len(), 3);
        assert_eq!(&text[targets[0].0.clone()], "[Source 2]");
        assert_eq!(targets[0].1.id, "second");
        assert_eq!(&text[targets[1].0.clone()], "[来源1]");
        assert_eq!(targets[1].1.id, "first");
        assert_eq!(&text[targets[2].0.clone()], "[Source 1]");
        assert_eq!(targets[2].1.id, "first");
        assert!(targets.windows(2).all(|w| w[0].0.end <= w[1].0.start));
    }
}
