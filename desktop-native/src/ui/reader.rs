use super::*;
use gpui_component::label::Label;

fn format_timecode(ms: u64) -> String {
    let total_secs = ms / 1000;
    let hours = total_secs / 3600;
    let mins = (total_secs % 3600) / 60;
    let secs = total_secs % 60;
    if hours > 0 {
        format!("{hours}:{mins:02}:{secs:02}")
    } else {
        format!("{mins:02}:{secs:02}")
    }
}

fn format_duration(seconds: f64, estimated: bool) -> String {
    if !seconds.is_finite() || seconds <= 0.0 {
        return String::new();
    }
    let total_secs = seconds.round() as u64;
    let hours = total_secs / 3600;
    let mins = (total_secs % 3600) / 60;
    let secs = total_secs % 60;
    let core = if hours > 0 {
        format!("{hours}:{mins:02}:{secs:02}")
    } else {
        format!("{mins:02}:{secs:02}")
    };
    if estimated {
        format!("≈ {core}")
    } else {
        core
    }
}

fn should_show_video_status_strip(a: &Article) -> bool {
    if a.needs_reparse {
        return true;
    }
    if let Some(sp) = &a.stage_progress
        && matches!(
            sp.status.as_str(),
            "working"
                | "waiting"
                | "running"
                | "queued"
                | "failed"
                | "partial"
                | "needs_content"
                | "awaiting_authorization"
        )
    {
        return true;
    }
    if let Some(tx) = &a.transcription {
        let attention_action = tx.action.as_ref().is_some_and(|act| {
            !matches!(act.state.as_str(), "completed" | "cancelled" | "denied") || a.docs.is_empty()
        });
        let attention_state = matches!(
            tx.state.as_str(),
            "awaiting_authorization"
                | "pending"
                | "queued"
                | "running"
                | "failed"
                | "unavailable"
                | "needs_transcription"
                | "not_transcribed"
                | "no_captions"
                | "untranscribed"
        );
        if tx.can_start_local || tx.can_request_local || attention_action || attention_state {
            return true;
        }
    }
    false
}

fn video_jump_action(
    a: &Article,
    ms: u64,
    sample: bool,
    extra_prefixes: &[String],
    embed_rules: &[EmbedRule],
) -> Option<Act> {
    let pb = a.playback.as_ref()?;
    if !sample
        && let Ok(secs) = u32::try_from(ms / 1000)
        && crate::player::build_embed_url(pb, Some(secs), embed_rules).is_some()
    {
        return Some(Act::PlayInline(Some(secs)));
    }
    time_jump_url(pb, ms, extra_prefixes).map(Act::OpenExternal)
}

fn time_jump_url(pb: &Playback, ms: u64, extra_prefixes: &[String]) -> Option<String> {
    if !pb.supports_time || !is_allowed_external_url(&pb.watch_url, extra_prefixes) {
        return None;
    }
    let (main, frag) = match pb.watch_url.split_once('#') {
        Some((m, f)) => (m, Some(f)),
        None => (pb.watch_url.as_str(), None),
    };
    let sep = if main.contains('?') { '&' } else { '?' };
    let secs = ms / 1000;
    Some(match frag {
        Some(f) => format!("{main}{sep}t={secs}#{f}"),
        None => format!("{main}{sep}t={secs}"),
    })
}

fn clean_x_block_text(raw: &str, role: Option<&str>) -> String {
    if !matches!(role, Some("quote" | "reply")) {
        return raw.to_owned();
    }
    let mut lines = raw.lines();
    let Some(first) = lines.next() else {
        return raw.to_owned();
    };
    let head = first.trim();
    let is_raw_url_header = (head.starts_with("引用帖 ") || head.starts_with("作者回复"))
        && (head.contains("https://") || head.contains("http://"));
    if is_raw_url_header {
        let rest: Vec<&str> = lines.collect();
        return rest.join("\n").trim().to_owned();
    }
    raw.to_owned()
}

impl Ui<'_, '_> {
    pub(super) fn rail(&self, a: &Article) -> Div {
        let p = self.p;
        let mark = |field: &str, enabled: bool| {
            Act::Command("mark", json!({"rid":a.id,"field":field,"enabled":enabled}))
        };
        col()
            .absolute()
            .right(px(12.))
            .top(px(22.))
            .p(px(4.))
            .rounded(px(12.))
            .bg(rgb(p.paper))
            .gap(px(4.))
            .border_1()
            .border_color(rgb(p.line))
            .shadow_sm()
            .child(self.icon(
                "pin-article",
                if a.pinned { "pin-off" } else { "pin" },
                if a.pinned { "取消置顶" } else { "置顶" },
                mark("pin", !a.pinned),
            ))
            .child(self.icon(
                "read-article",
                if a.read { "book-open-check" } else { "check" },
                if a.read {
                    "标为未读"
                } else {
                    "标为已读"
                },
                mark("read", !a.read),
            ))
            .child(div().h(px(1.)).bg(rgb(p.line)).mx(px(4.)))
            .when(a.has_companion_access() && a.capture.is_some(), |e| {
                e.child(self.icon(
                    "open-companion",
                    "messages-square",
                    "边读边问",
                    if matches!(self.d.route, Route::Beside(..)) {
                        Act::CloseCompanion
                    } else {
                        Act::Companion(None)
                    },
                ))
            })
            .child(self.icon(
                "file-under",
                "folder",
                "加入专题",
                Act::OpenPanel(Panel::Topics),
            ))
            .child(self.icon(
                "show-notes",
                "notebook-pen",
                "笔记与批注",
                Act::OpenPanel(Panel::Notes),
            ))
            .child(self.icon(
                "details",
                "tags",
                "标题与标签",
                Act::OpenPanel(Panel::Details),
            ))
            .when(a.capture.is_some(), |e| {
                e.child(self.icon(
                    "export-file",
                    "download",
                    "导出此版本",
                    Act::OpenExport(true),
                ))
            })
            .child(self.icon(
                "history",
                "clock-arrow-left",
                "历史版本",
                Act::OpenPanel(Panel::Versions),
            ))
            .when(!a.url.is_empty(), |e| {
                e.child(self.icon("link", "link", "复制原文链接", Act::Copy(a.url.clone())))
            })
    }
    fn paragraph(&self, a: &Article, i: usize, b: &Block) -> Div {
        let p = self.p;
        let focus = a.focus.as_ref() == Some(&b.id);
        let bookmark = a.bookmark.as_ref() == Some(&b.id);
        let clipped = a
            .notes
            .iter()
            .any(|n| n.doc.as_ref() == Some(&b.id) && n.body == b.text.trim());
        let head = b.kind == "heading";
        let translated = !self.d.original && b.translated.is_some();
        let text = if self.d.original {
            &b.text
        } else {
            b.translated.as_ref().unwrap_or(&b.text)
        };
        let parts = if translated {
            &b.translated_parts
        } else {
            &b.parts
        };
        let label = |text: &String| {
            let cleaned = clean_x_block_text(text, b.x_role.as_deref());
            let (md_text, styles) = if b.kind == "code_block" {
                (cleaned, Vec::new())
            } else {
                parse_inline_md(&cleaned, p)
            };
            let is_table = b.kind != "code_block"
                && md_text.trim_start().starts_with('|')
                && md_text.trim_end().ends_with('|');
            let base = if styles.is_empty() {
                Label::new(md_text)
                    .selectable(true)
                    .w_full()
                    .into_any_element()
            } else {
                div()
                    .w_full()
                    .child(StyledText::new(md_text).with_highlights(styles))
                    .into_any_element()
            };
            div()
                .w_full()
                .text_size(px(if head { 19. } else { 16. }))
                .line_height(px(if head { 31. } else { 29. }))
                .text_color(rgb(p.text))
                .when(head, |e| e.font_weight(FontWeight::SEMIBOLD))
                .when(b.kind == "code_block" || is_table, |e| {
                    e.font_family("Menlo")
                        .text_size(px(13.))
                        .line_height(px(22.))
                        .bg(rgb(p.soft))
                        .p(px(10.))
                })
                .child(base)
        };
        let exact_time = b.time_precision.as_deref() == Some("exact");
        let extra_prefixes = &self.d.nav.features.external_url_prefixes;
        let embed_rules = &self.d.nav.features.embed_rules;
        let cue_url = b.ms.filter(|_| exact_time).and_then(|ms| {
            a.playback
                .as_ref()
                .and_then(|pb| time_jump_url(pb, ms, extra_prefixes))
        });
        let position = if let Some(ms) = b.ms {
            if exact_time {
                format_timecode(ms)
            } else {
                format!("{} 附近", format_timecode(ms))
            }
        } else {
            b.pos
                .map(|n| format!("第 {} 段", n + 1))
                .unwrap_or_default()
        };
        let body_box = col()
            .w_full()
            .min_w_0()
            .gap(px(3.))
            .when(focus || bookmark || b.ms.is_some(), |e| {
                e.child(
                    row()
                        .gap(px(6.))
                        .when(focus, |e| {
                            e.child(title(12., p.amber).flex_shrink_0().child(if translated {
                                "对应译文"
                            } else {
                                "定位到原文"
                            }))
                        })
                        .when(bookmark, |e| {
                            e.child(glyph("bookmark-check", 14., p.accent))
                        })
                        .child(if let Some(jump) = cue_url.clone() {
                            let cue_act =
                                b.ms.filter(|_| !self.d.sample)
                                    .and_then(|ms| {
                                        let secs = u32::try_from(ms / 1000).ok()?;
                                        a.playback
                                            .as_ref()
                                            .and_then(|pb| {
                                                crate::player::build_embed_url(
                                                    pb,
                                                    Some(secs),
                                                    embed_rules,
                                                )
                                            })
                                            .map(|_| Act::PlayInline(Some(secs)))
                                    })
                                    .unwrap_or_else(|| Act::OpenExternal(jump));
                            press(("cue-jump", i), cue_act, self.cx)
                                .flex()
                                .items_center()
                                .gap(px(3.))
                                .cursor_pointer()
                                .rounded(px(4.))
                                .px(px(4.))
                                .hover(move |s| s.bg(rgb(p.hover)))
                                .child(type_size(12., p.accent).child(position.clone()))
                                .child(glyph("arrow-up-right", 11., p.accent))
                                .into_any_element()
                        } else {
                            type_size(12., p.muted)
                                .child(position.clone())
                                .into_any_element()
                        })
                        .audit_landmark("paragraph-meta"),
                )
            })
            .when(parts.is_empty(), |e| e.child(label(text)))
            .children(parts.iter().enumerate().map(|(idx, part)| match part {
                ReadingPart::Text(t) => label(t).into_any_element(),
                ReadingPart::Picture(pic) => self.figure("inline", idx, pic).into_any_element(),
            }))
            .when(self.d.parallel, |d| {
                d.when_some(b.translated.as_ref(), |d, s| {
                    let translation = if b.translated_parts.is_empty() {
                        s.clone()
                    } else {
                        b.translated_parts
                            .iter()
                            .filter_map(|p| match p {
                                ReadingPart::Text(t) => Some(t.as_str()),
                                _ => None,
                            })
                            .collect::<Vec<_>>()
                            .join("\n")
                    };
                    d.when(
                        !translation.trim().is_empty() && translation.trim() != text.trim(),
                        |d| {
                            d.child(
                                div().pt(px(3.)).w_full().text_color(rgb(p.muted)).child(
                                    Label::new(translation)
                                        .w_full()
                                        .selectable(true)
                                        .text_size(px(15.))
                                        .line_height(px(26.)),
                                ),
                            )
                        },
                    )
                })
            });
        let tool_btn =
            |id: (&'static str, usize), name: &str, label_text: &'static str, act: Act| {
                if focus {
                    self.icon(id, name, label_text, act)
                } else {
                    self.small_icon(id, name, label_text, act)
                }
            };
        let show_meta_pos = focus || bookmark || b.ms.is_some();
        let toolbar = row()
            .gap(px(2.))
            .h(px(if focus { 27. } else { 24. }))
            .when(!focus, |e| {
                let e = e
                    .absolute()
                    .right(px(6.))
                    .top(px(0.))
                    .bg(rgb(p.paper))
                    .rounded(px(8.))
                    .px(px(5.))
                    .gap(px(2.))
                    .border_1()
                    .border_color(rgb(p.line))
                    .invisible()
                    .group_hover("paragraph", |s| s.visible())
                    .when(!show_meta_pos, |el| {
                        el.child(type_size(11.5, p.hint).flex_shrink_0().child(position))
                    });
                #[cfg(feature = "ui-test")]
                let e = e.child(audit_visible_probe("paragraph-toolbar"));
                e
            })
            .child(fill())
            .child(
                tool_btn(
                    ("ask-passage", i),
                    "messages-square",
                    "带着这段原文提问",
                    Act::AskPassage(b.id.clone()),
                )
                .audit_landmark("paragraph-toolbar-action"),
            )
            .child(tool_btn(
                ("collect-passage", i),
                if clipped { "check" } else { "highlighter" },
                if clipped {
                    "已在摘录本中"
                } else {
                    "把这段原文存入摘录本"
                },
                if clipped {
                    Act::Go(Route::notebook())
                } else {
                    Act::Command(
                        "collect_passage",
                        json!({"rid":a.id,"capture":a.capture,"doc":b.id}),
                    )
                },
            ))
            .child(tool_btn(
                ("note", i),
                "message-square-plus",
                "批注本段",
                Act::NoteAt(Some(b.id.clone())),
            ))
            .child(tool_btn(
                ("pin", i),
                "bookmark",
                "记下阅读位置",
                Act::Command("bookmark", json!({"capture":a.capture,"doc":b.id})),
            ))
            .child(tool_btn(
                ("copy", i),
                "copy",
                "复制本段",
                Act::Copy(text.clone()),
            ));
        col()
            .relative()
            .group("paragraph")
            .gap(px(3.))
            .mx(px(-10.))
            .pt(px(if focus { 11. } else { 25. }))
            .pb(px(7.))
            .px(px(10.))
            .flex_shrink_0()
            .rounded(px(9.))
            .when(focus, |e| e.bg(rgb(p.quote)))
            .when(clipped, |e| e.border_l_2().border_color(rgb(p.amber)))
            .when(!focus, |e| e.hover(move |s| s.bg(rgb(p.soft))))
            .when(head, |e| e.mt(px(10.)))
            .child(body_box.audit_landmark("paragraph-body"))
            .child(toolbar.audit_overlay("paragraph-toolbar"))
    }
    fn summary(&self, a: &Article) -> impl IntoElement {
        let p = self.p;
        let expanded = self.d.expanded || (a.overview.is_empty() && a.points.is_empty());
        let heading = row()
            .w_full()
            .gap(px(7.))
            .child(glyph("sparkles", 16., p.ink))
            .child(title(14., p.ink).flex_shrink_0().child(if expanded {
                "摘要"
            } else {
                "速览"
            }))
            .child(fill())
            .when(!a.overview.is_empty() || !a.points.is_empty(), |e| {
                e.child(
                    self.button(
                        "summary-toggle",
                        if expanded {
                            "收起"
                        } else if a.summary_clipped {
                            "展开摘要"
                        } else {
                            "完整摘要"
                        },
                        Act::ToggleSummary,
                        false,
                    )
                    .audit_landmark("summary-toggle"),
                )
            });
        let body = col()
            .w_full()
            .min_w_0()
            .gap(px(11.))
            .rounded(px(12.))
            .bg(rgb(p.soft))
            .p(px(17.))
            .mb(px(21.))
            .child(heading);
        if expanded {
            return body
                .children(a.summary.iter().enumerate().map(|(i, line)| {
                    let refs = line.refs.iter().enumerate().map(|(j, link)| {
                        press(
                            SharedString::from(format!("summary-source-{i}-{j}")),
                            Act::Locate(a.target(Some(link.doc.clone()))),
                            self.cx,
                        )
                        .flex()
                        .items_center()
                        .gap(px(3.))
                        .cursor_pointer()
                        .rounded(px(6.))
                        .px(px(7.))
                        .py(px(3.))
                        .max_w_full()
                        .bg(rgb(p.paper))
                        .hover(move |s| s.bg(rgb(p.hover)))
                        .child(
                            type_size(12.5, p.accent)
                                .truncate()
                                .child(link.label.clone()),
                        )
                        .child(glyph("arrow-up-right", 13., p.accent))
                    });
                    col()
                        .w_full()
                        .min_w_0()
                        .gap(px(6.))
                        .flex_shrink_0()
                        .when(!line.text.is_empty(), |e| {
                            e.child(
                                Label::new(line.text.clone())
                                    .selectable(true)
                                    .w_full()
                                    .text_size(px(if line.heading { 16. } else { 14.5 }))
                                    .text_color(rgb(p.ink))
                                    .line_height(px(24.))
                                    .when(line.heading, |e| {
                                        e.font_weight(FontWeight::SEMIBOLD).mt(px(5.))
                                    }),
                            )
                        })
                        .when(!line.refs.is_empty(), |e| {
                            e.child(row().gap(px(6.)).flex_wrap().children(refs))
                        })
                }))
                .when(a.summary_clipped, |e| {
                    e.child(type_size(13., p.amber).child("摘要较长，这里显示前 256 KB。"))
                })
                .audit_landmark("summary-card");
        }
        body.when(!a.overview.is_empty(), |e| {
            e.child(
                type_size(14.5, p.ink)
                    .w_full()
                    .min_w_0()
                    .line_height(px(24.))
                    .child(a.overview.clone()),
            )
        })
        .children(a.points.iter().enumerate().map(|(i, pt)| {
            let point_row = row()
                .w_full()
                .min_w_0()
                .gap(px(10.))
                .items_start()
                .child(
                    type_size(13., p.hint)
                        .line_height(px(22.))
                        .flex_shrink_0()
                        .min_w(px(14.))
                        .child(format!("{}", i + 1)),
                )
                .child(
                    type_size(14., p.ink)
                        .line_height(px(22.))
                        .flex_1()
                        .min_w_0()
                        .child(pt.text.clone())
                        .audit_landmark("summary-point-text"),
                );
            if let Some(t) = &pt.target {
                press(("point", i), Act::Locate(t.clone()), self.cx)
                    .w_full()
                    .min_w_0()
                    .child(point_row.child(glyph("arrow-up-right", 14., p.muted).mt(px(4.))))
                    .hover(|s| s.opacity(0.75))
                    .audit_landmark("summary-point")
                    .into_any_element()
            } else {
                point_row.audit_landmark("summary-point").into_any_element()
            }
        }))
        .audit_landmark("summary-card")
    }

    fn language_bar(&self, a: &Article, translation: &Translation) -> Div {
        let p = self.p;
        let bar = row().gap(px(9.)).flex_wrap();
        match translation {
            Translation::Ready { .. } => bar
                .child(type_size(13., p.muted).child(if self.d.parallel {
                    "双语"
                } else if self.d.original {
                    "原文"
                } else {
                    "中文译文"
                }))
                .child(self.button(
                    "toggle-language",
                    if self.d.original {
                        "看中文译文"
                    } else {
                        "查看原文"
                    },
                    Act::ToggleLanguage,
                    false,
                ))
                .child(self.button(
                    "parallel-text",
                    if self.d.parallel {
                        "退出双语"
                    } else {
                        "双语对照"
                    },
                    Act::ParallelText,
                    self.d.parallel,
                ))
                .when(!self.d.sample && self.d.nav.ai_ready, |e| {
                    e.child(self.button(
                        "retranslate",
                        "重新翻译",
                        Act::Command(
                            "translate",
                            json!({"capture": a.capture, "force_retranslate": true}),
                        ),
                        false,
                    ))
                }),
            Translation::TooLong => {
                bar.child(type_size(13., p.muted).child("全文较长，暂时只能阅读原文。"))
            }
            _ if self.d.sample => {
                bar.child(type_size(13., p.muted).child("体验库仅读取本机内容。"))
            }
            _ if !self.d.nav.ai_ready => bar
                .child(type_size(13., p.muted).child(
                    "尚未配置可用翻译模型（支持公网或本机回环 Ollama / LM Studio / oMLX）。",
                ))
                .child(self.button(
                    "settings-for-translation",
                    "AI 设置",
                    Act::OpenSettings(AiTab::Models),
                    false,
                )),
            Translation::Queued => bar
                .child(glyph("loader-circle", 13., p.accent))
                .child(type_size(13., p.muted).child("正在后台分段翻译全文，完成后自动刷新显示…")),
            Translation::Available | Translation::Failed { .. } => bar
                .child(type_size(13., p.muted).child(
                    if let Translation::Failed { reason } = translation {
                        reason
                            .clone()
                            .unwrap_or_else(|| "没有可用译文，可重新提交。".to_owned())
                    } else {
                        "外文内容".to_owned()
                    },
                ))
                .child(self.button(
                    "translate",
                    format!("用 {} 翻译全文", self.d.nav.model),
                    Act::Command("translate", json!({"capture":a.capture})),
                    false,
                )),
        }
    }

    fn playback_card(&self, a: &Article, pb: &Playback) -> impl IntoElement {
        let p = self.p;
        let kind = if pb.provider.is_empty() {
            "web"
        } else {
            pb.provider.as_str()
        };
        let base_label = if kind == "youtube" {
            "YouTube 视频".to_owned()
        } else if !a.source_label.is_empty() {
            format!("{} 视频", a.source_label)
        } else {
            "在线视频".to_owned()
        };
        let label = if let Some(part) = pb.part.filter(|n| *n > 1) {
            format!("{base_label} · P{part}")
        } else {
            base_label
        };
        let (fg, bg) = self.source_palette(kind);
        let can_embed = !self.d.sample
            && crate::player::build_embed_url(pb, None, &self.d.nav.features.embed_rules).is_some();
        let (playing, start_secs) = {
            let ctrl = self.d.player.borrow();
            let active = ctrl.is_active_for(&a.id, a.capture.as_deref());
            (active, active.then(|| ctrl.active_start_secs()).flatten())
        };
        let poster_path = pb
            .poster
            .as_ref()
            .and_then(|f| f.path.as_deref())
            .filter(|s| !s.is_empty());
        let poster_content = if let Some(path) = poster_path {
            div()
                .size_full()
                .flex()
                .items_center()
                .justify_center()
                .child(
                    img(std::path::PathBuf::from(path))
                        .w_full()
                        .h_full()
                        .object_fit(ObjectFit::Contain),
                )
                .into_any_element()
        } else {
            div()
                .size_full()
                .bg(rgb(bg))
                .flex()
                .flex_col()
                .items_center()
                .justify_center()
                .gap(px(6.))
                .child(self.brand_glyph(kind, 26., fg))
                .child(type_size(12., fg).child("未获取到静态封面"))
                .into_any_element()
        };
        let media_box = if playing {
            div()
                .relative()
                .w_full()
                .h(px(340.))
                .rounded(px(9.))
                .overflow_hidden()
                .bg(rgb(p.paper))
                .border_1()
                .border_color(rgb(p.line))
                .child(poster_content)
                .child(
                    div()
                        .absolute()
                        .inset_0()
                        .child(crate::player::PlayerSlot::new(self.d.player.clone())),
                )
        } else {
            div()
                .w_full()
                .h(px(if poster_path.is_some() {
                    if self.compact { 210. } else { 276. }
                } else {
                    120.
                }))
                .rounded(px(9.))
                .overflow_hidden()
                .bg(rgb(if poster_path.is_some() {
                    p.media_bg
                } else {
                    bg
                }))
                .when(poster_path.is_some(), |e| {
                    e.border_1().border_color(rgb(p.line))
                })
                .child(poster_content)
        };
        let status_text = if playing {
            if let Some(secs) = start_secs.filter(|&s| s > 0) {
                format!(
                    "官方在线嵌入 · 零本地缓存 · 从 {}",
                    format_timecode(u64::from(secs) * 1000)
                )
            } else {
                "官方在线嵌入 · 零本地缓存".to_owned()
            }
        } else {
            "在线播放 · 零本地视频缓存".to_owned()
        };
        col()
            .w_full()
            .min_w_0()
            .p(px(13.))
            .mb(px(16.))
            .gap(px(10.))
            .rounded(px(12.))
            .bg(rgb(p.soft))
            .border_1()
            .border_color(rgb(p.line))
            .child(media_box)
            .child(
                row()
                    .w_full()
                    .min_w_0()
                    .gap(px(8.))
                    .flex_wrap()
                    .items_center()
                    .child(self.source_chip(kind, &label))
                    .child(type_size(12., p.hint).child(status_text))
                    .child(fill())
                    .child(
                        row()
                            .gap(px(6.))
                            .flex_wrap()
                            .when(playing, |e| {
                                e.child(self.button(
                                    "stop-inline-player",
                                    "收起播放器",
                                    Act::StopInline,
                                    true,
                                ))
                            })
                            .when(!playing && can_embed, |e| {
                                e.child(self.button(
                                    "play-inline-player",
                                    "应用内播放",
                                    Act::PlayInline(None),
                                    true,
                                ))
                            })
                            .child(self.button(
                                "open-watch-url",
                                "在原站观看",
                                Act::OpenExternal(pb.watch_url.clone()),
                                !playing && !can_embed,
                            ))
                            .child(self.button(
                                "copy-watch-url",
                                "复制链接",
                                Act::Copy(pb.watch_url.clone()),
                                false,
                            )),
                    ),
            )
            .audit_landmark("playback-card")
    }

    fn repo_profile_card(&self, repo: &RepoProfile) -> impl IntoElement {
        let p = self.p;
        let (fg, bg) = self.source_palette("github");
        let mut stats: Vec<String> = Vec::new();
        if let Some(lang) = repo.language.as_deref().filter(|s| !s.is_empty()) {
            stats.push(lang.to_owned());
        }
        if let Some(stars) = repo.stars {
            stats.push(format!("★ {stars}"));
        }
        if let Some(forks) = repo.forks {
            stats.push(format!("Fork {forks}"));
        }
        if let Some(issues) = repo.open_issues {
            stats.push(format!("Issue {issues}"));
        }
        if let Some(lic) = repo.license.as_deref().filter(|s| !s.is_empty()) {
            stats.push(lic.to_owned());
        }
        if let Some(branch) = repo.default_branch.as_deref().filter(|s| !s.is_empty()) {
            stats.push(branch.to_owned());
        }
        col()
            .w_full()
            .min_w_0()
            .p(px(14.))
            .mb(px(16.))
            .gap(px(9.))
            .rounded(px(12.))
            .bg(rgb(p.soft))
            .border_1()
            .border_color(rgb(p.line))
            .child(
                row()
                    .w_full()
                    .min_w_0()
                    .gap(px(8.))
                    .items_center()
                    .child(
                        div()
                            .size(px(26.))
                            .rounded(px(7.))
                            .bg(rgb(bg))
                            .flex()
                            .items_center()
                            .justify_center()
                            .flex_shrink_0()
                            .child(self.brand_glyph("github", 14., fg)),
                    )
                    .child(
                        title(14.5, p.text)
                            .flex_1()
                            .min_w_0()
                            .truncate()
                            .child(repo.full_name.clone()),
                    )
                    .when(
                        {
                            let mut parts = repo.full_name.split('/');
                            let valid_seg = |s: &str| {
                                !s.is_empty()
                                    && s != "."
                                    && s != ".."
                                    && s.bytes().all(|b| {
                                        b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-')
                                    })
                            };
                            matches!((parts.next(), parts.next(), parts.next()), (Some(o), Some(r), None) if valid_seg(o) && valid_seg(r))
                        },
                        |e| {
                            e.child(self.button(
                                "open-github-repo",
                                "打开仓库",
                                Act::OpenExternal(format!("https://github.com/{}", repo.full_name)),
                                false,
                            ))
                        },
                    ),
            )
            .when(!repo.description.is_empty(), |e| {
                e.child(
                    type_size(13.5, p.muted)
                        .w_full()
                        .min_w_0()
                        .line_height(px(21.))
                        .child(repo.description.clone()),
                )
            })
            .when(!stats.is_empty(), |e| {
                e.child(row().w_full().min_w_0().flex_wrap().gap(px(6.)).children(
                    stats.into_iter().map(|label| {
                        div()
                            .px(px(8.))
                            .py(px(3.))
                            .rounded(px(6.))
                            .bg(rgb(p.paper))
                            .border_1()
                            .border_color(rgb(p.line))
                            .max_w_full()
                            .child(type_size(11.5, p.ink).truncate().child(label))
                    }),
                ))
            })
            .when(!repo.topics.is_empty(), |e| {
                e.child(row().w_full().min_w_0().flex_wrap().gap(px(5.)).children(
                    repo.topics.iter().map(|topic| {
                        div()
                            .px(px(7.))
                            .py(px(2.))
                            .rounded(px(99.))
                            .bg(rgb(p.hover))
                            .max_w_full()
                            .child(
                                type_size(11., p.accent)
                                    .truncate()
                                    .child(format!("#{topic}")),
                            )
                    }),
                ))
            })
            .audit_landmark("repo-profile-card")
    }

    fn video_status_strip(&self, a: &Article) -> impl IntoElement {
        let p = self.p;
        if a.needs_reparse {
            return row()
                .w_full()
                .min_w_0()
                .flex_wrap()
                .gap(px(10.))
                .px(px(14.))
                .py(px(11.))
                .mb(px(14.))
                .rounded(px(10.))
                .bg(rgb(p.soft))
                .border_1()
                .border_l_2()
                .border_color(rgb(p.amber))
                .child(glyph("info", 15., p.amber))
                .child(
                    col()
                        .flex_1()
                        .min_w_0()
                        .gap(px(2.))
                        .child(title(13.5, p.text).child("这条剪藏来自旧版网页抓取"))
                        .child(
                            type_size(12.5, p.muted)
                                .child("重新解析后可补全标准播放器、时长、简介、章节与转写入口。"),
                        ),
                )
                .when(!self.d.sample, |r| {
                    r.child(self.button(
                        "reparse-video-btn",
                        "重新解析为标准视频",
                        Act::ReparseVideo(a.id.clone()),
                        true,
                    ))
                })
                .audit_landmark("video-status-strip");
        }
        let sp = a.stage_progress.as_ref();
        let tx = a.transcription.as_ref();
        let active_action = tx.and_then(|t| t.action.as_ref()).is_some_and(|act| {
            matches!(
                act.state.as_str(),
                "pending_confirmation" | "confirmed" | "queued" | "running"
            )
        });
        let is_working = sp
            .is_some_and(|s| matches!(s.status.as_str(), "working" | "running" | "queued"))
            || tx.is_some_and(|t| {
                matches!(t.state.as_str(), "running" | "queued")
                    || t.action.as_ref().is_some_and(|act| {
                        matches!(act.state.as_str(), "confirmed" | "queued" | "running")
                    })
            });
        let is_failed = sp.is_some_and(|s| s.status == "failed")
            || tx.is_some_and(|t| {
                t.state == "failed" || t.action.as_ref().is_some_and(|act| act.state == "failed")
            });
        let bar_tone = if is_failed {
            p.error
        } else if is_working {
            p.accent
        } else {
            p.amber
        };
        let label_text = if let Some(s) = sp.filter(|s| !s.label.is_empty()) {
            s.label.clone()
        } else if let Some(act) = tx.and_then(|t| t.action.as_ref()) {
            match act.state.as_str() {
                "pending_confirmation" => "等待确认本地转写".to_owned(),
                "confirmed" | "queued" => "正在排队转写".to_owned(),
                "running" => "正在本地转写".to_owned(),
                "failed" => "转写未完成".to_owned(),
                "partial" => "已生成部分文字稿".to_owned(),
                _ => "本地转写".to_owned(),
            }
        } else if let Some(t) = tx {
            match t.state.as_str() {
                "running" => "正在本地转写".to_owned(),
                "queued" => "正在排队转写".to_owned(),
                "failed" => "转写未完成".to_owned(),
                "awaiting_authorization" => "待本地转写".to_owned(),
                _ => "尚未生成文字稿".to_owned(),
            }
        } else {
            "处理中".to_owned()
        };
        let chunk_note = tx
            .and_then(|t| {
                if t.chunk_total > 0 {
                    Some(format!("第 {}/{} 段", t.chunk_done, t.chunk_total))
                } else {
                    t.action
                        .as_ref()
                        .and_then(|act| match (act.segment, act.total_segments) {
                            (Some(s), Some(total)) if total > 0 => {
                                Some(format!("第 {s}/{total} 段"))
                            }
                            _ => None,
                        })
                }
            })
            .or_else(|| {
                sp.and_then(|s| (s.total > 0).then(|| format!("步骤 {}/{}", s.step, s.total)))
            });
        let progress_opt = sp
            .and_then(|s| s.progress)
            .or_else(|| {
                tx.and_then(|t| {
                    (t.chunk_total > 0).then(|| t.chunk_done as f32 / t.chunk_total as f32)
                })
            })
            .or_else(|| sp.and_then(|s| (s.total > 0).then(|| s.step as f32 / s.total as f32)));
        let show_bar = is_working
            || progress_opt.is_some()
            || sp.is_some_and(|s| matches!(s.status.as_str(), "waiting" | "queued"));
        let detail_text = sp
            .filter(|s| !s.detail.is_empty())
            .map(|s| s.detail.clone())
            .or_else(|| {
                tx.filter(|t| !t.reason.is_empty())
                    .map(|t| t.reason.clone())
            });
        let show_start_local =
            !self.d.sample && !active_action && tx.is_some_and(|t| t.can_start_local);
        let show_legacy_request = !self.d.sample
            && !show_start_local
            && !active_action
            && tx.is_some_and(|t| t.can_request_local && t.local_ready && t.action.is_none());
        let show_configure_local = !self.d.sample
            && !show_start_local
            && tx.is_some_and(|t| t.can_request_local && !t.local_ready && t.action.is_none());
        let show_tx_card = tx.and_then(|t| t.action.as_ref()).filter(|act| {
            !matches!(act.state.as_str(), "completed" | "cancelled" | "denied") || a.docs.is_empty()
        });
        col()
            .w_full()
            .min_w_0()
            .p(px(12.))
            .mb(px(14.))
            .gap(px(8.))
            .rounded(px(10.))
            .bg(rgb(p.soft))
            .border_1()
            .border_color(rgb(p.line))
            .child(
                row()
                    .w_full()
                    .min_w_0()
                    .flex_wrap()
                    .gap(px(8.))
                    .child(glyph(
                        if is_failed {
                            "circle-alert"
                        } else if is_working {
                            "loader-circle"
                        } else {
                            "audio-lines"
                        },
                        15.,
                        bar_tone,
                    ))
                    .child(title(13.5, p.text).child(label_text))
                    .when_some(chunk_note, |r, note| {
                        r.child(self.pill(note, p.muted, p.paper))
                    })
                    .child(fill())
                    .when(show_start_local, |r| {
                        r.child(self.button(
                            "start-local-tx",
                            "开始本地转写",
                            Act::StartLocalTranscription(a.id.clone(), a.capture.clone()),
                            true,
                        ))
                        .when(tx.is_some_and(|t| !t.local_ready), |r| {
                            r.child(self.button(
                                "open-tx-settings",
                                "转写设置",
                                Act::Ai(AiAction::Tab(AiTab::Transcription)),
                                false,
                            ))
                        })
                    })
                    .when(show_legacy_request, |r| {
                        r.child(self.button(
                            "request-local-tx",
                            "本地转写",
                            Act::Command(
                                "request_transcription",
                                json!({
                                    "rid": a.id,
                                    "capture": a.capture,
                                    "keep_audio": false
                                }),
                            ),
                            true,
                        ))
                        .child(self.button(
                            "open-tx-settings",
                            "转写设置",
                            Act::Ai(AiAction::Tab(AiTab::Transcription)),
                            false,
                        ))
                    })
                    .when(show_configure_local, |r| {
                        r.child(self.button(
                            "configure-local-tx",
                            "配置本地转写",
                            Act::Ai(AiAction::Tab(AiTab::Transcription)),
                            true,
                        ))
                    }),
            )
            .when(show_bar, |c| {
                c.child(self.progress_bar(progress_opt, bar_tone, 3.5))
            })
            .when(show_start_local || show_legacy_request, |c| {
                c.child(type_size(11.5, p.hint).child("在本机转写，默认不长期保留音频"))
            })
            .when_some(detail_text, |c, detail| {
                c.child(type_size(12., p.muted).child(detail))
            })
            .when_some(show_tx_card, |c, card| {
                c.child(self.action_card("reader-tx", card))
            })
            .audit_landmark("video-status-strip")
    }

    fn video_metadata_sections(&self, a: &Article, vm: &VideoMetadata) -> Div {
        let p = self.p;
        let desc = vm.description.trim();
        let desc_key = format!("{}/{}", a.id, a.capture.as_deref().unwrap_or(""));
        let expanded = self.d.is_video_desc_expanded(&a.id, a.capture.as_deref());
        let extra_prefixes = &self.d.nav.features.external_url_prefixes;
        let embed_rules = &self.d.nav.features.embed_rules;
        col()
            .w_full()
            .min_w_0()
            .gap(px(10.))
            .mb(px(16.))
            .when(!desc.is_empty(), |c| {
                let preview = truncate_cjk(desc, 68);
                c.child(
                    col()
                        .w_full()
                        .min_w_0()
                        .rounded(px(10.))
                        .bg(rgb(p.soft))
                        .border_1()
                        .border_color(rgb(p.line))
                        .px(px(12.))
                        .py(px(9.))
                        .gap(px(8.))
                        .child(
                            press(
                                "toggle-video-desc",
                                Act::ToggleVideoDescription(desc_key),
                                self.cx,
                            )
                            .flex()
                            .items_center()
                            .w_full()
                            .min_w_0()
                            .gap(px(6.))
                            .child(glyph(
                                if expanded {
                                    "chevron-down"
                                } else {
                                    "chevron-right"
                                },
                                14.,
                                p.muted,
                            ))
                            .child(title(12.5, p.ink).flex_shrink_0().child("视频简介"))
                            .when(!expanded, |r| {
                                r.child(
                                    type_size(12., p.hint)
                                        .flex_1()
                                        .min_w_0()
                                        .truncate()
                                        .child(preview),
                                )
                            }),
                        )
                        .when(expanded, |e| {
                            e.child(
                                div().w_full().min_w_0().text_color(rgb(p.ink)).child(
                                    Label::new(desc.to_owned())
                                        .selectable(true)
                                        .w_full()
                                        .text_size(px(13.))
                                        .line_height(px(21.)),
                                ),
                            )
                        })
                        .audit_landmark("video-description"),
                )
            })
            .when(!vm.chapters.is_empty(), |c| {
                c.child(
                    col()
                        .w_full()
                        .min_w_0()
                        .rounded(px(10.))
                        .bg(rgb(p.soft))
                        .border_1()
                        .border_color(rgb(p.line))
                        .px(px(12.))
                        .py(px(10.))
                        .gap(px(6.))
                        .child(
                            title(12.5, p.ink).child(format!("章节目录 · {}", vm.chapters.len())),
                        )
                        .children(vm.chapters.iter().enumerate().map(|(i, ch)| {
                            let tc = format_timecode(ch.start_ms);
                            let jump_act = video_jump_action(
                                a,
                                ch.start_ms,
                                self.d.sample,
                                extra_prefixes,
                                embed_rules,
                            );
                            let inner = row()
                                .w_full()
                                .min_w_0()
                                .gap(px(10.))
                                .px(px(6.))
                                .py(px(4.))
                                .rounded(px(6.))
                                .child(
                                    div()
                                        .font_family("Menlo")
                                        .text_size(px(11.5))
                                        .text_color(rgb(if jump_act.is_some() {
                                            p.accent
                                        } else {
                                            p.muted
                                        }))
                                        .flex_shrink_0()
                                        .child(tc),
                                )
                                .child(
                                    type_size(13., p.ink)
                                        .flex_1()
                                        .min_w_0()
                                        .truncate()
                                        .child(ch.title.clone()),
                                )
                                .when(jump_act.is_some(), |r| {
                                    r.child(glyph("arrow-up-right", 12., p.hint))
                                });
                            if let Some(act) = jump_act {
                                press(("video-chapter", i), act, self.cx)
                                    .w_full()
                                    .min_w_0()
                                    .rounded(px(6.))
                                    .hover(move |s| s.bg(rgb(p.hover)))
                                    .child(inner)
                                    .into_any_element()
                            } else {
                                inner.into_any_element()
                            }
                        }))
                        .audit_landmark("video-chapters"),
                )
            })
    }

    pub(super) fn reader(&self, a: &Article) -> Div {
        let p = self.p;
        let start = a.focus.is_none()
            && !matches!(
                self.d.route,
                Route::Read(_, Some(_)) | Route::Beside(_, Some(_), _)
            )
            && (!self.split_mode || self.d.split_cursor.is_none());
        let first = a
            .versions
            .iter()
            .find(|v| Some(&v.id) == a.capture.as_ref());
        let sequence = self
            .d
            .reading
            .as_ref()
            .and_then(|set| set.position(a).map(|i| (set, i)));
        let has_summary = !a.summary.is_empty();
        let translated_title = match &a.translation {
            Some(Translation::Ready { title }) if !self.d.original => Some(title),
            _ => None,
        };
        let is_bookmark = !self.d.sample
            && self.d.nav.features.vault_enabled
            && a.tags.iter().any(|t| t == "X 书签");
        let source_kind = if a.source_kind.is_empty() {
            if a.post_author.is_some() { "x" } else { "web" }
        } else {
            a.source_kind.as_str()
        };
        let source_label = if a.source_label.is_empty() {
            a.platform.as_str()
        } else {
            a.source_label.as_str()
        };
        let is_x = source_kind == "x";
        let display_title = a
            .post_author
            .as_ref()
            .or_else(|| translated_title.filter(|t| !t.is_empty()))
            .unwrap_or(&a.title)
            .clone();
        let x_display_name = a
            .author_name
            .as_deref()
            .or(a.post_author.as_deref())
            .unwrap_or(&a.title);
        let reading_jump = row()
            .flex_shrink_0()
            .when(!start, |e| {
                e.child(self.button(
                    "read-from-start",
                    "从头阅读",
                    Act::Locate(a.target(None)),
                    false,
                ))
            })
            .when(start, |e| {
                e.when_some(a.bookmark.clone(), |e, doc| {
                    e.child(self.button(
                        "continue",
                        "上次读到",
                        Act::Locate(a.target(Some(doc))),
                        false,
                    ))
                })
            });
        let header = if is_x {
            let (x_fg, x_bg) = self.source_palette("x");
            col()
                .w_full()
                .gap(px(10.))
                .mb(px(18.))
                .child(
                    row()
                        .w_full()
                        .gap(px(12.))
                        .child(
                            div()
                                .relative()
                                .size(px(42.))
                                .flex_shrink_0()
                                .child(self.avatar_badge(
                                    a.avatar.as_deref(),
                                    Some(x_display_name),
                                    "x",
                                    42.,
                                ))
                                .child(
                                    row()
                                        .absolute()
                                        .right(px(-2.))
                                        .bottom(px(-2.))
                                        .size(px(17.))
                                        .rounded_full()
                                        .justify_center()
                                        .bg(rgb(x_bg))
                                        .border_2()
                                        .border_color(rgb(p.paper))
                                        .child(self.brand_glyph("x", 9., x_fg)),
                                ),
                        )
                        .child(
                            col()
                                .flex_1()
                                .min_w_0()
                                .gap(px(2.))
                                .child(
                                    row()
                                        .w_full()
                                        .min_w_0()
                                        .gap(px(8.))
                                        .child(
                                            title(16., p.text)
                                                .min_w_0()
                                                .truncate()
                                                .child(x_display_name.to_owned()),
                                        )
                                        .when(a.pinned, |e| e.child(glyph("pin", 13., p.accent)))
                                        .when(a.read, |e| {
                                            e.child(glyph("book-open-check", 15., p.good))
                                        }),
                                )
                                .child(
                                    row()
                                        .gap(px(7.))
                                        .flex_wrap()
                                        .when_some(
                                            a.author_handle.as_deref().filter(|h| {
                                                let at = format!("@{h}");
                                                !x_display_name.eq_ignore_ascii_case(&at)
                                                    && !x_display_name.eq_ignore_ascii_case(h)
                                            }),
                                            |e, h| {
                                                e.child(
                                                    type_size(12.5, p.muted).child(format!("@{h}")),
                                                )
                                            },
                                        )
                                        .child(self.source_chip(source_kind, source_label))
                                        .when_some(first, |e, v| {
                                            e.child(
                                                type_size(12., p.hint).child(
                                                    v.date.chars().take(10).collect::<String>(),
                                                ),
                                            )
                                        })
                                        .when(a.reply_count > 0, |e| {
                                            e.child(
                                                type_size(12., p.muted).child(format!(
                                                    "· {} 条作者回复",
                                                    a.reply_count
                                                )),
                                            )
                                        }),
                                ),
                        )
                        .child(reading_jump),
                )
                .when(
                    a.post_author.is_none()
                        && a.title != x_display_name
                        && !a.title.starts_with('@'),
                    |e| {
                        e.child(
                            title(20., p.text)
                                .line_height(px(30.))
                                .child(a.title.clone()),
                        )
                    },
                )
        } else {
            col()
                .w_full()
                .gap(px(10.))
                .mb(px(18.))
                .child(
                    row()
                        .w_full()
                        .gap(px(8.))
                        .flex_wrap()
                        .child(self.source_chip(source_kind, source_label))
                        .when_some(a.author_name.as_deref(), |e, name| {
                            e.child(
                                type_size(12.5, p.ink)
                                    .max_w(px(220.))
                                    .truncate()
                                    .child(name.to_owned()),
                            )
                        })
                        .when_some(
                            a.video_metadata
                                .as_ref()
                                .and_then(|vm| vm.published_at.as_deref())
                                .filter(|s| !s.trim().is_empty())
                                .map(|s| s.trim().chars().take(10).collect::<String>())
                                .or_else(|| first.map(|v| v.date.chars().take(10).collect())),
                            |e, date_str| e.child(type_size(12.5, p.hint).child(date_str)),
                        )
                        .when_some(
                            a.video_metadata.as_ref().and_then(|vm| {
                                let formatted =
                                    format_duration(vm.duration_s?, vm.duration_estimated);
                                (!formatted.is_empty()).then_some(formatted)
                            }),
                            |e, dur| {
                                e.child(type_size(12.5, p.hint).child("·"))
                                    .child(type_size(12.5, p.muted).child(dur))
                            },
                        )
                        .when_some(a.total.filter(|n| *n > 0), |e, n| {
                            e.child(type_size(12.5, p.hint).child(format!("{n} 段")))
                        })
                        .when(a.pinned, |e| e.child(glyph("pin", 13., p.accent)))
                        .when(a.read, |e| e.child(glyph("book-open-check", 15., p.good)))
                        .child(fill())
                        .child(reading_jump),
                )
                .child(title(24., p.text).line_height(px(35.)).child(display_title))
        };
        let mut rendered_blocks = col().w_full().gap(px(0.));
        let mut idx = 0usize;
        let mut reply_header_shown = false;
        while idx < a.docs.len() {
            let role = a.docs[idx].x_role.as_deref();
            if is_x && role == Some("quote") {
                let mut quote_card = col()
                    .w_full()
                    .my(px(8.))
                    .px(px(14.))
                    .pt(px(10.))
                    .pb(px(10.))
                    .rounded(px(12.))
                    .bg(rgb(p.soft))
                    .border_1()
                    .border_color(rgb(p.line))
                    .gap(px(0.))
                    .child(
                        row()
                            .gap(px(5.))
                            .mb(px(2.))
                            .child(self.brand_glyph("x", 10.5, p.muted))
                            .child(title(11.5, p.muted).child("引用帖")),
                    );
                while idx < a.docs.len() && a.docs[idx].x_role.as_deref() == Some("quote") {
                    let b = &a.docs[idx];
                    let shown = if self.d.original {
                        &b.text
                    } else {
                        b.translated.as_ref().unwrap_or(&b.text)
                    };
                    if b.before.is_empty()
                        && b.after.is_empty()
                        && clean_x_block_text(shown, b.x_role.as_deref()).is_empty()
                    {
                        idx += 1;
                        continue;
                    }
                    quote_card = quote_card.child(
                        col()
                            .id(("read-block", idx))
                            .flex_shrink_0()
                            .children(
                                b.before
                                    .iter()
                                    .enumerate()
                                    .map(|(j, f)| self.figure("before", j, f)),
                            )
                            .child(self.paragraph(a, idx, b).audit_bleed("paragraph-box", 10.))
                            .children(
                                b.after
                                    .iter()
                                    .enumerate()
                                    .map(|(j, f)| self.figure("after", j, f)),
                            ),
                    );
                    idx += 1;
                }
                rendered_blocks = rendered_blocks.child(quote_card);
                continue;
            }
            if is_x && role == Some("reply") {
                if !reply_header_shown {
                    reply_header_shown = true;
                    rendered_blocks = rendered_blocks.child(
                        row()
                            .w_full()
                            .gap(px(8.))
                            .mt(px(18.))
                            .mb(px(8.))
                            .pt(px(14.))
                            .border_t_1()
                            .border_color(rgb(p.line))
                            .child(title(13., p.ink).child(if a.reply_count > 0 {
                                format!("作者回复 · {} 条", a.reply_count)
                            } else {
                                "作者回复".into()
                            }))
                            .child(type_size(11.5, p.hint).child("按归档顺序展示")),
                    );
                }
                let post_id = a.docs[idx].x_post.as_deref();
                let mut reply_group = col()
                    .flex_1()
                    .min_w_0()
                    .gap(px(0.))
                    .pl(px(12.))
                    .pb(px(10.))
                    .border_l_2()
                    .border_color(rgb(p.line));
                while idx < a.docs.len()
                    && a.docs[idx].x_role.as_deref() == Some("reply")
                    && a.docs[idx].x_post.as_deref() == post_id
                {
                    let b = &a.docs[idx];
                    let shown = if self.d.original {
                        &b.text
                    } else {
                        b.translated.as_ref().unwrap_or(&b.text)
                    };
                    if b.before.is_empty()
                        && b.after.is_empty()
                        && clean_x_block_text(shown, b.x_role.as_deref()).is_empty()
                    {
                        idx += 1;
                        continue;
                    }
                    reply_group = reply_group.child(
                        col()
                            .id(("read-block", idx))
                            .flex_shrink_0()
                            .children(
                                b.before
                                    .iter()
                                    .enumerate()
                                    .map(|(j, f)| self.figure("before", j, f)),
                            )
                            .child(self.paragraph(a, idx, b).audit_bleed("paragraph-box", 10.))
                            .children(
                                b.after
                                    .iter()
                                    .enumerate()
                                    .map(|(j, f)| self.figure("after", j, f)),
                            ),
                    );
                    idx += 1;
                }
                rendered_blocks = rendered_blocks.child(
                    row()
                        .w_full()
                        .items_start()
                        .gap(px(8.))
                        .child(
                            div()
                                .mt(px(14.))
                                .size(px(8.))
                                .rounded_full()
                                .bg(rgb(p.accent))
                                .flex_shrink_0(),
                        )
                        .child(reply_group),
                );
                continue;
            }
            let b = &a.docs[idx];
            let repeated_heading = idx == 0 && start && b.kind == "heading" && b.text == a.title;
            rendered_blocks = rendered_blocks.child(
                col()
                    .id(("read-block", idx))
                    .flex_shrink_0()
                    .children(
                        b.before
                            .iter()
                            .enumerate()
                            .map(|(j, f)| self.figure("before", j, f)),
                    )
                    .when(!repeated_heading, |e| {
                        e.child(self.paragraph(a, idx, b).audit_bleed("paragraph-box", 10.))
                    })
                    .children(
                        b.after
                            .iter()
                            .enumerate()
                            .map(|(j, f)| self.figure("after", j, f)),
                    ),
            );
            idx += 1;
        }
        self.column()
            .max_w(px(824.))
            .pr(px(68.))
            .pt(px(if self.split_mode { 22. } else { 26. }))
            .when(is_bookmark && self.split_mode, |e| {
                e.child(row().mb(px(16.)).child(self.split_tab_bar(a, false)))
            })
            .when(is_bookmark && !self.split_mode, |e| {
                e.child(row().mb(px(12.)).child(self.button(
                    "vault-detail",
                    self.vault_label().to_owned(),
                    Act::Go(Route::Vault(
                        Some(a.target(None)),
                        "thread".into(),
                        None,
                        None,
                    )),
                    false,
                )))
            })
            .when_some(sequence, |e, (set, i)| {
                e.child(self.reading_controls(set, i))
            })
            .child(header)
            .when(
                start
                    || self
                        .d
                        .player
                        .borrow()
                        .is_active_for(&a.id, a.capture.as_deref()),
                |e| {
                    e.when_some(a.playback.as_ref(), |e, pb| {
                        e.child(self.playback_card(a, pb))
                    })
                },
            )
            .when(start && should_show_video_status_strip(a), |e| {
                e.child(self.video_status_strip(a))
            })
            .when(start, |e| {
                e.when_some(
                    a.video_metadata
                        .as_ref()
                        .filter(|vm| !vm.description.trim().is_empty() || !vm.chapters.is_empty()),
                    |e, vm| e.child(self.video_metadata_sections(a, vm)),
                )
            })
            .when(start, |e| {
                e.when_some(a.repo_profile.as_ref(), |e, rp| {
                    e.child(self.repo_profile_card(rp))
                })
            })
            .when_some(a.version_note.as_ref(), |e, note| {
                e.child(type_size(13., p.amber).child(note.clone()))
            })
            .when_some(
                a.translation
                    .as_ref()
                    .filter(|tr| !start || !matches!(tr, Translation::Ready { .. })),
                |e, translation| e.child(self.language_bar(a, translation).mb(px(15.))),
            )
            .when(start && has_summary, |e| e.child(self.summary(a)))
            .when(start, |e| {
                e.children(
                    a.images
                        .iter()
                        .enumerate()
                        .map(|(i, img)| self.figure("lead", i, img)),
                )
            })
            .when(
                start
                    && !matches!(a.status.as_str(), "ready" | "saved")
                    && (a.docs.is_empty() || a.status != "needs_ai"),
                |e| {
                    e.child(
                        col()
                            .gap(px(5.))
                            .p(px(14.))
                            .bg(rgb(p.soft))
                            .rounded(px(10.))
                            .mb(px(16.))
                            .child(title(14., p.ink).child(a.label.clone()))
                            .child(type_size(13., p.muted).child(a.message.clone()))
                            .when(!a.readable && !a.notes.is_empty(), |e| {
                                e.child(row().mt(px(7.)).child(self.button(
                                    "view-note",
                                    "查看我的笔记",
                                    Act::OpenPanel(Panel::Notes),
                                    false,
                                )))
                            })
                            .when(!a.url.is_empty() && a.status == "registered", |e| {
                                e.child(
                                    row()
                                        .gap(px(8.))
                                        .child(glyph("link", 15., p.muted))
                                        .child(
                                            type_size(13., p.muted)
                                                .flex_1()
                                                .truncate()
                                                .child(a.url.clone()),
                                        )
                                        .child(self.button(
                                            "copy-site",
                                            "复制链接",
                                            Act::Copy(a.url.clone()),
                                            false,
                                        )),
                                )
                            })
                            .when(!self.d.sample && a.action == "retry_public_post", |e| {
                                e.child(
                                    row()
                                        .mt(px(7.))
                                        .gap(px(8.))
                                        .flex_wrap()
                                        .child(self.button(
                                            "retry-post",
                                            "重新获取公开文字",
                                            Act::Command("retry_public_post", json!({"rid":a.id})),
                                            true,
                                        ))
                                        .when(a.url.starts_with("https://x.com/"), |r| {
                                            r.child(self.button(
                                                "open-post",
                                                "打开原帖",
                                                Act::OpenPost,
                                                false,
                                            ))
                                        }),
                                )
                            })
                            .when(!self.d.sample && a.action == "refetch", |e| {
                                e.child(row().mt(px(7.)).child(self.button(
                                    "retry-resource",
                                    "重新获取",
                                    Act::Command("retry", json!({"rid":a.id, "refetch":true})),
                                    false,
                                )))
                            })
                            .when(
                                matches!(
                                    a.action.as_str(),
                                    "import" | "login" | "approve" | "refetch"
                                ),
                                |e| {
                                    e.child(row().mt(px(5.)).child(self.button(
                                        "import-source",
                                        "导入本地文件…",
                                        Act::ImportSource(a.url.clone()),
                                        false,
                                    )))
                                },
                            )
                            .when(a.action == "login" && a.transcription.is_none(), |e| {
                                e.child(
                                    type_size(12., p.muted)
                                        .child("此平台需要登录态或导入本地文件后才能读取。"),
                                )
                            }),
                    )
                },
            )
            .when(start && !a.docs.is_empty(), |e| {
                e.child(
                    row()
                        .gap(px(10.))
                        .border_b_1()
                        .border_color(rgb(p.line))
                        .pb(px(9.))
                        .mb(px(6.))
                        .flex_wrap()
                        .child(match &a.translation {
                            Some(tr @ Translation::Ready { .. }) => self.language_bar(a, tr),
                            _ => title(13., p.muted).child("原文"),
                        })
                        .child(fill())
                        .when(
                            self.d.nav.ai_ready
                                && !matches!(
                                    a.status.as_str(),
                                    "working" | "waiting" | "needs_content"
                                ),
                            |e| {
                                e.child(self.button(
                                    "summarize",
                                    if has_summary {
                                        "重新整理"
                                    } else {
                                        "生成摘要"
                                    },
                                    Act::Command(
                                        "summarize",
                                        json!({"capture":a.capture,"fresh":has_summary}),
                                    ),
                                    false,
                                ))
                            },
                        )
                        .when(!self.d.sample && a.repairable_images > 0, |e| {
                            e.child(self.button(
                                "repair-images",
                                format!("补齐缺失配图（{} 张）", a.repairable_images),
                                Act::Command(
                                    "repair_images",
                                    json!({"rid": a.id, "capture": a.capture}),
                                ),
                                false,
                            ))
                        })
                        .child(self.button("write-note", "写笔记", Act::NoteAt(None), false)),
                )
            })
            .when(!a.embedded_media.is_empty() && start, |e| {
                e.child(col().w_full().min_w_0().my(px(10.)).gap(px(6.)).children(
                    a.embedded_media.iter().enumerate().map(|(i, m)| {
                        let chip_kind = if m.platform.is_empty() {
                            "web"
                        } else {
                            m.platform.as_str()
                        };
                        let (fg, bg) = self.source_palette(chip_kind);
                        row()
                            .w_full()
                            .min_w_0()
                            .px(px(12.))
                            .py(px(9.))
                            .rounded(px(10.))
                            .bg(rgb(p.soft))
                            .border_1()
                            .border_color(rgb(p.line))
                            .gap(px(10.))
                            .child(
                                div()
                                    .size(px(26.))
                                    .rounded(px(7.))
                                    .bg(rgb(bg))
                                    .flex()
                                    .items_center()
                                    .justify_center()
                                    .flex_shrink_0()
                                    .child(self.brand_glyph(chip_kind, 13., fg)),
                            )
                            .child(
                                col()
                                    .flex_1()
                                    .min_w_0()
                                    .gap(px(2.))
                                    .child(
                                        title(12.5, p.text)
                                            .w_full()
                                            .truncate()
                                            .child(m.label.clone()),
                                    )
                                    .child(type_size(11.5, p.muted).w_full().child(m.note.clone())),
                            )
                            .when(m.has_capture, |r| {
                                r.when_some(m.resource_id.clone(), |r, target_rid| {
                                    r.child(self.button(
                                        ("open-embed", i),
                                        "查看",
                                        Act::Locate(Target::latest(&target_rid)),
                                        false,
                                    ))
                                })
                            })
                            .audit_landmark("embedded-media-card")
                    }),
                ))
            })
            .child(rendered_blocks)
            .when(a.next.is_none() && !a.comments.is_empty(), |e| {
                e.child(
                    col()
                        .w_full()
                        .mt(px(20.))
                        .pt(px(14.))
                        .border_t_1()
                        .border_color(rgb(p.line))
                        .gap(px(10.))
                        .child(
                            row()
                                .w_full()
                                .flex_wrap()
                                .gap(px(8.))
                                .child(
                                    title(13., p.ink)
                                        .flex_shrink_0()
                                        .child(format!("可见评论 · {} 条", a.comments.len())),
                                )
                                .child(
                                    type_size(11.5, p.hint)
                                        .child("收藏时已展开，独立于作者正文与 AI 摘要"),
                                ),
                        )
                        .children(a.comments.iter().map(|c| {
                            col()
                                .w_full()
                                .px(px(12.))
                                .py(px(10.))
                                .rounded(px(10.))
                                .bg(rgb(p.soft))
                                .border_1()
                                .border_color(rgb(p.line))
                                .gap(px(4.))
                                .child(
                                    row()
                                        .w_full()
                                        .min_w_0()
                                        .flex_wrap()
                                        .gap(px(6.))
                                        .child(
                                            title(12., p.ink)
                                                .min_w_0()
                                                .max_w_full()
                                                .truncate()
                                                .child(if !c.author_name.is_empty() {
                                                    c.author_name.clone()
                                                } else if !c.handle.is_empty() {
                                                    format!("@{}", c.handle)
                                                } else {
                                                    "用户".to_owned()
                                                }),
                                        )
                                        .when(!c.handle.is_empty(), |e| {
                                            e.child(
                                                type_size(11.5, p.hint)
                                                    .min_w_0()
                                                    .max_w_full()
                                                    .truncate()
                                                    .child(format!("@{}", c.handle)),
                                            )
                                        }),
                                )
                                .child(type_size(13.5, p.text).w_full().child(c.text.clone()))
                                .audit_landmark("comments-card")
                        })),
                )
            })
            .when(!a.unplaced.is_empty(), |e| {
                let count = a.unplaced.len();
                e.child(
                    col()
                        .mt(px(13.))
                        .gap(px(9.))
                        .child(row().child(self.button(
                            "unplaced",
                            if self.d.unplaced {
                                "收起图片".to_string()
                            } else {
                                format!("未定位图片 · {count} 张")
                            },
                            Act::Unplaced,
                            false,
                        )))
                        .when(self.d.unplaced, |el| {
                            el.children(
                                a.unplaced
                                    .iter()
                                    .enumerate()
                                    .map(|(i, f)| self.figure("extra", i, f)),
                            )
                        }),
                )
            })
            .when(a.next.is_none() && a.readable, |e| {
                e.when_some(sequence, |e, (set, i)| {
                    e.child(self.end_of_reading(set, i, a.read))
                })
            })
            .when_some(a.next.clone(), |e, cursor| {
                let next_act = if self.split_mode && matches!(self.d.page, Page::Shelf(_)) {
                    Act::SplitPage(a.target(None), cursor)
                } else {
                    Act::Go(self.d.reader_route(a.target(None), Some(cursor)))
                };
                e.child(row().justify_center().mt(px(18.)).child(self.button(
                    "next-text",
                    "接着读",
                    next_act,
                    false,
                )))
            })
    }
}

#[cfg(test)]
mod tests {
    use super::{
        Article, Playback, TranscriptionSummary, clean_x_block_text, format_duration,
        should_show_video_status_strip, time_jump_url,
    };

    #[test]
    fn clean_x_block_text_strips_standalone_and_prefixed_url_headers() {
        assert_eq!(
            clean_x_block_text("引用帖 https://x.com/gridlab/status/920002", Some("quote")),
            ""
        );
        assert_eq!(
            clean_x_block_text(
                "引用帖 https://x.com/gridlab/status/920002\n正文内容",
                Some("quote")
            ),
            "正文内容"
        );
        assert_eq!(
            clean_x_block_text(
                "作者回复 1 https://x.com/u/status/1\n补充说明",
                Some("reply")
            ),
            "补充说明"
        );
        assert_eq!(
            clean_x_block_text("引用帖 https://x.com/gridlab/status/920002", Some("main")),
            "引用帖 https://x.com/gridlab/status/920002"
        );
    }

    #[test]
    fn time_jump_url_inserts_t_before_fragment() {
        let pb = Playback {
            provider: "youtube".into(),
            video_id: "abc123".into(),
            part: None,
            watch_url: "https://www.youtube.com/watch?v=abc123#section".into(),
            supports_time: true,
            poster: None,
            embed_url: None,
            time_param: None,
        };
        assert_eq!(
            time_jump_url(&pb, 42_500, &[]).as_deref(),
            Some("https://www.youtube.com/watch?v=abc123&t=42#section")
        );
    }

    #[test]
    fn format_duration_handles_minutes_hours_estimated_and_invalid_values() {
        assert_eq!(format_duration(742.0, false), "12:22");
        assert_eq!(format_duration(742.0, true), "≈ 12:22");
        assert_eq!(format_duration(3725.0, false), "1:02:05");
        assert_eq!(format_duration(65.4, true), "≈ 01:05");
        assert_eq!(format_duration(0.0, false), "");
        assert_eq!(format_duration(-5.0, false), "");
        assert_eq!(format_duration(f64::NAN, true), "");
    }

    #[test]
    fn video_status_strip_remains_visible_on_ready_and_saved_videos() {
        let base_json = serde_json::json!({
            "id": "v1",
            "title": "Sample Video",
            "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "platform": "youtube",
            "capture": "c1",
            "read": false,
            "pinned": false,
            "status": "ready",
            "action": "",
            "message": "",
            "label": "已保存",
            "readable": true,
            "overview": "",
            "points": [],
            "summary": [],
            "summary_clipped": false,
            "docs": [{"id": "d1", "kind": "paragraph", "text": "intro", "pos": 0, "ms": null, "translated": null}],
            "next": null,
            "total": 1,
            "focus": null,
            "version_note": null,
            "bookmark": null,
            "versions": [],
            "images": [],
            "unplaced": [],
            "topics": [],
            "tags": [],
            "notes": [],
            "threads": [],
            "chat": null
        });
        let mut ready_video: Article = serde_json::from_value(base_json).unwrap();
        assert!(!should_show_video_status_strip(&ready_video));

        ready_video.transcription = Some(TranscriptionSummary {
            state: "awaiting_authorization".into(),
            can_start_local: true,
            ..Default::default()
        });
        assert!(should_show_video_status_strip(&ready_video));

        ready_video.status = "saved".into();
        ready_video.transcription = None;
        ready_video.needs_reparse = true;
        assert!(should_show_video_status_strip(&ready_video));

        ready_video.needs_reparse = false;
        ready_video.transcription = Some(TranscriptionSummary {
            state: "completed".into(),
            can_start_local: false,
            can_request_local: false,
            ..Default::default()
        });
        assert!(!should_show_video_status_strip(&ready_video));
    }
}
