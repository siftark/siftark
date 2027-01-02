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
                self.t(
                    "图片可单独保存，来源链接可以留空。视觉分析需单独授权。",
                    "Images can be saved on their own without a source URL. Visual analysis requires separate approval.",
                )
            } else {
                self.t(
                    "本地文稿与音视频也可直接保存，来源链接可留空；补充链接便于去重与溯源。不会改动原文件，转写需单独授权。",
                    "Local documents and media save directly with an optional source URL for deduplication. Original files are never modified; transcription requires separate approval.",
                )
            }
        } else if d.sample {
            self.t(
                "体验库只登记网站入口，不会读取外部网页。也可以导入本地文件，体验搜索与批注。",
                "Sample mode registers links without fetching external pages. You can also import local files to try search and notes.",
            )
        } else {
            match d.intent {
                "site_entry" => self.t(
                    "只保存入口和收藏理由。日后遇到值得细读的文章，可以单独收藏。",
                    "Saves only the site bookmark and your note. You can clip individual articles later.",
                ),
                "report" => self.t(
                    "保留报告正文和来源。文件直链仅登记，文件内容请通过本地导入保存。",
                    "Saves the report text and source. Direct file links are registered only; import local files to store their content.",
                ),
                _ => self.t(
                    "保存这篇内容的正文和来源。文件直链只登记，视频优先使用字幕，转写与视觉分析需单独授权。",
                    "Saves the full text and source. Direct file links are registered only; videos prefer captions, while transcription and visual analysis require separate approval.",
                ),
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
                            .aria_label(self.t("来源链接", "Source URL"))
                            .appearance(false)
                            .cleanable(true)
                            .disabled(d.busy()),
                    ),
                ),
            )
            .when(d.file.is_none() && !d.sample, |e| {
                e.child(
                    row().flex_wrap().gap(px(9.)).children(
                        [
                            ("page", self.t("这篇内容", "Article / Page")),
                            ("site_entry", self.t("网站入口", "Site Bookmark")),
                            ("report", self.t("报告", "Report")),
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
                            .aria_label(self.t("收藏理由", "Why save this?"))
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
                            e.child(self.icon(
                                "clear",
                                "x",
                                self.t("移除附件", "Remove file"),
                                Act::ClearFile,
                            ))
                        }),
                )
            })
            .child(
                row()
                    .w_full()
                    .flex_wrap()
                    .gap(px(10.))
                    .when(!d.busy(), |e| {
                        e.child(self.button(
                            "browse",
                            if d.file.is_some() {
                                self.t("更换文件", "Change File")
                            } else {
                                self.t("导入文件…", "Import File…")
                            },
                            Act::Pick,
                            false,
                        ))
                    })
                    .child(fill())
                    .child(self.button(
                        "save",
                        if d.busy() {
                            self.t("保存中…", "Saving…")
                        } else {
                            self.t("保存到收藏", "Save Clip")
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
                        .child(type_size(12.5, p.muted).flex_1().min_w_0().child(self.t(
                            "也可将 Markdown、HTML、图片或音视频文件拖到窗口中。",
                            "You can also drag Markdown, HTML, image, audio, or video files into this window.",
                        ))),
                )
            })
    }
}
