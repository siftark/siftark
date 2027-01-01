//! Optional tools keep the current article visible.
use super::*;

impl Ui<'_, '_> {
    pub(super) fn panel(&self, kind: Panel) -> Div {
        let p = self.p;
        let article = self.d.active_article();
        let heading = match kind {
            Panel::Notes => "笔记与批注",
            Panel::Topics => "专题",
            Panel::Versions => "历史版本",
            Panel::Details => "标题与标签",
            Panel::Export => "导出资料",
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
            .w(px(285.))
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
                    .child(self.icon("close-panel", "x", "关闭侧面板", Act::ClosePanel)),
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
            .child(title(13., p.ink).child("收藏标题"))
            .child(
                Input::new(&d.title_input)
                    .aria_label("收藏标题")
                    .disabled(d.busy()),
            )
            .child(type_size(12., p.muted).child("清空后保存会恢复来源标题。"))
            .child(row().justify_end().child(self.button(
                "rename",
                "保存标题",
                Act::Metadata("title"),
                true,
            )))
            .child(title(13., p.ink).mt(px(14.)).child("标签"))
            .child(
                row()
                    .w_full()
                    .min_w_0()
                    .gap(px(7.))
                    .flex_wrap()
                    .children(a.tags.iter().enumerate().map(|(i, tag)| {
                        row()
                            .max_w_full()
                            .min_w_0()
                            .gap(px(3.))
                            .px(px(7.))
                            .py(px(2.))
                            .rounded(px(5.))
                            .bg(rgb(p.soft))
                            .child(
                                type_size(11.5, p.ink)
                                    .min_w_0()
                                    .truncate()
                                    .child(tag.clone()),
                            )
                            .child(
                                self.small_icon(
                                    ("remove-tag", i),
                                    "x",
                                    "移除标签",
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
                                .aria_label("新标签")
                                .appearance(false)
                                .disabled(d.busy()),
                        ),
                    )
                    .child(self.icon("tag-add", "plus", "添加标签", Act::Metadata("tag"))),
            )
            .child(
                row()
                    .mt(px(14.))
                    .pt(px(12.))
                    .border_t_1()
                    .border_color(rgb(p.line))
                    .justify_between()
                    .child(type_size(12., p.muted).child("移出收藏后仍可恢复。"))
                    .child(self.button(
                        "remove-resource",
                        "移出收藏",
                        Act::RemoveResource(a.id.clone()),
                        false,
                    )),
            )
            .when(!d.removed_resources.is_empty(), |e| {
                e.child(
                    col()
                        .gap(px(6.))
                        .mt(px(6.))
                        .child(type_size(12., p.hint).child("最近移出（可恢复）"))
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
                                        "恢复",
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
                .unwrap_or_else(|| "当前版本".into()),
            Some(ExportTarget::Topic(tid)) => self
                .d
                .nav
                .topics
                .iter()
                .find(|t| &t.id == tid)
                .map(|t| t.title.clone())
                .unwrap_or_else(|| "所选专题".into()),
            None => self.title_text(),
        };
        col().gap(px(13.)).flex_shrink_0()
            .child(title(15.,p.ink).truncate().child(heading))
            .child(type_size(13.,p.muted).child(if single{"只导出正在阅读的版本。"}else{"导出本专题的全部收藏，最多 200 条。"}))
            .child(type_size(13.,p.muted).line_height(px(22.)).child("把原文、引用和笔记保存到本机资料库的 exports 文件夹。包含 Markdown 与 JSON 两种格式，附件只记录说明和校验值。"))
            .child(row().child(self.button("confirm-export",if self.d.busy(){"导出中…"}else{"保存到本机"},Act::Export,true)))
            .when(self.d.exported.is_some(),|el|el.child(row().child(self.button("export-folder","在访达中显示",Act::Reveal,false))))
    }

    fn topics_panel(&self, article: Option<&Article>) -> Div {
        let p = self.p;
        let add = if article.is_some() {
            "创建专题并加入本篇"
        } else {
            "创建专题"
        };
        let tip = if article.is_some() {
            "选择要加入的专题。新建专题会同时加入此篇。"
        } else {
            "选择已有专题，或在上方新建一个。"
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
                                .aria_label("专题名称")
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
                        .child(Input::new(&self.d.topic_rename_input).aria_label("新专题名"))
                        .child(
                            row()
                                .justify_end()
                                .gap(px(6.))
                                .child(self.button(
                                    ("cancel-rename-topic", i),
                                    "取消",
                                    Act::CancelRenameTopic,
                                    false,
                                ))
                                .child(self.button(
                                    ("save-rename-topic", i),
                                    "保存",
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
                        "重命名专题",
                        Act::StartRenameTopic(t.id.clone(), t.title.clone()),
                    ))
                    .child(self.small_icon(
                        ("delete-topic", i),
                        "x",
                        "删除专题",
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
                        .aria_label("笔记内容")
                        .h(px(118.))
                        .disabled(d.busy()),
                )
                .child(row().justify_end().child(self.button(
                    "save-note",
                    if d.note_at.is_some() {
                        "保存批注"
                    } else {
                        "保存笔记"
                    },
                    Act::SaveNote,
                    true,
                )))
            })
            .when(notes.is_empty(), |e| {
                e.child(type_size(13., p.hint).child("保存后可从这里返回原文。"))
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
                                    "返回批注段落",
                                    Act::Locate(a.target(Some(id))),
                                ))
                            })
                            .child(self.small_icon(
                                ("edit-note", i),
                                "pencil",
                                "编辑笔记",
                                Act::StartEditNote(n.id.clone(), n.body.clone()),
                            ))
                            .child(self.small_icon(
                                ("delete-note", i),
                                "x",
                                "删除笔记",
                                Act::DeleteNote(n.id.clone()),
                            )),
                    )
                    .when(editing, |e| {
                        e.child(
                            Textarea::new(&d.note_edit)
                                .aria_label("编辑笔记")
                                .h(px(96.))
                                .disabled(d.busy()),
                        )
                        .child(
                            row()
                                .justify_end()
                                .gap(px(6.))
                                .child(self.button(
                                    ("cancel-edit-note", i),
                                    "取消",
                                    Act::CancelEditNote,
                                    false,
                                ))
                                .child(self.button(
                                    ("save-edit-note", i),
                                    "保存",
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
                e.child(type_size(13., p.muted).child("尚未保存任何版本。"))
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
