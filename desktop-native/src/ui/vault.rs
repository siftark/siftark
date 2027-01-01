//! Explicit local archive view. No background polling or automatic navigation.
use super::*;

impl Ui<'_, '_> {
    pub(super) fn vault_content(
        &self,
        page: &VaultPage,
        target: Option<&Target>,
        kind: &str,
        inline: bool,
    ) -> Div {
        let p = self.p;
        let tabs: &[(&str, &str)] = if target.is_some() {
            &[
                ("thread", "作者回复"),
                ("images", "配图"),
                ("transcript", "逐字稿"),
                ("storyboard", "分镜"),
                ("repos", "仓库"),
                ("dossiers", "外链"),
            ]
        } else {
            &[
                ("status", "全部状态"),
                ("new", "待归档"),
                ("repair", "待修复"),
                ("plan", "预览回填"),
            ]
        };
        let body = if kind == "storyboard" {
            let mut grid = col().w_full().gap(px(12.));
            let (summaries, frames): (Vec<_>, Vec<_>) = page
                .items
                .iter()
                .enumerate()
                .partition(|(_, item)| item.figure.is_none());
            for (i, summary) in summaries {
                grid = grid.child(
                    self.vault_card(i, summary, kind)
                        .audit_landmark("vault-card"),
                );
            }
            let mut iter = frames.into_iter();
            while let Some((i, first)) = iter.next() {
                if self.compact || inline {
                    grid = grid.child(self.vault_card(i, first, kind).audit_landmark("vault-card"));
                } else if let Some((j, second)) = iter.next() {
                    grid = grid.child(
                        row()
                            .w_full()
                            .items_stretch()
                            .gap(px(12.))
                            .child(fill().child(
                                self.vault_card(i, first, kind).audit_landmark("vault-card"),
                            ))
                            .child(
                                fill().child(
                                    self.vault_card(j, second, kind)
                                        .audit_landmark("vault-card"),
                                ),
                            ),
                    );
                } else {
                    grid = grid.child(self.vault_card(i, first, kind).audit_landmark("vault-card"));
                }
            }
            grid
        } else {
            col().w_full().gap(px(10.)).children(
                page.items
                    .iter()
                    .enumerate()
                    .map(|(i, item)| self.vault_card(i, item, kind)),
            )
        };
        col()
            .w_full()
            .child(
                row()
                    .w_full()
                    .flex_wrap()
                    .mb(px(14.))
                    .gap(px(9.))
                    .child(
                        title(if inline { 18. } else { 24. }, p.text)
                            .flex_1()
                            .min_w_0()
                            .truncate()
                            .child(page.heading.clone()),
                    )
                    .when_some(page.copy.as_ref(), |r, s| {
                        r.child(
                            self.button(
                                "copy-vault",
                                if kind == "plan" {
                                    "复制计划"
                                } else {
                                    "复制 JSON 清单"
                                },
                                Act::Copy(s.clone()),
                                false,
                            )
                            .audit_landmark("copy-vault"),
                        )
                    })
                    .when(page.workbench.is_some(), |r| {
                        r.child(
                            self.button("open-vault", "前往 X 工作台", Act::OpenVault, false)
                                .audit_landmark("open-vault"),
                        )
                    })
                    .audit_landmark("vault-header"),
            )
            .child(
                row()
                    .flex_wrap()
                    .gap(px(6.))
                    .children(tabs.iter().enumerate().map(|(i, (key, name))| {
                        let act = if inline {
                            Act::SplitTab(SplitTab::Vault((*key).into()))
                        } else {
                            Act::Go(Route::Vault(target.cloned(), (*key).into(), None, None))
                        };
                        self.button(("vault-tab", i), *name, act, kind == *key)
                    })),
            )
            .child(
                type_size(13., p.muted)
                    .my(px(14.))
                    .line_height(px(21.))
                    .child(page.detail.clone()),
            )
            .child(body)
            .when_some(page.next.as_ref(), |e, cursor| {
                let next_act = if inline {
                    Act::SplitVaultNext(cursor.clone())
                } else {
                    Act::Go(Route::Vault(
                        target.cloned(),
                        kind.to_owned(),
                        Some(cursor.clone()),
                        None,
                    ))
                };
                e.child(row().mt(px(12.)).child(self.button(
                    "vault-next",
                    "下一页",
                    next_act,
                    false,
                )))
            })
    }
    fn vault_card(&self, i: usize, item: &VaultRow, kind: &str) -> AnyElement {
        let p = self.p;
        let is_repo = kind == "repos" || item.kind == "repos";
        let (gh_fg, gh_bg) = self.source_palette("github");
        let card = col()
            .w_full()
            .gap(px(8.))
            .p(px(14.))
            .rounded(px(12.))
            .bg(rgb(p.paper))
            .border_1()
            .border_color(rgb(p.line))
            .child(
                row()
                    .w_full()
                    .gap(px(8.))
                    .when(is_repo, |r| {
                        r.child(
                            row()
                                .size(px(22.))
                                .rounded(px(6.))
                                .justify_center()
                                .bg(rgb(gh_bg))
                                .child(self.brand_glyph("github", 13., gh_fg)),
                        )
                    })
                    .child(
                        title(
                            13.5,
                            if item.target.is_some() {
                                p.text
                            } else {
                                p.accent
                            },
                        )
                        .flex_1()
                        .truncate()
                        .child(item.title.clone()),
                    )
                    .when_some(item.meta.as_ref(), |r, meta| {
                        r.child(
                            div()
                                .px(px(6.))
                                .py(px(1.5))
                                .rounded(px(5.))
                                .bg(rgb(p.soft))
                                .text_size(px(11.))
                                .font_weight(FontWeight::MEDIUM)
                                .text_color(rgb(p.muted))
                                .flex_shrink_0()
                                .child(meta.clone()),
                        )
                    }),
            )
            .when(!item.detail.is_empty(), |e| {
                e.child(
                    type_size(
                        if item.target.is_some() { 13. } else { 14. },
                        if item.target.is_some() {
                            p.muted
                        } else {
                            p.text
                        },
                    )
                    .line_height(px(22.))
                    .child(item.detail.clone()),
                )
            })
            .when(!item.tags.is_empty(), |e| {
                e.child(
                    row().flex_wrap().gap(px(5.)).children(
                        item.tags
                            .iter()
                            .map(|tag| self.pill(tag.clone(), p.ink, p.soft)),
                    ),
                )
            })
            .when_some(item.figure.as_ref(), |e, f| {
                if kind == "storyboard" {
                    let fig = if let Some(path) = &f.path {
                        press(("vault-image", i), Act::Preview(Some(f.clone())), self.cx)
                            .flex()
                            .justify_center()
                            .w_full()
                            .h(px(156.))
                            .rounded(px(8.))
                            .overflow_hidden()
                            .bg(rgb(p.media_bg))
                            .hover(|s| s.opacity(0.92))
                            .child(
                                img(std::path::PathBuf::from(path))
                                    .max_w_full()
                                    .h(px(156.))
                                    .rounded(px(8.))
                                    .object_fit(ObjectFit::Contain)
                                    .with_fallback(move || div().into_any_element()),
                            )
                            .into_any_element()
                    } else {
                        self.figure("vault-image", i, f).into_any_element()
                    };
                    e.child(
                        col()
                            .w_full()
                            .gap(px(6.))
                            .child(fig)
                            .when(!f.caption.is_empty(), |c| {
                                c.child(type_size(12.5, p.muted).child(f.caption.clone()))
                            }),
                    )
                } else {
                    e.child(self.figure("vault-image", i, f))
                }
            })
            .when_some(item.link.as_ref(), |e, url| {
                e.child(row().child(self.button(
                    ("vault-copy", i),
                    "复制链接",
                    Act::Copy(url.clone()),
                    false,
                )))
            });
        if let Some(t) = &item.target {
            press(
                ("vault-row", i),
                Act::Go(Route::Read(t.clone(), None)),
                self.cx,
            )
            .w_full()
            .rounded(px(12.))
            .hover(move |s| s.opacity(0.92))
            .child(card)
            .into_any_element()
        } else {
            card.into_any_element()
        }
    }
    pub(super) fn vault(&self, page: &VaultPage) -> Div {
        let Route::Vault(target, kind, _, _) = &self.d.route else {
            unreachable!()
        };
        self.column()
            .max_w(px(920.))
            .child(self.vault_content(page, target.as_ref(), kind, false))
    }
}
