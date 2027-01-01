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
                    .children(a.tags.iter().map(|tag| {
                        self.pill(tag.clone(), p.ink, p.soft)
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
    }

    fn export_panel(&self, single: bool) -> Div {
        let p = self.p;
        col().gap(px(13.)).flex_shrink_0()
            .child(title(15.,p.ink).child(self.title_text()))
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
                let action = if article.is_some() {
                    Act::AddTopic(Some(t.id.clone()))
                } else {
                    Act::Go(Route::Shelf(Filter::Topic(t.id.clone()), None, 1))
                };
                let body = row()
                    .w_full()
                    .gap(px(9.))
                    .p(px(7.))
                    .child(glyph("folder", 16., p.muted))
                    .child(
                        type_size(14., p.ink)
                            .truncate()
                            .flex_1()
                            .child(t.title.clone()),
                    )
                    .when(present, |e| e.child(glyph("check", 16., p.good)));
                if present {
                    body.into_any_element()
                } else {
                    press(("add-member", i), action, self.cx)
                        .child(body)
                        .rounded(px(7.))
                        .hover(move |s| s.bg(rgb(p.soft)))
                        .into_any_element()
                }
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
                col()
                    .gap(px(7.))
                    .pt(px(10.))
                    .border_t_1()
                    .border_color(rgb(p.line))
                    .when(focus, |e| e.bg(rgb(p.quote)).rounded(px(8.)).p(px(9.)))
                    .child(
                        row()
                            .gap(px(8.))
                            .child(type_size(12., p.muted).child(n.date.clone()))
                            .child(fill())
                            .when_some(n.doc.clone(), |e, id| {
                                e.child(self.icon(
                                    ("note-source", i),
                                    "arrow-up-right",
                                    "返回批注段落",
                                    Act::Locate(a.target(Some(id))),
                                ))
                            }),
                    )
                    .child(
                        type_size(14., p.ink)
                            .line_height(px(23.))
                            .child(n.body.clone()),
                    )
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
