use super::*;

impl Ui<'_, '_> {
    pub(super) fn capture(&self) -> Div {
        let d = self.d;
        let p = self.p;
        let field = || {
            row()
                .w_full()
                .rounded(px(11.))
                .border_1()
                .border_color(rgb(p.line))
                .gap(px(8.))
                .py(px(5.))
                .px(px(12.))
        };
        let hint = if let Some(file) = &d.file {
            if d.is_image(file) {
                "图片可单独保存，来源链接可以留空。视觉分析需单独授权。"
            } else {
                "本地文稿与音视频也可直接保存，来源链接可留空；补充链接便于去重与溯源。不会改动原文件，转写需单独授权。"
            }
        } else if d.sample {
            "体验库只登记网站入口，不会读取外部网页。也可以导入本地文件，体验搜索与批注。"
        } else {
            match d.intent {
                "site_entry" => "只保存入口和收藏理由。日后遇到值得细读的文章，可以单独收藏。",
                "report" => "保留报告正文和来源。文件直链仅登记，文件内容请通过本地导入保存。",
                _ => {
                    "保存这篇内容的正文和来源。文件直链只登记，视频优先使用字幕，转写与视觉分析需单独授权。"
                }
            }
        };
        self.column()
            .max_w(px(674.))
            .pt(px(41.))
            .gap(px(18.))
            .child(self.intake_head(false))
            .child(
                field().child(glyph("link", 17., p.muted)).child(
                    fill().child(
                        Input::new(&d.address)
                            .aria_label("来源链接")
                            .appearance(false)
                            .cleanable(true)
                            .disabled(d.busy()),
                    ),
                ),
            )
            .when(d.file.is_none() && !d.sample, |e| {
                e.child(
                    row().gap(px(9.)).children(
                        [
                            ("page", "这篇内容"),
                            ("site_entry", "网站入口"),
                            ("report", "报告"),
                        ]
                        .into_iter()
                        .map(|(k, name)| {
                            self.button(k, name, Act::Intent(k), false)
                                .when(d.intent == k, |e| {
                                    e.bg(rgb(p.soft))
                                        .border_color(rgb(p.muted))
                                        .text_color(rgb(p.text))
                                })
                        }),
                    ),
                )
            })
            .child(
                field().child(glyph("notebook-pen", 17., p.muted)).child(
                    fill().child(
                        Input::new(&d.purpose)
                            .aria_label("收藏理由")
                            .appearance(false)
                            .cleanable(true)
                            .disabled(d.busy()),
                    ),
                ),
            )
            .when_some(d.file.as_ref(), |e, file| {
                e.child(
                    row()
                        .gap(px(10.))
                        .rounded(px(10.))
                        .bg(rgb(p.soft))
                        .px(px(12.))
                        .py(px(8.))
                        .child(glyph("file", 16., p.muted))
                        .child(
                            type_size(14., p.ink).truncate().flex_1().child(
                                file.file_name()
                                    .unwrap_or_default()
                                    .to_string_lossy()
                                    .to_string(),
                            ),
                        )
                        .when(!d.busy(), |e| {
                            e.child(self.icon("clear", "x", "移除附件", Act::ClearFile))
                        }),
                )
            })
            .child(
                row()
                    .gap(px(10.))
                    .when(!d.busy(), |e| {
                        e.child(self.button(
                            "browse",
                            if d.file.is_some() {
                                "更换文件"
                            } else {
                                "导入文件…"
                            },
                            Act::Pick,
                            false,
                        ))
                    })
                    .child(fill())
                    .child(self.button(
                        "save",
                        if d.busy() {
                            "保存中…"
                        } else {
                            "保存到收藏"
                        },
                        Act::Capture,
                        true,
                    )),
            )
            .child(type_size(13., p.muted).line_height(px(22.)).child(hint))
            .when(d.file.is_none(), |e| {
                e.child(
                    row()
                        .w_full()
                        .gap(px(7.))
                        .child(glyph("file-up", 14., p.hint))
                        .child(
                            type_size(12.5, p.muted)
                                .flex_1()
                                .min_w_0()
                                .child("也可将 Markdown、HTML、图片或音视频文件拖到窗口中。"),
                        ),
                )
            })
    }
}
