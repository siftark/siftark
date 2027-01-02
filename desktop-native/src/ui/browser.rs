//! The Native Messaging host writes without a window. GPUI only reads receipts and handles setup.
use super::*;
use crate::i18n::{self, UiLocale};

fn browser_item_type_label(locale: UiLocale, item: &BrowserItem) -> &'static str {
    if item.waiting {
        return i18n::t(locale, "待补正文", "Needs Text");
    }
    const ZH_VIDEO: &str = i18n::t(UiLocale::ZhCn, "视频", "Video");
    const ZH_WEB: &str = i18n::t(UiLocale::ZhCn, "网页正文", "Web Article");
    const ZH_SELECTION: &str = i18n::t(UiLocale::ZhCn, "选段", "Selection");
    const ZH_LINK: &str = i18n::t(UiLocale::ZhCn, "链接", "Link");
    const ZH_ONLY_LINK: &str = i18n::t(UiLocale::ZhCn, "仅链接", "Link Only");
    const ZH_FILE_LINK: &str = i18n::t(UiLocale::ZhCn, "文件链接", "File Link");
    const ZH_POST: &str = i18n::t(UiLocale::ZhCn, "帖子", "Post");
    const ZH_SAVED_POST: &str = i18n::t(UiLocale::ZhCn, "已收原帖", "Saved Post");
    const ZH_ARCHIVED: &str = i18n::t(UiLocale::ZhCn, "已补原件", "Archived");
    const ZH_MEDIA_POST: &str = i18n::t(UiLocale::ZhCn, "图文", "Post with Images");
    const ZH_SAVED_MEDIA_POST: &str = i18n::t(UiLocale::ZhCn, "已收图文", "Saved Images");
    const ZH_BODY: &str = i18n::t(UiLocale::ZhCn, "正文", "Body");
    const ZH_SAVED_BODY: &str = i18n::t(UiLocale::ZhCn, "已收正文", "Saved Body");

    match item.label.as_str() {
        ZH_VIDEO | "Video" => i18n::t(locale, "视频", "Video"),
        ZH_WEB | "Web Article" => i18n::t(locale, "网页正文", "Web Article"),
        ZH_SELECTION | "Selection" => i18n::t(locale, "选段", "Selection"),
        ZH_LINK | ZH_ONLY_LINK | ZH_FILE_LINK | "Link" | "File Link" => {
            i18n::t(locale, "链接", "Link")
        }
        ZH_POST | ZH_SAVED_POST | ZH_ARCHIVED | "Post" | "Archived" => {
            i18n::t(locale, "帖子", "Post")
        }
        ZH_MEDIA_POST | ZH_SAVED_MEDIA_POST | "Post with Images" => {
            i18n::t(locale, "图文", "Post with Images")
        }
        ZH_BODY | ZH_SAVED_BODY => match item.source_kind.as_str() {
            "video" | "youtube" => i18n::t(locale, "视频", "Video"),
            "x" => i18n::t(locale, "帖子", "Post"),
            _ => i18n::t(locale, "网页正文", "Web Article"),
        },
        _ if item.bookmark || item.source_kind == "x" => i18n::t(locale, "帖子", "Post"),
        _ if matches!(item.source_kind.as_str(), "video" | "youtube") => {
            i18n::t(locale, "视频", "Video")
        }
        _ => i18n::t(locale, "网页正文", "Web Article"),
    }
}

fn browser_client_name(inbox: &BrowserInbox) -> &str {
    inbox
        .clients
        .iter()
        .find(|c| c.id == inbox.client)
        .map(|c| c.name.as_str())
        .unwrap_or_else(|| {
            if inbox.client.is_empty() {
                "Chrome"
            } else {
                inbox.client.as_str()
            }
        })
}

impl Ui<'_, '_> {
    fn browser_avatar_badge(&self, item: &BrowserItem, size: f32) -> Div {
        let source_kind = if item.source_kind.is_empty() {
            if item.bookmark { "x" } else { "web" }
        } else {
            item.source_kind.as_str()
        };
        if let Some(arc_path) = item.avatar_arc() {
            let p = self.p;
            let (fg, bg) = self.source_palette(source_kind);
            let mono_text = monogram(source_kind);
            return div()
                .size(px(size))
                .rounded_full()
                .overflow_hidden()
                .flex_shrink_0()
                .bg(rgb(bg))
                .border_1()
                .border_color(rgb(p.line))
                .child(
                    img(arc_path)
                        .size(px(size))
                        .rounded_full()
                        .object_fit(ObjectFit::Cover)
                        .with_fallback(move || {
                            row()
                                .size(px(size))
                                .rounded_full()
                                .justify_center()
                                .bg(rgb(bg))
                                .child(
                                    div()
                                        .text_size(px((size * 0.44).round()))
                                        .font_weight(FontWeight::SEMIBOLD)
                                        .text_color(rgb(fg))
                                        .child(mono_text.clone()),
                                )
                                .into_any_element()
                        }),
                );
        }
        self.avatar_badge(None, None, source_kind, size)
    }

    fn connect_browser(&self, inbox: &BrowserInbox) -> Div {
        let p = self.p;
        let locale = self.d.locale;
        let state = inbox.state.as_str();
        let registered = state == "registered";
        let setup = inbox.bookmark_setup.as_deref();
        let Route::Browser(section, page, _) = self.d.route else {
            unreachable!()
        };
        let name = browser_client_name(inbox);
        let ext_url = match inbox.client.as_str() {
            "arc" => "arc://extensions",
            "brave" => "brave://extensions",
            "edge" => "edge://extensions",
            "vivaldi" => "vivaldi://extensions",
            _ => "chrome://extensions",
        };
        let guidance = match setup {
            Some("pending") => self.t(
                "3　首次加载扩展后即可一键收录网页正文与选段；如需自动收录书签，可刷新对应页面。",
                "3. Once loaded, click the extension to clip articles or selections; refresh your bookmarks page if using auto-sync.",
            ),
            Some("claimed") => self.t(
                "3　扩展正在应用书签设置。若长时间未完成，请打开纸燕扩展检查相关开关。",
                "3. Applying bookmark settings in the extension. Open the Siftark extension popup to check switches if this takes long.",
            ),
            Some("confirmed") => self.t(
                "首次加载时已完成配置。当前收录开关请在浏览器的纸燕扩展中查看。",
                "Initial setup is confirmed. Manage clipping toggles directly inside the browser extension.",
            ),
            Some("unavailable") => self.t(
                "3　无法读取安装记录。请在浏览器的纸燕扩展中检查相关开关。",
                "3. Could not read setup receipt. Check switches directly inside the Siftark extension.",
            ),
            _ => self.t(
                "3　在扩展图标中确认「本机已连接」，即可一键收录当前网页正文、选段或链接（书签自动收录需按需单独开启）。",
                "3. Verify “Local host connected” in the extension popup to clip articles, selections, or links in one click (X bookmark sync is opt-in).",
            ),
        };
        let heading = match locale {
            UiLocale::ZhCn => format!("从 {name} 收进纸燕"),
            UiLocale::EnUs => format!("Clip from {name} into Siftark"),
        };
        let mut panel = col()
            .w_full()
            .flex_shrink_0()
            .p(px(18.))
            .gap(px(10.))
            .border_1()
            .border_color(rgb(p.line))
            .rounded(px(14.))
            .child(
                row()
                    .w_full()
                    .flex_wrap()
                    .gap(px(9.))
                    .child(glyph("globe", 18., p.accent))
                    .child(title(15., p.text).min_w_0().truncate().child(heading))
                    .child(fill())
                    .when(registered, |e| {
                        e.child(type_size(12.5, p.good).flex_shrink_0().child(
                            if setup == Some("confirmed") {
                                self.t("已收到首次加载回执", "Extension confirmed")
                            } else {
                                self.t("本机接收程序已登记", "Native host registered")
                            },
                        ))
                    }),
            )
            .when(inbox.clients.len() > 1, |e| {
                e.child(row().w_full().flex_wrap().gap(px(6.)).children(
                    inbox.clients.iter().enumerate().map(|(i, opt)| {
                        let selected = opt.id == inbox.client;
                        self.button(
                            ("browser-client", i),
                            opt.name.clone(),
                            Act::Go(Route::Browser(section, page, Some(opt.id.clone()))),
                            selected,
                        )
                    }),
                ))
            });
        if matches!(state, "sample" | "development" | "conflict") {
            return panel
                .child(type_size(13.5, p.ink).child(match state {
                    "sample" => self.t(
                        "请在正式版连接浏览器。体验库不会接收你的浏览器收藏。",
                        "Connect your browser in a regular library. Sample vault does not receive browser clips.",
                    ),
                    "development" => self.t(
                        "请在正式安装包（支持默认或自定义非示例资料库）中连接浏览器。",
                        "Browser linking is available in the packaged app with a regular library.",
                    ),
                    _ => self.t(
                        "当前浏览器已有其他接收配置，纸燕保留了原设置。请检查本机连接。",
                        "Another native host config exists for this browser; Siftark kept the existing setup. Please inspect your local config.",
                    ),
                }))
                .child(type_size(13., p.muted).child(self.t(
                    "连接后可以收录网页正文、选段和链接。X 书签需要在扩展中单独开启。",
                    "Once linked, clip full articles, selections, and links. X bookmark sync can be enabled in the extension.",
                )));
        }
        if !registered {
            let moved = state == "moved";
            let connect_label = if moved {
                self.t("重新连接", "Reconnect").to_owned()
            } else {
                match locale {
                    UiLocale::ZhCn => format!("连接 {name}"),
                    UiLocale::EnUs => format!("Connect {name}"),
                }
            };
            panel = panel.child(
                row()
                    .w_full()
                    .flex_wrap()
                    .gap(px(12.))
                    .child(fill().child(type_size(13.5, p.ink).child(if moved {
                        self.t(
                            "纸燕的位置已变动，请重新连接当前版本。",
                            "Siftark moved on disk. Reconnect to register this version.",
                        )
                    } else {
                        self.t(
                            "登记本机接收程序后，即使退出纸燕也能保存。",
                            "Register the local host so browser clips save even when Siftark is closed.",
                        )
                    })))
                    .child(self.button(
                        "connect-browser",
                        connect_label,
                        Act::Command(
                            "register_browser",
                            json!({"reconnect": moved, "client": inbox.client}),
                        ),
                        true,
                    )),
            );
        }
        let step1 = match locale {
            UiLocale::ZhCn => format!("1　用 {name} 打开 {ext_url}，开启「开发者模式」。"),
            UiLocale::EnUs => {
                format!("1. Open {ext_url} in {name} and enable “Developer mode”.")
            }
        };
        panel
            .child(
                col()
                    .gap(px(6.))
                    .when(setup != Some("confirmed"), |e| {
                        e.child(type_size(13.5, p.ink).child(step1))
                            .child(type_size(13.5, p.ink).child(self.t(
                                "2　点「加载已解压的扩展程序」，选择「Siftark Clipper」文件夹。",
                                "2. Click “Load unpacked” and choose the “Siftark Clipper” folder.",
                            )))
                    })
                    .child(type_size(13.5, p.ink).child(guidance)),
            )
            .when(registered, |e| {
                e.child(
                    row()
                        .w_full()
                        .flex_wrap()
                        .gap(px(8.))
                        .child(self.button(
                            "show-extension",
                            self.t("显示扩展文件夹", "Reveal Extension Folder"),
                            Act::RevealExtension,
                            true,
                        ))
                        .child(self.button(
                            "copy-address",
                            self.t("复制扩展页地址", "Copy Extensions URL"),
                            Act::Copy(ext_url.into()),
                            false,
                        )),
                )
            })
            .child(type_size(12.5, p.muted).child(self.t(
                "开启补收后，在电脑访问 X 的「书签」或「历史 → 书签」，每次最多收录已加载的 20 条。",
                "With backfill enabled, visiting X Bookmarks captures up to 20 loaded posts per batch.",
            )))
    }

    pub(super) fn browser(&self, inbox: &BrowserInbox) -> Div {
        let p = self.p;
        let locale = self.d.locale;
        let Route::Browser(section, _, client) = &self.d.route else {
            unreachable!()
        };
        let section = *section;
        let client = client.clone();
        let counts = &inbox.counts;
        let confirmed_ready =
            inbox.state == "registered" && inbox.bookmark_setup.as_deref() == Some("confirmed");
        let fixed = !confirmed_ready
            && (counts.all == 0
                || matches!(inbox.state.as_str(), "available" | "moved" | "conflict"));
        let show = fixed || self.d.show_connection;
        let client_name = browser_client_name(inbox);
        let connected_bar_label = match locale {
            UiLocale::ZhCn => format!("{client_name} 扩展已连接"),
            UiLocale::EnUs => format!("{client_name} extension connected"),
        };
        self.column()
            .child(
                row()
                    .w_full()
                    .flex_wrap()
                    .gap(px(8.))
                    .mb(px(17.))
                    .child(title(25., p.text).child(self.t("浏览器剪藏", "Browser Clips")))
                    .child(fill())
                    .when(!self.d.sample && self.d.nav.features.vault_enabled, |e| {
                        e.child(self.button(
                            "vault-status",
                            self.vault_label().to_owned(),
                            Act::Go(Route::Vault(None, "status".into(), None, None)),
                            false,
                        ))
                    })
                    .when(!fixed, |e| {
                        e.child(self.button(
                            "browser-setup",
                            if show {
                                self.t("收起设置", "Hide Setup")
                            } else {
                                self.t("连接设置", "Setup")
                            },
                            Act::ShowConnection,
                            false,
                        ))
                    }),
            )
            .when(confirmed_ready && !show, |e| {
                e.child(
                    row()
                        .w_full()
                        .flex_wrap()
                        .px(px(14.))
                        .py(px(9.))
                        .mb(px(14.))
                        .rounded(px(10.))
                        .bg(rgb(p.soft))
                        .gap(px(8.))
                        .child(div().size(px(8.)).rounded_full().flex_shrink_0().bg(rgb(p.good)))
                        .child(type_size(13., p.ink).child(connected_bar_label))
                        .child(fill())
                        .child(
                            type_size(12., p.muted)
                                .child(self.t("可在浏览器扩展中随时剪藏", "Ready to clip from browser")),
                        ),
                )
            })
            .when(show, |e| e.child(self.connect_browser(inbox).mb(px(20.))))
            .child(
                row()
                    .w_full()
                    .flex_wrap()
                    .gap(px(8.))
                    .flex_shrink_0()
                    .mb(px(8.))
                    .child(
                        row()
                            .flex_wrap()
                            .p(px(3.))
                            .gap(px(2.))
                            .rounded(px(9.))
                            .bg(rgb(p.soft))
                            .children(
                                [
                                    ("all", self.t("全部", "All"), counts.all),
                                    ("bookmarks", self.t("X 书签", "X Bookmarks"), counts.bookmarks),
                                    ("waiting", self.t("待补正文", "Needs Text"), counts.waiting),
                                ]
                                .into_iter()
                                .map(|(key, name, n)| {
                                    self.segment(
                                        key,
                                        format!("{name}  {n}"),
                                        section == key,
                                        Route::Browser(key, 1, client.clone()),
                                    )
                                }),
                            ),
                    )
                    .child(fill())
                    .when(!self.compact, |e| {
                        e.child(
                            type_size(12., p.hint)
                                .child(self.t("按收录时间排序", "Newest clipped first")),
                        )
                    }),
            )
            .when(section == "waiting" && !inbox.list.items.is_empty(), |e| {
                e.child(type_size(13., p.muted).py(px(10.)).child(self.t(
                    "打开原帖并展开文字，在浏览器扩展中选「可见文字」即可补存。",
                    "Open the original post, expand the full text, and choose “Visible Text” in the extension to fill it in.",
                )))
            })
            .when(inbox.list.items.is_empty(), |e| {
                let (heading, hint) = match section {
                    "bookmarks" => (
                        self.t("还没有 X 书签", "No X bookmarks yet"),
                        self.t(
                            "在扩展中开启自动收录，或到 X 书签页补收已加载的帖子。",
                            "Enable auto-sync in the extension, or capture loaded posts on your X Bookmarks page.",
                        ),
                    ),
                    "waiting" => (
                        self.t("没有待补的帖子", "No items needing text"),
                        self.t(
                            "暂时无法取得公开文字的帖子会保留链接，方便稍后补存。",
                            "Posts without accessible public text keep their link here so you can capture them later.",
                        ),
                    ),
                    _ => (
                        self.t("剪藏会出现在这里", "Browser clips appear here"),
                        self.t(
                            "浏览网页时点纸燕扩展，或选中一段文字，右键收进纸燕。",
                            "Click the Siftark extension while browsing, or right-click highlighted text to save it.",
                        ),
                    ),
                };
                e.child(self.empty("bookmark", heading, hint))
            })
            .children(inbox.list.items.iter().enumerate().map(|(i, item)| {
                let origin = if item.bookmark {
                    self.t("X 书签", "X Bookmark")
                } else {
                    item.host.as_str()
                };
                press(
                    ("browser-item", i),
                    Act::Go(Route::Read(item.target.clone(), None)),
                    self.cx,
                )
                .w_full()
                .flex()
                .items_center()
                .flex_shrink_0()
                .gap(px(12.))
                .px(px(10.))
                .py(px(13.))
                .border_b_1()
                .border_color(rgb(p.line))
                .hover(move |s| s.bg(rgb(p.soft)))
                .child(self.browser_avatar_badge(item, 26.))
                .child(
                    col()
                        .flex_1()
                        .gap(px(4.))
                        .child(title(14.5, p.text).truncate().child(item.title.clone()))
                        .child(
                            type_size(12.5, p.muted)
                                .truncate()
                                .child(format!("{origin}   ·   {}", item.date)),
                        ),
                )
                .child(
                    type_size(12.5, if item.waiting { p.amber } else { p.muted })
                        .flex_shrink_0()
                        .child(browser_item_type_label(locale, item)),
                )
                .child(glyph("chevron-right", 14., p.hint))
            }))
            .child(self.pages(&inbox.list, |page| {
                Route::Browser(section, page, client.clone())
            }))
    }
}

#[cfg(test)]
mod tests {
    use super::{BrowserItem, Target, UiLocale, browser_item_type_label};

    fn item(label: &str, source_kind: &str, bookmark: bool, waiting: bool) -> BrowserItem {
        BrowserItem {
            target: Target::latest("r1"),
            title: "t".into(),
            host: "example.org".into(),
            source_kind: source_kind.into(),
            avatar: None,
            label: label.into(),
            bookmark,
            waiting,
            date: "2027-01-01".into(),
        }
    }

    #[test]
    fn browser_item_type_label_normalizes_canonical_and_legacy_labels() {
        assert_eq!(
            browser_item_type_label(UiLocale::ZhCn, &item("视频", "youtube", false, false)),
            "视频"
        );
        assert_eq!(
            browser_item_type_label(UiLocale::EnUs, &item("视频", "youtube", false, false)),
            "Video"
        );
        assert_eq!(
            browser_item_type_label(UiLocale::EnUs, &item("Video", "youtube", false, false)),
            "Video"
        );
        assert_eq!(
            browser_item_type_label(UiLocale::ZhCn, &item("正文", "video", false, false)),
            "视频"
        );
        assert_eq!(
            browser_item_type_label(UiLocale::ZhCn, &item("已收正文", "web", false, false)),
            "网页正文"
        );
        assert_eq!(
            browser_item_type_label(UiLocale::EnUs, &item("已收正文", "web", false, false)),
            "Web Article"
        );
        assert_eq!(
            browser_item_type_label(UiLocale::ZhCn, &item("选段", "web", false, false)),
            "选段"
        );
        assert_eq!(
            browser_item_type_label(UiLocale::EnUs, &item("Selection", "web", false, false)),
            "Selection"
        );
        assert_eq!(
            browser_item_type_label(UiLocale::ZhCn, &item("仅链接", "web", false, false)),
            "链接"
        );
        assert_eq!(
            browser_item_type_label(UiLocale::EnUs, &item("File Link", "web", false, false)),
            "Link"
        );
        assert_eq!(
            browser_item_type_label(UiLocale::ZhCn, &item("已收原帖", "x", true, false)),
            "帖子"
        );
        assert_eq!(
            browser_item_type_label(UiLocale::EnUs, &item("Archived", "x", true, false)),
            "Post"
        );
        assert_eq!(
            browser_item_type_label(UiLocale::ZhCn, &item("已收图文", "x", true, false)),
            "图文"
        );
        assert_eq!(
            browser_item_type_label(UiLocale::EnUs, &item("Post with Images", "x", true, false)),
            "Post with Images"
        );
        assert_eq!(
            browser_item_type_label(UiLocale::ZhCn, &item("待补正文", "x", true, true)),
            "待补正文"
        );
        assert_eq!(
            browser_item_type_label(UiLocale::EnUs, &item("待补正文", "x", true, true)),
            "Needs Text"
        );
    }
}
