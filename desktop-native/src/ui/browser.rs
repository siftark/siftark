//! The Native Messaging host writes without a window. GPUI only reads receipts and handles setup.
use super::*;

fn browser_item_type_label(item: &BrowserItem) -> &'static str {
    if item.waiting {
        return "待补正文";
    }
    match item.label.as_str() {
        "视频" => "视频",
        "网页正文" => "网页正文",
        "选段" => "选段",
        "链接" | "仅链接" | "文件链接" => "链接",
        "帖子" | "已收原帖" | "已补原件" => "帖子",
        "图文" | "已收图文" => "图文",
        "正文" | "已收正文" => match item.source_kind.as_str() {
            "video" | "youtube" => "视频",
            "x" => "帖子",
            _ => "网页正文",
        },
        _ if item.bookmark || item.source_kind == "x" => "帖子",
        _ if matches!(item.source_kind.as_str(), "video" | "youtube") => "视频",
        _ => "网页正文",
    }
}

impl Ui<'_, '_> {
    fn connect_browser(&self, inbox: &BrowserInbox) -> Div {
        let p = self.p;
        let state = inbox.state.as_str();
        let registered = state == "registered";
        let setup = inbox.bookmark_setup.as_deref();
        let Route::Browser(section, page, _) = self.d.route else {
            unreachable!()
        };
        let name = inbox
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
            });
        let ext_url = match inbox.client.as_str() {
            "arc" => "arc://extensions",
            "brave" => "brave://extensions",
            "edge" => "edge://extensions",
            "vivaldi" => "vivaldi://extensions",
            _ => "chrome://extensions",
        };
        let guidance = match setup {
            Some("pending") => {
                "3　首次加载扩展后即可一键收录网页正文与选段；如需自动收录书签，可刷新对应页面。"
            }
            Some("claimed") => {
                "3　扩展正在应用书签设置。若长时间未完成，请打开纸燕扩展检查相关开关。"
            }
            Some("confirmed") => "首次加载时已完成配置。当前收录开关请在浏览器的纸燕扩展中查看。",
            Some("unavailable") => "3　无法读取安装记录。请在浏览器的纸燕扩展中检查相关开关。",
            _ => {
                "3　在扩展图标中确认「本机已连接」，即可一键收录当前网页正文、选段或链接（书签自动收录需按需单独开启）。"
            }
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
                    .child(
                        title(15., p.text)
                            .min_w_0()
                            .truncate()
                            .child(format!("从 {name} 收进纸燕")),
                    )
                    .child(fill())
                    .when(registered, |e| {
                        e.child(type_size(12.5, p.good).flex_shrink_0().child(
                            if setup == Some("confirmed") {
                                "已收到首次加载回执"
                            } else {
                                "本机接收程序已登记"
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
                    "sample" => "请在正式版连接浏览器。体验库不会接收你的浏览器收藏。",
                    "development" => "请在正式安装包（支持默认或自定义非示例资料库）中连接浏览器。",
                    _ => "当前浏览器已有其他接收配置，纸燕保留了原设置。请检查本机连接。",
                }))
                .child(
                    type_size(13., p.muted)
                        .child("连接后可以收录网页正文、选段和链接。X 书签需要在扩展中单独开启。"),
                );
        }
        if !registered {
            let moved = state == "moved";
            panel = panel.child(
                row()
                    .gap(px(12.))
                    .child(fill().child(type_size(13.5, p.ink).child(if moved {
                        "纸燕的位置已变动，请重新连接当前版本。"
                    } else {
                        "登记本机接收程序后，即使退出纸燕也能保存。"
                    })))
                    .child(self.button(
                        "connect-browser",
                        if moved {
                            "重新连接".to_owned()
                        } else {
                            format!("连接 {name}")
                        },
                        Act::Command(
                            "register_browser",
                            json!({"reconnect": moved, "client": inbox.client}),
                        ),
                        true,
                    )),
            );
        }
        panel
            .child(
                col()
                    .gap(px(6.))
                    .when(setup != Some("confirmed"), |e| {
                        e.child(
                            type_size(13.5, p.ink).child(format!(
                                "1　用 {name} 打开 {ext_url}，开启「开发者模式」。"
                            )),
                        )
                        .child(
                            type_size(13.5, p.ink)
                                .child("2　点「加载已解压的扩展程序」，选择「Siftark Clipper」文件夹。"),
                        )
                    })
                    .child(type_size(13.5, p.ink).child(guidance)),
            )
            .when(registered, |e| {
                e.child(
                    row()
                        .gap(px(8.))
                        .child(self.button(
                            "show-extension",
                            "显示扩展文件夹",
                            Act::RevealExtension,
                            true,
                        ))
                        .child(self.button(
                            "copy-address",
                            "复制扩展页地址",
                            Act::Copy(ext_url.into()),
                            false,
                        )),
                )
            })
            .child(type_size(12.5, p.muted).child(
                "开启补收后，在电脑访问 X 的「书签」或「历史 → 书签」，每次最多收录已加载的 20 条。",
            ))
    }

    pub(super) fn browser(&self, inbox: &BrowserInbox) -> Div {
        let p = self.p;
        let Route::Browser(section, _, client) = &self.d.route else {
            unreachable!()
        };
        let section = *section;
        let client = client.clone();
        let counts = &inbox.counts;
        let fixed =
            counts.all == 0 || matches!(inbox.state.as_str(), "available" | "moved" | "conflict");
        let show = fixed || self.d.show_connection;
        self.column()
            .child(
                row()
                    .w_full()
                    .flex_wrap()
                    .gap(px(8.))
                    .mb(px(17.))
                    .child(title(25., p.text).child("浏览器剪藏"))
                    .child(fill())
                    .child(self.button(
                        "open-mcp-setup",
                        "连接 AI 助手 (MCP)",
                        Act::OpenMcpSetup,
                        false,
                    ))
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
                            if show { "收起设置" } else { "连接设置" },
                            Act::ShowConnection,
                            false,
                        ))
                    }),
            )
            .when(show, |e| e.child(self.connect_browser(inbox).mb(px(20.))))
            .child(
                row()
                    .w_full()
                    .gap(px(8.))
                    .flex_shrink_0()
                    .mb(px(8.))
                    .child(
                        row()
                            .p(px(3.))
                            .gap(px(2.))
                            .rounded(px(9.))
                            .bg(rgb(p.soft))
                            .children(
                                [
                                    ("all", "全部", counts.all),
                                    ("bookmarks", "X 书签", counts.bookmarks),
                                    ("waiting", "待补正文", counts.waiting),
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
                        e.child(type_size(12., p.hint).child("按收录时间排序"))
                    }),
            )
            .when(section == "waiting" && !inbox.list.items.is_empty(), |e| {
                e.child(
                    type_size(13., p.muted)
                        .py(px(10.))
                        .child("打开原帖并展开文字，在浏览器扩展中选「可见文字」即可补存。"),
                )
            })
            .when(inbox.list.items.is_empty(), |e| {
                let (heading, hint) = match section {
                    "bookmarks" => (
                        "还没有 X 书签",
                        "在扩展中开启自动收录，或到 X 书签页补收已加载的帖子。",
                    ),
                    "waiting" => (
                        "没有待补的帖子",
                        "暂时无法取得公开文字的帖子会保留链接，方便稍后补存。",
                    ),
                    _ => (
                        "剪藏会出现在这里",
                        "浏览网页时点纸燕扩展，或选中一段文字，右键收进纸燕。",
                    ),
                };
                e.child(self.empty("bookmark", heading, hint))
            })
            .children(inbox.list.items.iter().enumerate().map(|(i, item)| {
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
                .child(self.avatar_badge(
                    item.avatar.as_deref(),
                    None,
                    if item.source_kind.is_empty() {
                        if item.bookmark { "x" } else { "web" }
                    } else {
                        item.source_kind.as_str()
                    },
                    26.,
                ))
                .child(
                    col()
                        .flex_1()
                        .gap(px(4.))
                        .child(title(14.5, p.text).truncate().child(item.title.clone()))
                        .child(type_size(12.5, p.muted).truncate().child(format!(
                            "{}   ·   {}",
                            if item.bookmark {
                                "X 书签"
                            } else {
                                &item.host
                            },
                            item.date
                        ))),
                )
                .child(
                    type_size(12.5, if item.waiting { p.amber } else { p.muted })
                        .flex_shrink_0()
                        .child(browser_item_type_label(item)),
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
    use super::{BrowserItem, Target, browser_item_type_label};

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
            browser_item_type_label(&item("视频", "youtube", false, false)),
            "视频"
        );
        assert_eq!(
            browser_item_type_label(&item("正文", "video", false, false)),
            "视频"
        );
        assert_eq!(
            browser_item_type_label(&item("已收正文", "web", false, false)),
            "网页正文"
        );
        assert_eq!(
            browser_item_type_label(&item("选段", "web", false, false)),
            "选段"
        );
        assert_eq!(
            browser_item_type_label(&item("仅链接", "web", false, false)),
            "链接"
        );
        assert_eq!(
            browser_item_type_label(&item("已收原帖", "x", true, false)),
            "帖子"
        );
        assert_eq!(
            browser_item_type_label(&item("已收图文", "x", true, false)),
            "图文"
        );
        assert_eq!(
            browser_item_type_label(&item("待补正文", "x", true, true)),
            "待补正文"
        );
    }
}
