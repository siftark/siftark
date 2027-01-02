//! Optional tools keep the current article visible.
use super::*;
use std::cell::RefCell;

#[derive(Clone, Debug, PartialEq, Eq)]
enum ArmedDelete {
    Topic(String),
    Note(String),
}

thread_local! {
    static ARMED_DELETE: RefCell<Option<ArmedDelete>> = const { RefCell::new(None) };
}

pub(super) fn clear_armed_delete() -> bool {
    ARMED_DELETE.with(|cell| cell.borrow_mut().take().is_some())
}

pub(super) fn sync_armed_delete_for_panel(panel: Option<Panel>) {
    ARMED_DELETE.with(|cell| {
        let mut slot = cell.borrow_mut();
        let keep = matches!(
            (slot.as_ref(), panel),
            (Some(ArmedDelete::Topic(_)), Some(Panel::Topics))
                | (Some(ArmedDelete::Note(_)), Some(Panel::Notes))
        );
        if !keep {
            *slot = None;
        }
    });
}

fn is_armed(target: &ArmedDelete) -> bool {
    ARMED_DELETE.with(|cell| cell.borrow().as_ref() == Some(target))
}

fn arm_delete(target: ArmedDelete) {
    ARMED_DELETE.with(|cell| *cell.borrow_mut() = Some(target));
}

impl Ui<'_, '_> {
    pub(super) fn panel(&self, kind: Panel) -> Div {
        let p = self.p;
        let article = self.d.active_article();
        let heading = match kind {
            Panel::Notes => self.t("笔记与批注", "Notes"),
            Panel::Topics => self.t("专题", "Topics"),
            Panel::Versions => self.t("历史版本", "Versions"),
            Panel::Details => self.t("标题与标签", "Title & Tags"),
            Panel::Export => self.t("导出资料", "Export"),
        };
        let content = match kind {
            Panel::Details => article.map(|a| self.details(a)),
            Panel::Export => Some(self.export_panel(matches!(
                self.d.export_target,
                Some(ExportTarget::Capture(_))
            ))),
            Panel::Topics => Some(self.topics_panel(article)),
            Panel::Notes => article.map(|a| self.notes_panel(a)),
            Panel::Versions => article.map(|a| self.versions_panel(a)),
        };
        col()
            .w(px(300.))
            .flex_shrink_0()
            .bg(rgb(p.paper))
            .border_l_1()
            .border_color(rgb(p.line))
            .child(
                row()
                    .h(px(52.))
                    .pl(px(17.))
                    .pr(px(10.))
                    .border_b_1()
                    .border_color(rgb(p.line))
                    .flex_shrink_0()
                    .child(title(14., p.text).child(heading))
                    .child(fill())
                    .child(self.icon(
                        "close-panel",
                        "x",
                        self.t("关闭侧面板", "Close panel"),
                        Act::ClosePanel,
                    )),
            )
            .child(
                col()
                    .id("panel-body")
                    .overflow_y_scroll()
                    .flex_1()
                    .min_h_0()
                    .px(px(15.))
                    .py(px(19.))
                    .children(content),
            )
    }

    fn details(&self, a: &Article) -> Div {
        let d = self.d;
        let p = self.p;
        col()
            .gap(px(13.))
            .flex_shrink_0()
            .child(title(13., p.ink).child(self.t("收藏标题", "Title")))
            .child(
                Input::new(&d.title_input)
                    .aria_label(self.t("收藏标题", "Title"))
                    .disabled(d.busy()),
            )
            .child(type_size(12., p.muted).child(self.t(
                "清空后保存会恢复来源标题。",
                "Clear and save to restore the original title.",
            )))
            .child(row().justify_end().child(self.button(
                "rename",
                self.t("保存标题", "Save Title"),
                Act::Metadata("title"),
                true,
            )))
            .child(title(13., p.ink).mt(px(14.)).child(self.t("标签", "Tags")))
            .child(
                row()
                    .w_full()
                    .min_w_0()
                    .gap(px(7.))
                    .flex_wrap()
                    .children(a.tags.iter().enumerate().map(|(i, tag)| {
                        let tag_for_filter = tag.clone();
                        let filter_tip = self.t("按此标签筛选收藏", "Filter library by this tag");
                        let tag_btn = div();
                        #[cfg(feature = "ui-test")]
                        let tag_btn =
                            crate::ui_test::register(tag_btn, ElementId::from(("filter-tag", i)));
                        let tag_btn = tag_btn
                            .id(("filter-tag", i))
                            .min_w_0()
                            .cursor_pointer()
                            .rounded(px(4.))
                            .px(px(2.))
                            .hover(move |s| s.text_color(rgb(p.accent)))
                            .tooltip(move |w, cx| Tooltip::new(filter_tip).build(w, cx))
                            .on_click(self.cx.listener(move |s, _: &ClickEvent, w, cx| {
                                cx.stop_propagation();
                                if !matches!(s.route, Route::Shelf(..)) {
                                    s.act(Act::Go(Route::home()), w, cx);
                                }
                                s.act(Act::SetShelfTag(Some(tag_for_filter.clone())), w, cx);
                            }))
                            .child(
                                type_size(11.5, p.ink)
                                    .min_w_0()
                                    .truncate()
                                    .child(tag.clone()),
                            );
                        row()
                            .max_w_full()
                            .min_w_0()
                            .gap(px(3.))
                            .px(px(7.))
                            .py(px(2.))
                            .rounded(px(5.))
                            .bg(rgb(p.soft))
                            .child(tag_btn)
                            .child(
                                self.small_icon(
                                    ("remove-tag", i),
                                    "x",
                                    self.t("移除标签", "Remove tag"),
                                    Act::RemoveTag(tag.clone()),
                                )
                                .flex_shrink_0(),
                            )
                            .audit_landmark("details-tag-pill")
                    }))
                    .audit_landmark("details-panel"),
            )
            .child(
                row()
                    .border_1()
                    .border_color(rgb(p.line))
                    .rounded(px(9.))
                    .px(px(6.))
                    .child(
                        fill().child(
                            Input::new(&d.tag_input)
                                .aria_label(self.t("新标签", "New tag"))
                                .appearance(false)
                                .disabled(d.busy()),
                        ),
                    )
                    .child(self.icon(
                        "tag-add",
                        "plus",
                        self.t("添加标签", "Add tag"),
                        Act::Metadata("tag"),
                    )),
            )
            .child(
                row()
                    .mt(px(14.))
                    .pt(px(12.))
                    .gap(px(8.))
                    .flex_wrap()
                    .border_t_1()
                    .border_color(rgb(p.line))
                    .justify_between()
                    .child(type_size(12., p.muted).child(self.t(
                        "移出收藏后仍可恢复。",
                        "Removed clips can still be restored.",
                    )))
                    .child(self.button(
                        "remove-resource",
                        self.t("移出收藏", "Remove Clip"),
                        Act::RemoveResource(a.id.clone()),
                        false,
                    )),
            )
            .when(!d.removed_resources.is_empty(), |e| {
                e.child(
                    col()
                        .gap(px(6.))
                        .mt(px(6.))
                        .child(
                            type_size(12., p.hint).child(
                                self.t("最近移出（可恢复）", "Recently Removed (Restorable)"),
                            ),
                        )
                        .children(d.removed_resources.iter().rev().enumerate().map(
                            |(i, (rid, label))| {
                                row()
                                    .gap(px(6.))
                                    .child(
                                        type_size(12., p.muted)
                                            .flex_1()
                                            .truncate()
                                            .child(label.clone()),
                                    )
                                    .child(self.button(
                                        ("restore-resource", i),
                                        self.t("恢复", "Restore"),
                                        Act::RestoreResource(rid.clone()),
                                        false,
                                    ))
                            },
                        )),
                )
            })
    }

    fn export_panel(&self, single: bool) -> Div {
        let p = self.p;
        let heading = match &self.d.export_target {
            Some(ExportTarget::Capture(cid)) => self
                .d
                .active_article()
                .filter(|a| a.capture.as_deref() == Some(cid.as_str()))
                .map(|a| a.title.clone())
                .unwrap_or_else(|| self.t("当前版本", "Current Version").into()),
            Some(ExportTarget::Topic(tid)) => self
                .d
                .nav
                .topics
                .iter()
                .find(|t| &t.id == tid)
                .map(|t| t.title.clone())
                .unwrap_or_else(|| self.t("所选专题", "Selected Topic").into()),
            None => self.title_text(),
        };
        col()
            .gap(px(13.))
            .flex_shrink_0()
            .child(title(15., p.ink).truncate().child(heading))
            .child(type_size(13., p.muted).child(if single {
                self.t(
                    "只导出正在阅读的版本。",
                    "Exports only the version currently open.",
                )
            } else {
                self.t(
                    "导出本专题的全部收藏，最多 200 条。",
                    "Exports all clips in this topic (up to 200).",
                )
            }))
            .child(type_size(13., p.muted).line_height(px(22.)).child(self.t(
                "把原文、引用和笔记保存到本机资料库的 exports 文件夹。包含 Markdown 与 JSON 两种格式，附件只记录说明和校验值。",
                "Saves full text, quotes, and notes to your library's local exports folder in Markdown and JSON. Attachments include metadata and checksums.",
            )))
            .child(row().child(self.button(
                "confirm-export",
                if self.d.busy() {
                    self.t("导出中…", "Exporting…")
                } else {
                    self.t("保存到本机", "Save Locally")
                },
                Act::Export,
                true,
            )))
            .when(self.d.exported.is_some(), |el| {
                el.child(row().child(self.button(
                    "export-folder",
                    self.t("在访达中显示", "Show in Finder"),
                    Act::Reveal,
                    false,
                )))
            })
    }

    fn delete_guard(
        &self,
        arm_id: (&'static str, usize),
        confirm_id: (&'static str, usize),
        cancel_id: (&'static str, usize),
        tooltip_label: &'static str,
        target: ArmedDelete,
        confirm_act: Act,
    ) -> AnyElement {
        let p = self.p;
        if is_armed(&target) {
            let confirm_btn = div();
            #[cfg(feature = "ui-test")]
            let confirm_btn = crate::ui_test::register(confirm_btn, ElementId::from(confirm_id));
            let confirm_btn = confirm_btn
                .id(confirm_id)
                .flex()
                .items_center()
                .flex_shrink_0()
                .cursor_pointer()
                .h(px(22.))
                .px(px(7.))
                .rounded(px(6.))
                .bg(rgb(p.error))
                .text_size(px(11.))
                .font_weight(FontWeight::MEDIUM)
                .text_color(rgb(0xffffff))
                .hover(|s| s.opacity(0.88))
                .on_mouse_down(MouseButton::Left, |_, _, cx| cx.stop_propagation())
                .on_click(self.cx.listener(move |s, _: &ClickEvent, w, cx| {
                    cx.stop_propagation();
                    clear_armed_delete();
                    s.act(confirm_act.clone(), w, cx);
                }))
                .child(self.t("确认删除？", "Confirm?"));
            let cancel_tip = self.t("取消", "Cancel");
            let cancel_btn = div()
                .id(cancel_id)
                .size(px(22.))
                .rounded(px(6.))
                .flex()
                .items_center()
                .justify_center()
                .flex_shrink_0()
                .cursor_pointer()
                .hover(move |s| s.bg(rgb(p.hover)))
                .tooltip(move |w, cx| Tooltip::new(cancel_tip).build(w, cx))
                .on_mouse_down(MouseButton::Left, |_, _, cx| cx.stop_propagation())
                .on_click(self.cx.listener(|_, _: &ClickEvent, _, cx| {
                    cx.stop_propagation();
                    if clear_armed_delete() {
                        cx.notify();
                    }
                }))
                .child(glyph("x", 12.5, p.muted));
            return row()
                .gap(px(3.))
                .flex_shrink_0()
                .child(confirm_btn)
                .child(cancel_btn)
                .into_any_element();
        }
        let arm_btn = div();
        #[cfg(feature = "ui-test")]
        let arm_btn = crate::ui_test::register(arm_btn, ElementId::from(arm_id));
        arm_btn
            .id(arm_id)
            .size(px(22.))
            .rounded(px(6.))
            .flex()
            .items_center()
            .justify_center()
            .flex_shrink_0()
            .cursor_pointer()
            .hover(move |s| s.bg(rgb(p.hover)))
            .tooltip(move |w, cx| Tooltip::new(tooltip_label).build(w, cx))
            .on_mouse_down(MouseButton::Left, |_, _, cx| cx.stop_propagation())
            .on_click(self.cx.listener(move |_, _: &ClickEvent, _, cx| {
                cx.stop_propagation();
                arm_delete(target.clone());
                cx.notify();
            }))
            .child(glyph("x", 13.5, p.ink))
            .into_any_element()
    }

    fn topics_panel(&self, article: Option<&Article>) -> Div {
        let p = self.p;
        let add = if article.is_some() {
            self.t("创建专题并加入本篇", "Create topic and add clip")
        } else {
            self.t("创建专题", "Create topic")
        };
        let tip = if article.is_some() {
            self.t(
                "选择要加入的专题。新建专题会同时加入此篇。",
                "Pick topics for this clip. Creating a new topic adds it automatically.",
            )
        } else {
            self.t(
                "选择已有专题，或在上方新建一个。",
                "Select an existing topic or create a new one above.",
            )
        };
        col()
            .gap(px(13.))
            .flex_shrink_0()
            .child(
                row()
                    .border_1()
                    .border_color(rgb(p.line))
                    .rounded(px(9.))
                    .px(px(6.))
                    .flex_shrink_0()
                    .child(
                        fill().child(
                            Input::new(&self.d.new_topic)
                                .aria_label(self.t("专题名称", "Topic name"))
                                .appearance(false)
                                .disabled(self.d.busy()),
                        ),
                    )
                    .child(self.icon("create", "plus", add, Act::AddTopic(None))),
            )
            .child(type_size(12.5, p.muted).child(tip))
            .children(self.d.nav.topics.iter().enumerate().map(|(i, t)| {
                let present = article.is_some_and(|a| a.topics.contains(&t.id));
                let renaming = self.d.renaming_topic_id.as_deref() == Some(t.id.as_str());
                if renaming {
                    return col()
                        .w_full()
                        .gap(px(6.))
                        .p(px(7.))
                        .rounded(px(8.))
                        .bg(rgb(p.soft))
                        .child(
                            Input::new(&self.d.topic_rename_input)
                                .aria_label(self.t("新专题名", "New topic name")),
                        )
                        .child(
                            row()
                                .justify_end()
                                .gap(px(6.))
                                .child(self.button(
                                    ("cancel-rename-topic", i),
                                    self.t("取消", "Cancel"),
                                    Act::CancelRenameTopic,
                                    false,
                                ))
                                .child(self.button(
                                    ("save-rename-topic", i),
                                    self.t("保存", "Save"),
                                    Act::SaveRenameTopic,
                                    true,
                                )),
                        )
                        .into_any_element();
                }
                let action = if let Some(a) = article {
                    if present {
                        Act::RemoveTopicMember(t.id.clone(), a.id.clone())
                    } else {
                        Act::AddTopic(Some(t.id.clone()))
                    }
                } else {
                    Act::Go(Route::Shelf(Filter::Topic(t.id.clone()), None, 1))
                };
                row()
                    .w_full()
                    .gap(px(4.))
                    .items_center()
                    .child(
                        press(("add-member", i), action, self.cx)
                            .flex_1()
                            .flex()
                            .items_center()
                            .gap(px(9.))
                            .p(px(7.))
                            .rounded(px(7.))
                            .hover(move |s| s.bg(rgb(p.soft)))
                            .child(glyph("folder", 16., p.muted))
                            .child(
                                type_size(14., p.ink)
                                    .truncate()
                                    .flex_1()
                                    .child(t.title.clone()),
                            )
                            .when(present, |e| e.child(glyph("check", 15., p.good))),
                    )
                    .child(self.small_icon(
                        ("rename-topic", i),
                        "pencil",
                        self.t("重命名专题", "Rename topic"),
                        Act::StartRenameTopic(t.id.clone(), t.title.clone()),
                    ))
                    .child(self.delete_guard(
                        ("delete-topic", i),
                        ("confirm-delete-topic", i),
                        ("cancel-delete-topic", i),
                        self.t("删除专题", "Delete topic"),
                        ArmedDelete::Topic(t.id.clone()),
                        Act::DeleteTopic(t.id.clone()),
                    ))
                    .into_any_element()
            }))
    }

    fn notes_panel(&self, a: &Article) -> Div {
        let d = self.d;
        let p = self.p;
        let quote = d
            .note_at
            .as_ref()
            .and_then(|id| a.docs.iter().find(|b| &b.id == id));
        let mut notes: Vec<_> = a.notes.iter().collect();
        if let Some(id) = &d.hit_note {
            notes.sort_by_key(|note| &note.id != id);
        }
        col()
            .gap(px(13.))
            .flex_shrink_0()
            .when(a.capture.is_some(), |el| {
                el.when_some(quote, |el, b| {
                    el.child(type_size(12.5, p.muted).line_clamp(3).child(b.text.clone()))
                })
                .child(
                    Textarea::new(&d.note)
                        .aria_label(self.t("笔记内容", "Note content"))
                        .h(px(118.))
                        .disabled(d.busy()),
                )
                .child(row().justify_end().child(self.button(
                    "save-note",
                    if d.note_at.is_some() {
                        self.t("保存批注", "Save Annotation")
                    } else {
                        self.t("保存笔记", "Save Note")
                    },
                    Act::SaveNote,
                    true,
                )))
            })
            .when(notes.is_empty(), |e| {
                e.child(type_size(13., p.hint).child(self.t(
                    "保存后可从这里返回原文。",
                    "Saved notes jump back to their passage.",
                )))
            })
            .children(notes.into_iter().enumerate().map(|(i, n)| {
                let focus = d.hit_note.as_ref() == Some(&n.id);
                let editing = d.editing_note_id.as_deref() == Some(n.id.as_str());
                col()
                    .gap(px(7.))
                    .pt(px(10.))
                    .border_t_1()
                    .border_color(rgb(p.line))
                    .when(focus, |e| e.bg(rgb(p.quote)).rounded(px(8.)).p(px(9.)))
                    .child(
                        row()
                            .gap(px(4.))
                            .child(type_size(12., p.muted).child(n.date.clone()))
                            .child(fill())
                            .when_some(n.doc.clone(), |e, id| {
                                e.child(self.small_icon(
                                    ("note-source", i),
                                    "arrow-up-right",
                                    self.t("返回批注段落", "Jump to annotated passage"),
                                    Act::Locate(a.target(Some(id))),
                                ))
                            })
                            .child(self.small_icon(
                                ("edit-note", i),
                                "pencil",
                                self.t("编辑笔记", "Edit note"),
                                Act::StartEditNote(n.id.clone(), n.body.clone()),
                            ))
                            .child(self.delete_guard(
                                ("delete-note", i),
                                ("confirm-delete-note", i),
                                ("cancel-delete-note", i),
                                self.t("删除笔记", "Delete note"),
                                ArmedDelete::Note(n.id.clone()),
                                Act::DeleteNote(n.id.clone()),
                            )),
                    )
                    .when(editing, |e| {
                        e.child(
                            Textarea::new(&d.note_edit)
                                .aria_label(self.t("编辑笔记", "Edit note"))
                                .h(px(96.))
                                .disabled(d.busy()),
                        )
                        .child(
                            row()
                                .justify_end()
                                .gap(px(6.))
                                .child(self.button(
                                    ("cancel-edit-note", i),
                                    self.t("取消", "Cancel"),
                                    Act::CancelEditNote,
                                    false,
                                ))
                                .child(self.button(
                                    ("save-edit-note", i),
                                    self.t("保存", "Save"),
                                    Act::SaveEditNote,
                                    true,
                                )),
                        )
                    })
                    .when(!editing, |e| {
                        e.child(
                            type_size(14., p.ink)
                                .line_height(px(23.))
                                .child(n.body.clone()),
                        )
                    })
            }))
    }

    fn versions_panel(&self, a: &Article) -> Div {
        let p = self.p;
        col()
            .gap(px(7.))
            .flex_shrink_0()
            .when(a.versions.is_empty(), |e| {
                e.child(
                    type_size(13., p.muted)
                        .child(self.t("尚未保存任何版本。", "No versions captured yet.")),
                )
            })
            .children(a.versions.iter().enumerate().map(|(i, v)| {
                let active = Some(&v.id) == a.capture.as_ref();
                let target = Target {
                    id: a.id.clone(),
                    capture: Some(v.id.clone()),
                    doc: None,
                };
                press(("version", i), Act::Locate(target), self.cx)
                    .flex()
                    .items_center()
                    .gap(px(8.))
                    .p(px(9.))
                    .rounded(px(9.))
                    .when(active, |e| e.bg(rgb(p.soft)))
                    .hover(move |s| s.bg(rgb(p.hover)))
                    .child(glyph("clock", 16., p.muted))
                    .child(
                        type_size(13., p.ink).flex_1().min_w_0().truncate().child(
                            v.date
                                .chars()
                                .take(19)
                                .collect::<String>()
                                .replace('T', " "),
                        ),
                    )
                    .when(active, |e| e.child(glyph("check", 16., p.good)))
            }))
    }
}

#[cfg(test)]
mod tests {
    use super::{
        ArmedDelete, Panel, arm_delete, clear_armed_delete, is_armed, sync_armed_delete_for_panel,
    };

    #[::core::prelude::v1::test]
    fn delete_guard_arms_disarms_and_resets_on_panel_switch() {
        clear_armed_delete();
        let topic = ArmedDelete::Topic("t1".into());
        let note = ArmedDelete::Note("n1".into());

        assert!(!is_armed(&topic));
        arm_delete(topic.clone());
        assert!(is_armed(&topic));
        assert!(!is_armed(&note));

        // Staying on Topics keeps the armed topic confirmation.
        sync_armed_delete_for_panel(Some(Panel::Topics));
        assert!(is_armed(&topic));

        // Switching to Notes or closing the panel clears it.
        sync_armed_delete_for_panel(Some(Panel::Notes));
        assert!(!is_armed(&topic));

        arm_delete(note.clone());
        assert!(is_armed(&note));
        assert!(clear_armed_delete());
        assert!(!is_armed(&note));
        assert!(!clear_armed_delete());
    }
}
