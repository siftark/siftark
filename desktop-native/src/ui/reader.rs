use super::*;
use gpui_component::{Selectable, label::Label, popover::Popover, text::TextView};

#[derive(IntoElement)]
struct RailOverflowTrigger {
    id: ElementId,
    label: &'static str,
    p: Ink,
    selected: bool,
}

impl Selectable for RailOverflowTrigger {
    fn selected(mut self, selected: bool) -> Self {
        self.selected = selected;
        self
    }

    fn is_selected(&self) -> bool {
        self.selected
    }
}

impl RenderOnce for RailOverflowTrigger {
    fn render(self, _: &mut Window, _: &mut App) -> impl IntoElement {
        let p = self.p;
        let label = self.label;
        let btn = div();
        #[cfg(feature = "ui-test")]
        let btn = crate::ui_test::register(btn, self.id.clone());
        btn.id(self.id)
            .size(px(29.))
            .rounded(px(7.))
            .flex()
            .items_center()
            .justify_center()
            .flex_shrink_0()
            .cursor_pointer()
            .when(self.selected, |e| e.bg(rgb(p.hover)))
            .hover(move |s| s.bg(rgb(p.hover)))
            .tooltip(move |w, cx| Tooltip::new(label).build(w, cx))
            .child(glyph("ellipsis", 16., p.ink))
    }
}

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
    let is_raw_url_header = (head.starts_with("引用帖 ")
        || head.starts_with("作者回复")
        || head.starts_with("Quoted post ")
        || head.starts_with("Author reply"))
        && (head.contains("https://") || head.contains("http://"));
    if is_raw_url_header {
        let rest: Vec<&str> = lines.collect();
        return rest.join("\n").trim().to_owned();
    }
    raw.to_owned()
}

fn responsive_player_height(reader_pane_w: f32) -> f32 {
    let media_w = (reader_pane_w.min(824.) - 100. - 26.).clamp(240., 680.);
    (media_w * 9. / 16.).round().clamp(156., 382.)
}

impl Ui<'_, '_> {
    pub(super) fn rail(&self, a: &Article) -> Div {
        let p = self.p;
        let mark = |field: &str, enabled: bool| {
            Act::Command("mark", json!({"rid":a.id,"field":field,"enabled":enabled}))
        };
        let desk_weak = self.cx.entity().downgrade();
        let has_capture = a.capture.is_some();
        let article_url = a.url.clone();
        let lbl_topics = self.t("加入专题", "Topics");
        let lbl_details = self.t("标题与标签", "Title & Tags");
        let lbl_export = self.t("导出此版本", "Export");
        let lbl_versions = self.t("历史版本", "Versions");
        let lbl_copy_url = self.t("复制原文链接", "Copy URL");
        let more_popover = Popover::new("rail-overflow")
            .anchor(Anchor::TopRight)
            .p(px(5.))
            .min_w(px(164.))
            .trigger(RailOverflowTrigger {
                id: "rail-more".into(),
                label: self.t("更多操作", "More"),
                p,
                selected: false,
            })
            .content(move |_, _, cx| {
                let pop = cx.entity().downgrade();
                let menu_row =
                    |id: &'static str, icon_name: &'static str, text: &'static str, act: Act| {
                        let desk = desk_weak.clone();
                        let pop = pop.clone();
                        let item = div();
                        #[cfg(feature = "ui-test")]
                        let item = crate::ui_test::register(item, ElementId::from(id));
                        item.id(id)
                            .flex()
                            .items_center()
                            .w_full()
                            .gap(px(8.))
                            .px(px(9.))
                            .py(px(6.))
                            .rounded(px(6.))
                            .cursor_pointer()
                            .hover(move |s| s.bg(rgb(p.hover)))
                            .on_click(move |_, w, cx| {
                                cx.stop_propagation();
                                let _ = pop.update(cx, |st, cx| st.dismiss(w, cx));
                                let _ = desk.update(cx, |s, cx| s.act(act.clone(), w, cx));
                            })
                            .child(glyph(icon_name, 14., p.muted))
                            .child(type_size(13., p.ink).child(text))
                    };
                col()
                    .w_full()
                    .gap(px(2.))
                    .child(menu_row(
                        "file-under",
                        "folder",
                        lbl_topics,
                        Act::OpenPanel(Panel::Topics),
                    ))
                    .child(menu_row(
                        "details",
                        "tags",
                        lbl_details,
                        Act::OpenPanel(Panel::Details),
                    ))
                    .when(has_capture, |el| {
                        el.child(menu_row(
                            "export-file",
                            "download",
                            lbl_export,
                            Act::OpenExport(true),
                        ))
                    })
                    .child(menu_row(
                        "history",
                        "clock-arrow-left",
                        lbl_versions,
                        Act::OpenPanel(Panel::Versions),
                    ))
                    .when(!article_url.is_empty(), |el| {
                        el.child(div().h(px(1.)).bg(rgb(p.line)).my(px(2.)))
                            .child(menu_row(
                                "link",
                                "link",
                                lbl_copy_url,
                                Act::Copy(article_url.clone()),
                            ))
                    })
            });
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
                "read-article",
                if a.read { "book-open-check" } else { "check" },
                if a.read {
                    self.t("标为未读", "Mark unread")
                } else {
                    self.t("标为已读", "Mark read")
                },
                mark("read", !a.read),
            ))
            .child(self.icon(
                "pin-article",
                if a.pinned { "pin-off" } else { "pin" },
                if a.pinned {
                    self.t("取消置顶", "Unpin")
                } else {
                    self.t("置顶", "Pin")
                },
                mark("pin", !a.pinned),
            ))
            .child(div().h(px(1.)).bg(rgb(p.line)).mx(px(4.)))
            .when(a.has_companion_access() && a.capture.is_some(), |e| {
                e.child(self.icon(
                    "open-companion",
                    "messages-square",
                    self.t("边读边问", "Companion"),
                    if matches!(self.d.route, Route::Beside(..)) {
                        Act::CloseCompanion
                    } else {
                        Act::Companion(None)
                    },
                ))
            })
            .child(self.icon(
                "show-notes",
                "notebook-pen",
                self.t("笔记与批注", "Notes"),
                Act::OpenPanel(Panel::Notes),
            ))
            .child(more_popover)
    }
    fn hover_tool_icon(
        &self,
        id: (&'static str, usize),
        name: &str,
        label: &'static str,
        act: Act,
    ) -> Stateful<Div> {
        let p = self.p;
        press(id, act, self.cx)
            .size(px(18.))
            .rounded(px(4.))
            .flex()
            .items_center()
            .justify_center()
            .flex_shrink_0()
            .hover(move |s| s.bg(rgb(p.hover)))
            .tooltip(move |w, cx| Tooltip::new(label).build(w, cx))
            .child(glyph(name, 12., p.ink))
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
        let label = |part_idx: usize, text: &String| {
            let cleaned = clean_x_block_text(text, b.x_role.as_deref());
            let is_table = b.kind != "code_block"
                && cleaned.trim_start().starts_with('|')
                && cleaned.trim_end().ends_with('|');
            let base = if b.kind == "code_block" || is_table {
                Label::new(cleaned)
                    .selectable(true)
                    .w_full()
                    .into_any_element()
            } else {
                let parsed = parse_inline_md_cached(&cleaned, p);
                if parsed.styles.is_empty() && parsed.links.is_empty() {
                    Label::new(parsed.text)
                        .selectable(true)
                        .w_full()
                        .into_any_element()
                } else {
                    let tv_id = SharedString::from(format!(
                        "md-{}-{}-{i}-{part_idx}-{}",
                        a.id,
                        b.id,
                        usize::from(translated)
                    ));
                    div()
                        .w_full()
                        .min_w_0()
                        .child(
                            TextView::markdown(tv_id, cleaned)
                                .selectable(true)
                                .on_link_click(|url, _, _, cx| {
                                    if url.starts_with("https://") || url.starts_with("http://") {
                                        cx.open_url(url.as_ref());
                                    }
                                }),
                        )
                        .into_any_element()
                }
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
        let cue_act = b
            .ms
            .filter(|_| exact_time)
            .and_then(|ms| video_jump_action(a, ms, self.d.sample, extra_prefixes, embed_rules));
        let position = if let Some(ms) = b.ms {
            if exact_time {
                format_timecode(ms)
            } else {
                let tc = format_timecode(ms);
                match self.d.locale {
                    UiLocale::ZhCn => format!("{tc} 附近"),
                    UiLocale::EnUs => format!("~{tc}"),
                }
            }
        } else {
            b.pos
                .map(|n| match self.d.locale {
                    UiLocale::ZhCn => format!("第 {} 段", n + 1),
                    UiLocale::EnUs => format!("¶{}", n + 1),
                })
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
                                self.t("对应译文", "Translated Passage")
                            } else {
                                self.t("定位到原文", "Cited Passage")
                            }))
                        })
                        .when(bookmark, |e| {
                            e.child(glyph("bookmark-check", 14., p.accent))
                        })
                        .child(if let Some(act) = cue_act {
                            press(("cue-jump", i), act, self.cx)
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
            .when(parts.is_empty(), |e| e.child(label(0, text)))
            .children(parts.iter().enumerate().map(|(idx, part)| match part {
                ReadingPart::Text(t) => label(idx, t).into_any_element(),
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
                    self.hover_tool_icon(id, name, label_text, act)
                }
            };
        let show_meta_pos = focus || bookmark || b.ms.is_some();
        let toolbar = row()
            .gap(px(2.))
            .h(px(if focus { 27. } else { 19. }))
            .when(!focus, |e| {
                let e = e
                    .absolute()
                    .right(px(6.))
                    .top(px(-6.))
                    .bg(rgb(p.paper))
                    .rounded(px(7.))
                    .px(px(4.))
                    .gap(px(2.))
                    .border_1()
                    .border_color(rgb(p.line))
                    .shadow_sm()
                    .invisible()
                    .group_hover("paragraph", |s| s.visible())
                    .when(!show_meta_pos, |el| {
                        el.child(
                            type_size(11., p.hint)
                                .line_height(px(15.))
                                .flex_shrink_0()
                                .child(position),
                        )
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
                    self.t("带着这段原文提问", "Ask about this passage"),
                    Act::AskPassage(b.id.clone()),
                )
                .audit_landmark("paragraph-toolbar-action"),
            )
            .child(tool_btn(
                ("collect-passage", i),
                if clipped { "check" } else { "highlighter" },
                if clipped {
                    self.t("已在摘录本中", "Saved in Notebook")
                } else {
                    self.t("把这段原文存入摘录本", "Save passage to Notebook")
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
                self.t("批注本段", "Annotate passage"),
                Act::NoteAt(Some(b.id.clone())),
            ))
            .child(tool_btn(
                ("pin", i),
                "bookmark",
                self.t("记下阅读位置", "Bookmark position"),
                Act::Command("bookmark", json!({"capture":a.capture,"doc":b.id})),
            ))
            .child(tool_btn(
                ("copy", i),
                "copy",
                self.t("复制本段", "Copy passage"),
                Act::Copy(text.clone()),
            ));
        col()
            .relative()
            .group("paragraph")
            .gap(px(3.))
            .mx(px(-10.))
            .pt(px(if focus { 11. } else { 13. }))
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
                self.t("摘要", "Summary")
            } else {
                self.t("速览", "Overview")
            }))
            .child(fill())
            .when(!a.overview.is_empty() || !a.points.is_empty(), |e| {
                e.child(
                    self.button(
                        "summary-toggle",
                        if expanded {
                            self.t("收起", "Collapse")
                        } else if a.summary_clipped {
                            self.t("展开摘要", "Expand")
                        } else {
                            self.t("完整摘要", "Full Summary")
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
                    e.child(type_size(13., p.amber).child(self.t(
                        "摘要较长，这里显示前 256 KB。",
                        "Summary truncated to the first 256 KB.",
                    )))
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
        let bar = row().gap(px(8.)).flex_wrap();
        match translation {
            Translation::Ready { .. } => {
                let mode_parallel = self.d.parallel;
                let mode_original = !self.d.parallel && self.d.original;
                let mode_translated = !self.d.parallel && !self.d.original;
                let orig_id = if mode_translated {
                    "toggle-language"
                } else {
                    "lang-original"
                };
                let trans_id = if mode_translated {
                    "lang-translated"
                } else {
                    "toggle-language"
                };
                let seg_btn = |id: &'static str,
                               label: &'static str,
                               active: bool,
                               on_select: fn(&mut Desk, &mut Window, &mut Context<Desk>)| {
                    let el = div();
                    #[cfg(feature = "ui-test")]
                    let el = crate::ui_test::register(el, ElementId::from(id));
                    el.id(id)
                        .h(px(25.))
                        .px(px(9.))
                        .flex()
                        .items_center()
                        .flex_shrink_0()
                        .rounded(px(6.))
                        .cursor_pointer()
                        .text_size(px(12.))
                        .text_color(rgb(if active { p.text } else { p.muted }))
                        .when(active, |e| {
                            e.bg(rgb(if p.dark { p.hover } else { p.paper }))
                                .shadow_sm()
                                .font_weight(FontWeight::MEDIUM)
                        })
                        .when(!active, |e| e.hover(move |s| s.text_color(rgb(p.text))))
                        .on_click(self.cx.listener(move |s, _: &ClickEvent, w, cx| {
                            cx.stop_propagation();
                            on_select(s, w, cx);
                        }))
                        .child(label)
                };
                bar.child(
                    row()
                        .p(px(2.))
                        .gap(px(1.))
                        .rounded(px(8.))
                        .bg(rgb(p.soft))
                        .border_1()
                        .border_color(rgb(p.line))
                        .flex_shrink_0()
                        .child(seg_btn(
                            orig_id,
                            self.t("原文", "Original"),
                            mode_original,
                            |s, w, cx| {
                                if !s.parallel && !s.original {
                                    s.act(Act::ToggleLanguage, w, cx);
                                } else {
                                    s.original = true;
                                    s.last_original_mode = true;
                                    s.parallel = false;
                                    cx.notify();
                                }
                            },
                        ))
                        .child(seg_btn(
                            trans_id,
                            self.t("译文", "Translated"),
                            mode_translated,
                            |s, w, cx| {
                                if s.parallel || s.original {
                                    s.act(Act::ToggleLanguage, w, cx);
                                }
                            },
                        ))
                        .child(seg_btn(
                            "parallel-text",
                            self.t("双语", "Bilingual"),
                            mode_parallel,
                            |s, w, cx| s.act(Act::ParallelText, w, cx),
                        )),
                )
                .when(!self.d.sample && self.d.nav.ai_ready, |e| {
                    e.child(self.icon(
                        "retranslate",
                        "refresh-cw",
                        self.t("重新翻译", "Retranslate"),
                        Act::Command(
                            "translate",
                            json!({"capture": a.capture, "force_retranslate": true}),
                        ),
                    ))
                })
            }
            Translation::TooLong => bar.child(type_size(13., p.muted).child(self.t(
                "全文较长，暂时只能阅读原文。",
                "Article is too long for full-text translation.",
            ))),
            _ if self.d.sample => bar.child(type_size(13., p.muted).child(self.t(
                "体验库仅读取本机内容。",
                "Sample vault displays bundled content only.",
            ))),
            _ if !self.d.nav.ai_ready => bar
                .child(type_size(13., p.muted).child(self.t(
                    "尚未配置可用翻译模型（支持公网或本机回环 Ollama / LM Studio / oMLX）。",
                    "No translation model configured (supports cloud or local Ollama / LM Studio / oMLX).",
                )))
                .child(self.button(
                    "settings-for-translation",
                    self.t("AI 设置", "AI Settings"),
                    Act::OpenSettings(AiTab::Models),
                    false,
                )),
            Translation::Queued => bar
                .child(glyph("loader-circle", 13., p.accent))
                .child(type_size(13., p.muted).child(self.t(
                    "正在后台分段翻译全文，完成后自动刷新显示…",
                    "Translating in the background; this view will refresh automatically…",
                ))),
            Translation::Available | Translation::Failed { .. } => {
                let translate_btn = match self.d.locale {
                    UiLocale::ZhCn => format!("用 {} 翻译全文", self.d.nav.model),
                    UiLocale::EnUs => format!("Translate with {}", self.d.nav.model),
                };
                bar.child(type_size(13., p.muted).child(
                    if let Translation::Failed { reason } = translation {
                        reason.clone().unwrap_or_else(|| {
                            self.t(
                                "没有可用译文，可重新提交。",
                                "Translation unavailable; try again.",
                            )
                            .to_owned()
                        })
                    } else {
                        self.t("外文内容", "Foreign-language content").to_owned()
                    },
                ))
                .child(self.button(
                    "translate",
                    translate_btn,
                    Act::Command("translate", json!({"capture":a.capture})),
                    false,
                ))
            }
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
            self.t("YouTube 视频", "YouTube Video").to_owned()
        } else if !a.source_label.is_empty() {
            match self.d.locale {
                UiLocale::ZhCn => format!("{} 视频", a.source_label),
                UiLocale::EnUs => format!("{} Video", a.source_label),
            }
        } else {
            self.t("在线视频", "Online Video").to_owned()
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
        let player_h = responsive_player_height(self.reader_pane_w);
        let media_box = if playing {
            div()
                .relative()
                .w_full()
                .h(px(player_h))
                .rounded(px(9.))
                .overflow_hidden()
                .bg(rgb(p.media_bg))
                .border_1()
                .border_color(rgb(p.line))
                .child(crate::player::PlayerSlot::new(self.d.player.clone()))
        } else {
            let poster_arc = pb.poster.as_ref().and_then(Figure::path_arc);
            let has_poster = poster_arc.is_some();
            let poster_content = if let Some(path) = poster_arc {
                div()
                    .size_full()
                    .flex()
                    .items_center()
                    .justify_center()
                    .child(img(path).w_full().h_full().object_fit(ObjectFit::Contain))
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
                    .child(
                        type_size(12., fg).child(self.t("未获取到静态封面", "No video thumbnail")),
                    )
                    .into_any_element()
            };
            div()
                .w_full()
                .h(px(if has_poster { player_h.min(300.) } else { 120. }))
                .rounded(px(9.))
                .overflow_hidden()
                .bg(rgb(if has_poster { p.media_bg } else { bg }))
                .when(has_poster, |e| e.border_1().border_color(rgb(p.line)))
                .child(poster_content)
        };
        let status_text = if playing {
            if let Some(secs) = start_secs.filter(|&s| s > 0) {
                let tc = format_timecode(u64::from(secs) * 1000);
                match self.d.locale {
                    UiLocale::ZhCn => format!("官方在线嵌入 · 零本地缓存 · 从 {tc}"),
                    UiLocale::EnUs => format!("Official embed · no local cache · from {tc}"),
                }
            } else {
                self.t(
                    "官方在线嵌入 · 零本地缓存",
                    "Official embed · no local cache",
                )
                .to_owned()
            }
        } else {
            self.t(
                "在线播放 · 零本地视频缓存",
                "Stream online · no local video cache",
            )
            .to_owned()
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
                                    self.t("收起播放器", "Close Player"),
                                    Act::StopInline,
                                    true,
                                ))
                            })
                            .when(!playing && can_embed, |e| {
                                e.child(self.button(
                                    "play-inline-player",
                                    self.t("应用内播放", "Play Inline"),
                                    Act::PlayInline(None),
                                    true,
                                ))
                            })
                            .child(self.button(
                                "open-watch-url",
                                self.t("在原站观看", "Watch Original"),
                                Act::OpenExternal(pb.watch_url.clone()),
                                !playing && !can_embed,
                            ))
                            .child(self.button(
                                "copy-watch-url",
                                self.t("复制链接", "Copy Link"),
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
                                self.t("打开仓库", "Open Repo"),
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
                        .child(title(13.5, p.text).child(self.t(
                            "这条剪藏来自旧版网页抓取",
                            "Clipped with an older web parser",
                        )))
                        .child(type_size(12.5, p.muted).child(self.t(
                            "重新解析后可补全标准播放器、时长、简介、章节与转写入口。",
                            "Reparse to restore the standard player, duration, chapters, and transcription.",
                        ))),
                )
                .when(!self.d.sample, |r| {
                    r.child(self.button(
                        "reparse-video-btn",
                        self.t("重新解析为标准视频", "Reparse Video"),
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
                "pending_confirmation" => {
                    self.t("等待确认本地转写", "Awaiting transcription confirmation")
                }
                "confirmed" | "queued" => self.t("正在排队转写", "Queued for transcription"),
                "running" => self.t("正在本地转写", "Transcribing locally"),
                "failed" => self.t("转写未完成", "Transcription incomplete"),
                "partial" => self.t("已生成部分文字稿", "Partial transcript ready"),
                _ => self.t("本地转写", "Local Transcription"),
            }
            .to_owned()
        } else if let Some(t) = tx {
            match t.state.as_str() {
                "running" => self.t("正在本地转写", "Transcribing locally"),
                "queued" => self.t("正在排队转写", "Queued for transcription"),
                "failed" => self.t("转写未完成", "Transcription incomplete"),
                "awaiting_authorization" => self.t("待本地转写", "Ready to transcribe"),
                _ => self.t("尚未生成文字稿", "No transcript yet"),
            }
            .to_owned()
        } else {
            self.t("处理中", "Processing").to_owned()
        };
        let chunk_note = tx
            .and_then(|t| {
                if t.chunk_total > 0 {
                    Some(match self.d.locale {
                        UiLocale::ZhCn => format!("第 {}/{} 段", t.chunk_done, t.chunk_total),
                        UiLocale::EnUs => format!("Part {}/{}", t.chunk_done, t.chunk_total),
                    })
                } else {
                    t.action
                        .as_ref()
                        .and_then(|act| match (act.segment, act.total_segments) {
                            (Some(s), Some(total)) if total > 0 => Some(match self.d.locale {
                                UiLocale::ZhCn => format!("第 {s}/{total} 段"),
                                UiLocale::EnUs => format!("Part {s}/{total}"),
                            }),
                            _ => None,
                        })
                }
            })
            .or_else(|| {
                sp.and_then(|s| {
                    (s.total > 0).then(|| match self.d.locale {
                        UiLocale::ZhCn => format!("步骤 {}/{}", s.step, s.total),
                        UiLocale::EnUs => format!("Step {}/{}", s.step, s.total),
                    })
                })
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
            })
            .or_else(|| (!a.message.is_empty()).then(|| a.message.clone()));
        let show_start_local =
            !self.d.sample && !active_action && tx.is_some_and(|t| t.can_start_local);
        let show_legacy_request = !self.d.sample
            && !show_start_local
            && !active_action
            && tx.is_some_and(|t| t.can_request_local && t.local_ready && t.action.is_none());
        let show_configure_local = !self.d.sample
            && !show_start_local
            && tx.is_some_and(|t| t.can_request_local && !t.local_ready && t.action.is_none());
        let show_import_fallback =
            !a.readable && matches!(a.action.as_str(), "import" | "login") && tx.is_none();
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
                            self.t("开始本地转写", "Transcribe"),
                            Act::StartLocalTranscription(a.id.clone(), a.capture.clone()),
                            true,
                        ))
                        .when(tx.is_some_and(|t| !t.local_ready), |r| {
                            r.child(self.button(
                                "open-tx-settings",
                                self.t("转写设置", "Settings"),
                                Act::Ai(AiAction::Tab(AiTab::Transcription)),
                                false,
                            ))
                        })
                    })
                    .when(show_legacy_request, |r| {
                        r.child(self.button(
                            "request-local-tx",
                            self.t("本地转写", "Transcribe"),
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
                            self.t("转写设置", "Settings"),
                            Act::Ai(AiAction::Tab(AiTab::Transcription)),
                            false,
                        ))
                    })
                    .when(show_configure_local, |r| {
                        r.child(self.button(
                            "configure-local-tx",
                            self.t("配置本地转写", "Set Up Transcription"),
                            Act::Ai(AiAction::Tab(AiTab::Transcription)),
                            true,
                        ))
                    })
                    .when(show_import_fallback, |r| {
                        r.child(self.button(
                            "import-source",
                            self.t("导入本地文件…", "Import File…"),
                            Act::ImportSource(a.url.clone()),
                            false,
                        ))
                    }),
            )
            .when(show_bar, |c| {
                c.child(self.progress_bar(progress_opt, bar_tone, 3.5))
            })
            .when(show_start_local || show_legacy_request, |c| {
                c.child(type_size(11.5, p.hint).child(self.t(
                    "在本机转写，默认不长期保留音频",
                    "Runs locally; audio is not kept by default.",
                )))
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
                            .child(
                                title(12.5, p.ink)
                                    .flex_shrink_0()
                                    .child(self.t("视频简介", "Description")),
                            )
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
                        .child(title(12.5, p.ink).child(match self.d.locale {
                            UiLocale::ZhCn => format!("章节目录 · {}", vm.chapters.len()),
                            UiLocale::EnUs => format!("Chapters · {}", vm.chapters.len()),
                        }))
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
            && a.tags.iter().any(|t| t == "X 书签" || t == "X Bookmarks");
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
                    self.t("从头阅读", "Back to Top"),
                    Act::Locate(a.target(None)),
                    false,
                ))
            })
            .when(start, |e| {
                e.when_some(a.bookmark.clone(), |e, doc| {
                    e.child(self.button(
                        "continue",
                        self.t("上次读到", "Resume"),
                        Act::Locate(a.target(Some(doc))),
                        false,
                    ))
                })
            });
        let header = if is_x {
            let (x_fg, x_bg) = self.source_palette("x");
            let x_replies_text = match self.d.locale {
                UiLocale::ZhCn => format!("· {} 条作者回复", a.reply_count),
                UiLocale::EnUs => {
                    if a.reply_count == 1 {
                        "· 1 author reply".into()
                    } else {
                        format!("· {} author replies", a.reply_count)
                    }
                }
            };
            col()
                .w_full()
                .gap(px(10.))
                .mb(px(18.))
                .child(
                    row()
                        .w_full()
                        .flex_wrap()
                        .gap(px(12.))
                        .child(
                            div()
                                .relative()
                                .size(px(42.))
                                .flex_shrink_0()
                                .child(self.avatar_badge_arc(
                                    a.avatar_arc(),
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
                                .min_w(px(140.))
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
                                            e.child(type_size(12., p.muted).child(x_replies_text))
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
                            let para_text = match self.d.locale {
                                UiLocale::ZhCn => format!("{n} 段"),
                                UiLocale::EnUs => format!("{n} ¶"),
                            };
                            e.child(type_size(12.5, p.hint).child(para_text))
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
                            .child(title(11.5, p.muted).child(self.t("引用帖", "Quoted Post"))),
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
                    let replies_heading = if a.reply_count > 0 {
                        match self.d.locale {
                            UiLocale::ZhCn => format!("作者回复 · {} 条", a.reply_count),
                            UiLocale::EnUs => format!("Author Replies · {}", a.reply_count),
                        }
                    } else {
                        self.t("作者回复", "Author Replies").to_owned()
                    };
                    rendered_blocks = rendered_blocks.child(
                        row()
                            .w_full()
                            .flex_wrap()
                            .gap(px(8.))
                            .mt(px(18.))
                            .mb(px(8.))
                            .pt(px(14.))
                            .border_t_1()
                            .border_color(rgb(p.line))
                            .child(title(13., p.ink).child(replies_heading))
                            .child(
                                type_size(11.5, p.hint)
                                    .child(self.t("按归档顺序展示", "Shown in archived order")),
                            ),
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
        let show_video_strip = start && should_show_video_status_strip(a);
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
            .when(show_video_strip, |e| e.child(self.video_status_strip(a)))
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
                    && !show_video_strip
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
                                    self.t("查看我的笔记", "View My Notes"),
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
                                            self.t("复制链接", "Copy Link"),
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
                                            self.t("重新获取公开文字", "Retry Public Text"),
                                            Act::Command("retry_public_post", json!({"rid":a.id})),
                                            true,
                                        ))
                                        .when(a.url.starts_with("https://x.com/"), |r| {
                                            r.child(self.button(
                                                "open-post",
                                                self.t("打开原帖", "Open Post"),
                                                Act::OpenPost,
                                                false,
                                            ))
                                        }),
                                )
                            })
                            .when(!self.d.sample && a.action == "refetch", |e| {
                                e.child(row().mt(px(7.)).child(self.button(
                                    "retry-resource",
                                    self.t("重新获取", "Refetch"),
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
                                        self.t("导入本地文件…", "Import File…"),
                                        Act::ImportSource(a.url.clone()),
                                        false,
                                    )))
                                },
                            )
                            .when(a.action == "login" && a.transcription.is_none(), |e| {
                                e.child(type_size(12., p.muted).child(self.t(
                                    "此平台需要登录态或导入本地文件后才能读取。",
                                    "Sign in via browser or import a local file to read this source.",
                                )))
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
                            _ => title(13., p.muted).child(self.t("原文", "Original")),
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
                                        self.t("重新整理", "Refresh Summary")
                                    } else {
                                        self.t("生成摘要", "Summarize")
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
                            let repair_label = match self.d.locale {
                                UiLocale::ZhCn => {
                                    format!("补齐缺失配图（{} 张）", a.repairable_images)
                                }
                                UiLocale::EnUs => {
                                    format!("Repair Images ({})", a.repairable_images)
                                }
                            };
                            e.child(self.button(
                                "repair-images",
                                repair_label,
                                Act::Command(
                                    "repair_images",
                                    json!({"rid": a.id, "capture": a.capture}),
                                ),
                                false,
                            ))
                        })
                        .child(self.button(
                            "write-note",
                            self.t("写笔记", "Add Note"),
                            Act::NoteAt(None),
                            false,
                        )),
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
                                        self.t("查看", "Open"),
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
                let comments_heading = match self.d.locale {
                    UiLocale::ZhCn => format!("可见评论 · {} 条", a.comments.len()),
                    UiLocale::EnUs => format!("Visible Comments · {}", a.comments.len()),
                };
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
                                .child(title(13., p.ink).flex_shrink_0().child(comments_heading))
                                .child(type_size(11.5, p.hint).child(self.t(
                                    "收藏时已展开，独立于作者正文与 AI 摘要",
                                    "Captured at clip time; separate from body text and AI summary",
                                ))),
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
                                                    self.t("用户", "User").to_owned()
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
                let unplaced_label = if self.d.unplaced {
                    self.t("收起图片", "Hide Images").to_owned()
                } else {
                    match self.d.locale {
                        UiLocale::ZhCn => format!("未定位图片 · {count} 张"),
                        UiLocale::EnUs => format!("Unplaced Images · {count}"),
                    }
                };
                e.child(
                    col()
                        .mt(px(13.))
                        .gap(px(9.))
                        .child(row().child(self.button(
                            "unplaced",
                            unplaced_label,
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
                    self.t("接着读", "Continue Reading"),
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
        responsive_player_height, should_show_video_status_strip, time_jump_url,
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
            clean_x_block_text(
                "Quoted post https://x.com/gridlab/status/920002\nBody text",
                Some("quote")
            ),
            "Body text"
        );
        assert_eq!(
            clean_x_block_text(
                "Author reply 1 https://x.com/u/status/1\nFollow-up",
                Some("reply")
            ),
            "Follow-up"
        );
        assert_eq!(
            clean_x_block_text("引用帖 https://x.com/gridlab/status/920002", Some("main")),
            "引用帖 https://x.com/gridlab/status/920002"
        );
    }

    #[test]
    fn responsive_player_height_tracks_16_by_9_across_split_and_wide_panes() {
        assert_eq!(responsive_player_height(452.), 183.);
        assert_eq!(responsive_player_height(850.), 382.);
        assert_eq!(responsive_player_height(320.), 156.);
    }

    #[test]
    fn video_jump_action_allows_inline_embed_even_without_external_supports_time() {
        let mut a: Article = serde_json::from_value(serde_json::json!({
            "id": "v1",
            "title": "Embed Video",
            "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "platform": "youtube",
            "capture": "c1",
            "read": false,
            "pinned": false,
            "status": "ready",
            "action": "",
            "message": "",
            "label": "Saved",
            "readable": true,
            "overview": "",
            "points": [],
            "summary": [],
            "summary_clipped": false,
            "docs": [],
            "next": null,
            "total": 0,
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
        }))
        .unwrap();
        a.playback = Some(Playback {
            provider: "youtube".into(),
            video_id: "dQw4w9WgXcQ".into(),
            part: None,
            watch_url: "https://www.youtube.com/watch?v=dQw4w9WgXcQ".into(),
            supports_time: false,
            poster: None,
            embed_url: None,
            time_param: None,
        });
        let act = super::video_jump_action(&a, 65_000, false, &[], &[]);
        assert!(matches!(act, Some(super::Act::PlayInline(Some(65)))));
        assert!(super::video_jump_action(&a, 65_000, true, &[], &[]).is_none());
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

    #[cfg(feature = "ui-test")]
    #[::core::prelude::v1::test]
    fn english_inline_markdown_and_split_reader_pass_layout_audit() {
        use crate::desk::*;
        use crate::i18n::UiLocale;
        use crate::protocol::*;
        use crate::ui::{assert_layout_clean, clear_audit};
        use gpui::*;
        use gpui_platform_apple::AppleTextSystem;
        use std::sync::Arc;

        for &(w, h) in &[(980., 680.), (1190., 800.)] {
            let mut app = HeadlessAppContext::new(Arc::new(AppleTextSystem::new()));
            app.update(crate::initialize);
            let win = app
                .open_window(size(px(w), px(h)), move |window, cx| {
                    let desk = cx.new(|cx| {
                        let mut d = Desk::new_detached(window, cx);
                        d.connected = true;
                        d.locale = UiLocale::EnUs;
                        d.nav.ui_language = UiLocale::EnUs;
                        d.nav.total = 4;
                        d.nav.unread = 2;
                        d.nav.pinned = 1;
                        d.nav.active_tasks_count = 1;
                        d.nav.sources = vec![
                            Link {
                                id: "youtube".into(),
                                title: "YouTube".into(),
                                count: 1,
                            },
                            Link {
                                id: "github".into(),
                                title: "GitHub".into(),
                                count: 1,
                            },
                        ];
                        let article: Article = serde_json::from_value(serde_json::json!({
                            "id": "r-md",
                            "title": "Understanding Distributed Consensus Algorithms in Production",
                            "url": "https://example.com/consensus",
                            "platform": "web",
                            "source_kind": "web",
                            "source_label": "Engineering Blog",
                            "capture": "c1",
                            "read": false,
                            "pinned": true,
                            "status": "ready",
                            "action": "",
                            "message": "",
                            "label": "Saved",
                            "readable": true,
                            "translation": {"state": "ready", "title": "Distributed Consensus"},
                            "overview": "Concise overview of consensus safety and liveness guarantees.",
                            "points": [],
                            "summary": [],
                            "summary_clipped": false,
                            "docs": [
                                {"id": "d1", "kind": "paragraph", "text": "Read **Raft** and *Paxos* with `quorum` semantics at [Docs](https://example.com/raft).", "pos": 0, "ms": null, "translated": "阅读 **Raft** 与 *Paxos*。"},
                                {"id": "d2", "kind": "paragraph", "text": "Plain follow-up paragraph verifying natural vertical spacing rhythm.", "pos": 1, "ms": null, "translated": null}
                            ],
                            "next": null,
                            "total": 2,
                            "focus": null,
                            "version_note": null,
                            "bookmark": null,
                            "versions": [],
                            "images": [],
                            "unplaced": [],
                            "topics": [],
                            "tags": ["distributed-systems"],
                            "notes": [],
                            "threads": [],
                            "chat": null
                        }))
                        .unwrap();
                        d.route = Route::home();
                        d.page = Page::Shelf(Listing {
                            items: vec![],
                            total: 0,
                            page: 1,
                            pages: 1,
                            actions: vec![],
                            counts: ActivityCounts::default(),
                        });
                        d.split_article = SplitDetail::Ready(Box::new(article));
                        d
                    });
                    cx.new(|cx| gpui_component::Root::new(desk, window, cx))
                })
                .expect("open window");
            app.update_window(win.into(), |_, window, cx| {
                clear_audit();
                window.refresh();
                window.draw(cx).clear(cx);
                assert_layout_clean(window.viewport_size())
                    .unwrap_or_else(|e| panic!("EN split reader {w}x{h}: {e}"));
            })
            .expect("draw EN split reader");
        }
    }
}
