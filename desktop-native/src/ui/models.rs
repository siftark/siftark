//! AI preferences are rendered in the current GPUI window.
use super::*;
use crate::i18n::UiLocale;
use gpui_component::input::{InputContentType, InputState};
use std::cell::RefCell;
use std::sync::OnceLock;

const LANG_ZH_AUTONYM: &str = crate::i18n::t(UiLocale::ZhCn, "中文", "Chinese");

fn bundled_siftark_cmd() -> &'static str {
    static BUNDLED_CMD: OnceLock<String> = OnceLock::new();
    BUNDLED_CMD
        .get_or_init(|| {
            std::env::current_exe()
                .ok()
                .and_then(|exe| {
                    exe.ancestors()
                        .nth(2)
                        .map(|p| p.join("Resources/bin/siftark"))
                })
                .filter(|p| p.is_file())
                .map(|p| p.to_string_lossy().into_owned())
                .unwrap_or_else(|| "siftark".to_owned())
        })
        .as_str()
}

#[derive(Clone, PartialEq, Eq)]
enum PendingDelete {
    Provider {
        revision: String,
        pid: String,
    },
    Model {
        revision: String,
        pid: String,
        mid: String,
    },
}

thread_local! {
    static PENDING_DELETE: RefCell<Option<PendingDelete>> = const { RefCell::new(None) };
}

fn is_pending_delete(target: &PendingDelete) -> bool {
    PENDING_DELETE.with_borrow(|slot| slot.as_ref() == Some(target))
}

fn set_pending_delete(target: Option<PendingDelete>) {
    PENDING_DELETE.with_borrow_mut(|slot| *slot = target);
}

impl Ui<'_, '_> {
    fn local_button(
        &self,
        id: impl Into<ElementId>,
        label: impl Into<SharedString>,
        danger: bool,
        on_click: impl Fn(&mut Desk, &mut Window, &mut Context<Desk>) + 'static,
    ) -> Stateful<Div> {
        let id = id.into();
        let p = self.p;
        let btn = div();
        #[cfg(feature = "ui-test")]
        let btn = crate::ui_test::register(btn, id.clone());
        btn.id(id)
            .min_w_0()
            .cursor_pointer()
            .flex()
            .items_center()
            .justify_center()
            .flex_shrink_0()
            .px(px(13.))
            .h(px(32.))
            .rounded(px(9.))
            .gap(px(5.))
            .text_size(px(13.))
            .font_weight(FontWeight::MEDIUM)
            .border_1()
            .border_color(rgb(if danger { p.error } else { p.line }))
            .text_color(rgb(if danger { p.error } else { p.ink }))
            .hover(move |s| s.bg(rgb(p.soft)))
            .on_click(self.cx.listener(move |s, _: &ClickEvent, w, cx| {
                cx.stop_propagation();
                on_click(s, w, cx);
                cx.notify();
            }))
            .child(label.into())
    }

    pub(super) fn ai_toggle(
        &self,
        id: impl Into<ElementId>,
        name: &str,
        hint: &str,
        on: bool,
        action: AiAction,
    ) -> Stateful<Div> {
        let p = self.p;
        let track = if on {
            p.accent
        } else if p.dark {
            0x3f414a
        } else {
            p.hint
        };
        let knob = if p.dark { 0xf3f3f5 } else { p.paper };
        press(id, Act::Ai(action), self.cx)
            .flex()
            .items_center()
            .gap(px(12.))
            .p(px(7.))
            .rounded(px(7.))
            .hover(move |s| s.bg(rgb(p.soft)))
            .flex_shrink_0()
            .child(
                col()
                    .flex_1()
                    .child(title(13., p.text).child(name.to_owned()))
                    .when(!hint.is_empty(), |e| {
                        e.child(type_size(12., p.muted).child(hint.to_owned()))
                    }),
            )
            .child(
                row()
                    .w(px(33.))
                    .h(px(19.))
                    .rounded_full()
                    .px(px(2.))
                    .bg(rgb(track))
                    .when(on, |d| d.justify_end())
                    .child(div().size(px(15.)).rounded_full().bg(rgb(knob))),
            )
    }

    pub(super) fn ai_tabs(&self) -> Div {
        let t = self.d.ai.tab;
        row()
            .gap(px(7.))
            .flex_wrap()
            .child(self.button(
                "tab-models",
                self.t("供应商与模型", "Models"),
                Act::Ai(AiAction::Tab(AiTab::Models)),
                t == AiTab::Models,
            ))
            .child(self.button(
                "tab-rules",
                self.t("Agent 权限", "Permissions"),
                Act::Ai(AiAction::Tab(AiTab::Rules)),
                t == AiTab::Rules,
            ))
            .child(self.button(
                "tab-transcription",
                self.t("视频与转写", "Transcription"),
                Act::Ai(AiAction::Tab(AiTab::Transcription)),
                t == AiTab::Transcription,
            ))
            .child(self.button(
                "tab-general",
                self.t("通用与 MCP", "General"),
                Act::Ai(AiAction::Tab(AiTab::General)),
                t == AiTab::General,
            ))
            .child(self.button(
                "tab-usage",
                self.t("用量与限制", "Usage"),
                Act::Ai(AiAction::Tab(AiTab::Usage)),
                t == AiTab::Usage,
            ))
    }

    pub(super) fn general_page(&self) -> Div {
        let p = self.p;
        let locale = self.d.locale;
        let root_display = if self.d.nav.features.library_root.is_empty() {
            "~/Documents/Siftark Library".to_owned()
        } else {
            self.d.nav.features.library_root.clone()
        };
        let bundled_cmd = bundled_siftark_cmd();
        let cmd_json = serde_json::to_string(bundled_cmd).unwrap_or_else(|_| "\"siftark\"".into());
        let cli_hint = self.t("终端命令", "Terminal command").to_owned();
        let fallback_clients: Vec<McpClientConfig> = vec![
            McpClientConfig {
                id: "claude_desktop".into(),
                name: "Claude Desktop".into(),
                format: "json".into(),
                path_hint: "~/Library/Application Support/Claude/claude_desktop_config.json".into(),
                snippet: format!(
                    "{{\"mcpServers\":{{\"siftark\":{{\"command\":{cmd_json},\"args\":[\"mcp\",\"serve\"]}}}}}}"
                ),
            },
            McpClientConfig {
                id: "claude_code".into(),
                name: "Claude Code".into(),
                format: "cli".into(),
                path_hint: cli_hint,
                snippet: format!(
                    "claude mcp add --transport stdio siftark -- {bundled_cmd} mcp serve"
                ),
            },
            McpClientConfig {
                id: "cursor".into(),
                name: "Cursor".into(),
                format: "json".into(),
                path_hint: "~/.cursor/mcp.json".into(),
                snippet: format!(
                    "{{\"mcpServers\":{{\"siftark\":{{\"command\":{cmd_json},\"args\":[\"mcp\",\"serve\"]}}}}}}"
                ),
            },
            McpClientConfig {
                id: "codex".into(),
                name: "Codex".into(),
                format: "toml".into(),
                path_hint: "~/.codex/config.toml".into(),
                snippet: format!(
                    "[mcp_servers.siftark]\ncommand = {cmd_json}\nargs = [\"mcp\", \"serve\"]"
                ),
            },
        ];
        let clients: &[McpClientConfig] = self
            .d
            .mcp_config
            .as_ref()
            .filter(|c| !c.clients.is_empty())
            .map(|c| c.clients.as_slice())
            .unwrap_or(&fallback_clients);
        let selected_mcp = clients
            .iter()
            .find(|c| c.id == self.d.mcp_client)
            .or_else(|| clients.first());

        let lang_segment = row()
            .p(px(3.))
            .gap(px(2.))
            .rounded(px(9.))
            .bg(rgb(p.soft))
            .border_1()
            .border_color(rgb(p.line))
            .child(self.seg_btn(
                "lang-zh",
                LANG_ZH_AUTONYM,
                locale == UiLocale::ZhCn,
                Act::SetLanguage(UiLocale::ZhCn),
            ))
            .child(self.seg_btn(
                "lang-en",
                "English",
                locale == UiLocale::EnUs,
                Act::SetLanguage(UiLocale::EnUs),
            ));

        col()
            .gap(px(16.))
            .mt(px(5.))
            .child(
                col()
                    .rounded(px(12.))
                    .border_1()
                    .border_color(rgb(p.line))
                    .p(px(16.))
                    .gap(px(12.))
                    .child(
                        row()
                            .w_full()
                            .flex_wrap()
                            .gap(px(10.))
                            .child(
                                row()
                                    .gap(px(8.))
                                    .child(glyph("globe", 16., p.accent))
                                    .child(
                                        title(14.5, p.text).child(self.t("界面语言", "Language")),
                                    ),
                            )
                            .child(fill())
                            .child(lang_segment),
                    )
                    .child(
                        row()
                            .w_full()
                            .flex_wrap()
                            .pt(px(12.))
                            .border_t_1()
                            .border_color(rgb(p.line))
                            .gap(px(10.))
                            .child(
                                row()
                                    .gap(px(8.))
                                    .child(glyph(if p.dark { "moon" } else { "sun" }, 16., p.accent))
                                    .child(
                                        title(14.5, p.text).child(self.t("外观", "Appearance")),
                                    ),
                            )
                            .child(fill())
                            .child(self.appearance_segment()),
                    ),
            )
            .child(
                col()
                    .rounded(px(12.))
                    .bg(rgb(p.soft))
                    .p(px(16.))
                    .gap(px(10.))
                    .child(
                        row()
                            .flex_wrap()
                            .gap(px(8.))
                            .items_center()
                            .child(glyph("folder", 16., p.accent))
                            .child(title(15., p.text).child(self.t("资料库目录", "Library Folder"))),
                    )
                    .child(
                        type_size(12.5, p.muted)
                            .font_family("Menlo")
                            .child(root_display),
                    )
                    .child(
                        row()
                            .flex_wrap()
                            .gap(px(8.))
                            .child(self.button(
                                "change-library-root",
                                self.t("更改资料库目录", "Change Library Folder"),
                                Act::ChooseLibraryRoot,
                                false,
                            ))
                            .when(self.d.in_session_sample, |r| {
                                r.child(self.button(
                                    "settings-exit-sample",
                                    self.t("返回我的资料库", "Return to My Library"),
                                    Act::ExitSampleVault,
                                    true,
                                ))
                            })
                            .when(!self.d.sample, |r| {
                                r.child(self.button(
                                    "settings-sample-vault",
                                    self.t("体验内置示例库", "Try Sample Vault"),
                                    Act::OpenSampleVault,
                                    false,
                                ))
                            }),
                    ),
            )
            .when(self.d.nav.features.sync_enabled, |e| {
                let sync_name = self
                    .d
                    .nav
                    .features
                    .sync_label
                    .as_deref()
                    .map(str::trim)
                    .filter(|s| !s.is_empty())
                    .unwrap_or_else(|| self.t("已启用同步扩展", "Sync Provider Active"));
                e.child(
                    row()
                        .w_full()
                        .flex_wrap()
                        .rounded(px(12.))
                        .bg(rgb(p.soft))
                        .px(px(16.))
                        .py(px(13.))
                        .gap(px(8.))
                        .child(glyph("refresh-cw", 16., p.good))
                        .child(title(14.5, p.text).child(self.t("同步状态", "Sync Status")))
                        .child(fill())
                        .child(
                            type_size(12.5, p.good)
                                .flex_shrink_0()
                                .child(sync_name.to_owned()),
                        ),
                )
            })
            .child(
                col()
                    .rounded(px(12.))
                    .bg(rgb(p.soft))
                    .p(px(16.))
                    .gap(px(8.))
                    .child(
                        row()
                            .flex_wrap()
                            .gap(px(8.))
                            .items_center()
                            .child(glyph("sparkles", 16., p.accent))
                            .child(
                                title(15., p.text)
                                    .child(self.t("本地语义搜索模型", "Local Semantic Search")),
                            )
                            .child(fill())
                            .when_some(self.d.embedding_status.as_ref(), |r, st| {
                                let ready = st.installed || st.mode == "hybrid";
                                r.child(
                                    type_size(12., if ready { p.good } else { p.muted }).child(
                                        if ready {
                                            self.t("本地混合检索已就绪", "Hybrid search ready")
                                        } else {
                                            self.t("当前仅关键词检索 (FTS5)", "Keyword search only (FTS5)")
                                        },
                                    ),
                                )
                            }),
                    )
                    .child(type_size(12.5, p.muted).child(
                        if let Some(st) = &self.d.embedding_status {
                            if st.job.active && !st.job.message.is_empty() {
                                st.job.message.clone()
                            } else if !st.message.is_empty() {
                                st.message.clone()
                            } else if st.installed {
                                format!("{} · {:.0} MB · {}", st.model, st.size_mb, st.path)
                            } else {
                                let sz = if st.approx_size_label.is_empty() {
                                    "~1.2 GB"
                                } else {
                                    st.approx_size_label.as_str()
                                };
                                match locale {
                                    UiLocale::ZhCn => format!(
                                        "未下载 {}（{sz}），关键词检索仍可完整离线使用。",
                                        st.model
                                    ),
                                    UiLocale::EnUs => format!(
                                        "{} ({sz}) is not downloaded. Full offline keyword search remains available.",
                                        st.model
                                    ),
                                }
                            }
                        } else {
                            self.t(
                                "支持按需下载离线多语言语义模型（约 1.2 GB），不强制内置进安装包。",
                                "Optional offline multilingual semantic model (~1.2 GB), downloaded only on demand.",
                            )
                            .to_owned()
                        },
                    ))
                    .when_some(
                        self.d.embedding_status.as_ref().filter(|st| st.job.active),
                        |e, st| {
                            let pct = (st.job.percent as f32 / 100.).clamp(0.04, 1.0);
                            let kind_label = if st.job.kind == "reindex" {
                                self.t("重建索引", "Reindexing")
                            } else {
                                self.t("下载模型", "Downloading model")
                            };
                            e.child(
                                col()
                                    .gap(px(5.))
                                    .child(
                                        div()
                                            .w_full()
                                            .h(px(6.))
                                            .rounded_full()
                                            .bg(rgb(p.line))
                                            .overflow_hidden()
                                            .child(
                                                div()
                                                    .h_full()
                                                    .w(relative(pct))
                                                    .rounded_full()
                                                    .bg(rgb(p.accent)),
                                            ),
                                    )
                                    .child(
                                        row()
                                            .gap(px(8.))
                                            .child(type_size(11.5, p.muted).flex_1().child(
                                                format!(
                                                    "{kind_label}{} {}%",
                                                    if st.job.stage.is_empty() {
                                                        String::new()
                                                    } else {
                                                        format!(" · {}", st.job.stage)
                                                    },
                                                    st.job.percent
                                                ),
                                            ))
                                            .child(self.button(
                                                "cancel-embeddings",
                                                self.t("取消", "Cancel"),
                                                Act::CancelEmbeddingDownload,
                                                false,
                                            )),
                                    ),
                            )
                        },
                    )
                    .when_some(
                        self.d.embedding_status.as_ref().and_then(|st| {
                            if st.job.active {
                                None
                            } else if let Some(err) = st.job.error.as_deref() {
                                Some(match locale {
                                    UiLocale::ZhCn => format!("上次任务失败：{err}"),
                                    UiLocale::EnUs => format!("Last task failed: {err}"),
                                })
                            } else if st.job.cancelled {
                                Some(
                                    self.t(
                                        "上次下载已取消，可随时重试。",
                                        "Previous download was cancelled. You can retry anytime.",
                                    )
                                    .to_owned(),
                                )
                            } else {
                                None
                            }
                        }),
                        |e, msg| e.child(type_size(12., p.muted).child(msg)),
                    )
                    .when(
                        !self.d.sample
                            && !self.d.downloading_embeddings
                            && self
                                .d
                                .embedding_status
                                .as_ref()
                                .is_some_and(|st| !st.installed),
                        |e| {
                            e.child(
                                Input::new(&self.d.hf_endpoint_input).aria_label(
                                    self.t("可选镜像地址", "Optional mirror URL"),
                                ),
                            )
                            .child(row().flex_wrap().gap(px(8.)).child(self.button(
                                "download-embeddings",
                                self.t(
                                    "按需下载语义模型（~1.2 GB）",
                                    "Download Semantic Model (~1.2 GB)",
                                ),
                                Act::DownloadEmbeddings,
                                false,
                            )))
                        },
                    )
                    .when(
                        !self.d.sample
                            && !self.d.downloading_embeddings
                            && self
                                .d
                                .embedding_status
                                .as_ref()
                                .is_some_and(|st| st.installed),
                        |e| {
                            e.child(row().flex_wrap().gap(px(8.)).child(self.button(
                                "reindex-embeddings",
                                self.t("重建语义索引", "Rebuild Semantic Index"),
                                Act::ReindexEmbeddings,
                                false,
                            )))
                        },
                    ),
            )
            .when(!self.d.sample, |e| {
                e.child(
                    col()
                        .rounded(px(12.))
                        .bg(rgb(p.soft))
                        .p(px(16.))
                        .gap(px(8.))
                        .child(
                            row()
                                .flex_wrap()
                                .gap(px(8.))
                                .items_center()
                                .child(glyph("archive", 16., p.accent))
                                .child(
                                    title(15., p.text)
                                        .child(self.t("本机备份与恢复", "Local Backup & Restore")),
                                ),
                        )
                        .child(type_size(12.5, p.muted).child(self.t(
                            "一键生成一致性备份（含数据库、正文与附件校验），恢复只写入全新的空目录，不会覆盖当前资料库。不含 API 密钥。",
                            "Create a verified snapshot of your database, content, and attachments. Restore writes only to an empty folder and never overwrites your current library. API keys are excluded.",
                        )))
                        .when_some(self.d.backup_status.as_ref(), |r, msg| {
                            r.child(type_size(12.5, p.ink).child(msg.clone()))
                        })
                        .child(
                            row()
                                .flex_wrap()
                                .gap(px(8.))
                                .child(self.button(
                                    "backup-create",
                                    self.t("立即备份…", "Create Backup…"),
                                    Act::BackupCreate,
                                    false,
                                ))
                                .child(self.button(
                                    "backup-verify",
                                    self.t("校验备份…", "Verify Backup…"),
                                    Act::BackupVerify,
                                    false,
                                ))
                                .child(self.button(
                                    "backup-restore",
                                    self.t("恢复到新目录…", "Restore to Folder…"),
                                    Act::BackupRestore,
                                    false,
                                )),
                        ),
                )
            })
            .child(
                col()
                    .rounded(px(12.))
                    .border_1()
                    .border_color(rgb(p.line))
                    .p(px(16.))
                    .gap(px(10.))
                    .child(
                        row()
                            .flex_wrap()
                            .gap(px(8.))
                            .items_center()
                            .child(glyph("plug", 16., p.accent))
                            .child(
                                title(15., p.text)
                                    .child(self.t("连接 AI 助手 (MCP)", "Connect AI Assistants (MCP)")),
                            ),
                    )
                    .child(type_size(12.5, p.muted).child(self.t(
                        "一键复制对应客户端的配置，即可在 Claude Desktop、Claude Code、Cursor 或 Codex 中直接检索纸燕资料库。",
                        "Copy the config snippet below to search your Siftark library from Claude Desktop, Claude Code, Cursor, or Codex.",
                    )))
                    .child(row().flex_wrap().gap(px(6.)).children(
                        clients.iter().enumerate().map(|(i, client)| {
                            let active = selected_mcp.is_some_and(|s| s.id == client.id);
                            self.button(
                                ("mcp-client", i),
                                client.name.clone(),
                                Act::SelectMcpClient(client.id.clone()),
                                active,
                            )
                        }),
                    ))
                    .when_some(selected_mcp, |e, client| {
                        let path_line = match locale {
                            UiLocale::ZhCn => format!("配置位置：{}", client.path_hint),
                            UiLocale::EnUs => format!("Config path: {}", client.path_hint),
                        };
                        let copy_label = match locale {
                            UiLocale::ZhCn => format!("复制 {} 配置", client.name),
                            UiLocale::EnUs => format!("Copy {} Config", client.name),
                        };
                        e.when(!client.path_hint.is_empty(), |e| {
                            e.child(
                                type_size(12., p.hint)
                                    .font_family("Menlo")
                                    .child(path_line),
                            )
                        })
                        .child(
                            div()
                                .w_full()
                                .p(px(12.))
                                .rounded(px(9.))
                                .bg(rgb(p.soft))
                                .border_1()
                                .border_color(rgb(p.line))
                                .font_family("Menlo")
                                .text_size(px(12.))
                                .line_height(px(18.))
                                .text_color(rgb(p.ink))
                                .child(client.snippet.clone()),
                        )
                        .child(row().justify_end().child(self.button(
                            "copy-mcp-config",
                            copy_label,
                            Act::Copy(client.snippet.clone()),
                            true,
                        )))
                    }),
            )
    }

    pub(super) fn transcription_page(&self) -> Div {
        let p = self.p;
        let locale = self.d.locale;
        let Some(cfg) = self.d.tx_settings.as_ref() else {
            return col()
                .gap(px(10.))
                .mt(px(5.))
                .child(title(18., p.text).child(self.t("视频与转写", "Video & Transcription")))
                .child(
                    type_size(13., p.muted)
                        .child(self.t("正在读取转写设置…", "Loading transcription settings…")),
                );
        };
        let is_local = cfg.endpoint_mode == "local";
        let asr_platforms = &self.d.nav.features.asr_platforms;
        let ep_dirty = !self.d.sample
            && (self.d.tx_endpoint_input.read(self.cx).value().trim() != cfg.endpoint.trim()
                || !self.d.tx_key_input.read(self.cx).value().trim().is_empty());
        let policy_dirty = self.d.tx_dirty;
        col()
            .gap(px(12.))
            .mt(px(5.))
            .child(title(18., p.text).child(self.t("视频与转写", "Video & Transcription")))
            .child(
                col()
                    .rounded(px(12.))
                    .bg(rgb(p.soft))
                    .p(px(14.))
                    .gap(px(8.))
                    .child(
                        row()
                            .flex_wrap()
                            .gap(px(8.))
                            .items_center()
                            .child(
                                title(14., p.text)
                                    .child(self.t("本机转写服务", "Local Transcription Service")),
                            )
                            .child(fill())
                            .child(
                                type_size(12., if is_local { p.good } else { p.amber }).child(
                                    if is_local {
                                        self.t("回环地址", "Loopback")
                                    } else {
                                        self.t("非本机地址", "Non-loopback")
                                    },
                                ),
                            ),
                    )
                    .child(type_size(12.5, p.muted).child(if cfg.endpoint.is_empty() {
                        self.t("尚未配置", "Not configured").to_owned()
                    } else {
                        cfg.endpoint.clone()
                    }))
                    .when(!self.d.sample, |e| {
                        e.child(
                            col()
                                .gap(px(6.))
                                .pt(px(4.))
                                .child(
                                    Input::new(&self.d.tx_endpoint_input).aria_label(
                                        self.t("转写服务地址", "Transcription service URL"),
                                    ),
                                )
                                .child(
                                    Input::new(&self.d.tx_key_input)
                                        .aria_label(
                                            self.t("转写服务 API Key", "Transcription API key"),
                                        )
                                        .content_type(InputContentType::Password),
                                )
                                .when(ep_dirty, |c| {
                                    c.child(
                                        row()
                                            .flex_wrap()
                                            .gap(px(8.))
                                            .items_center()
                                            .when(policy_dirty, |r| {
                                                r.child(
                                                    type_size(12., p.amber)
                                                        .flex_1()
                                                        .min_w_0()
                                                        .child(self.t(
                                                            "先保存服务地址，再保存下方策略；已勾选的开关不会丢失。",
                                                            "Save endpoint first, then save policy below — your toggle edits are kept.",
                                                        )),
                                                )
                                            })
                                            .when(!policy_dirty, |r| r.child(fill()))
                                            .child(self.button(
                                                "save-asr-endpoint",
                                                self.t("保存服务地址", "Save Endpoint"),
                                                Act::SaveAsrEndpoint,
                                                true,
                                            )),
                                    )
                                }),
                        )
                    })
                    .when(cfg.endpoint_drifted, |e| {
                        e.child(type_size(12., p.error).child(self.t(
                            "检测到转写地址变化，之前的自动授权已停用。",
                            "Endpoint changed; previous automatic approval has been disabled.",
                        )))
                    })
                    .child(
                        row()
                            .flex_wrap()
                            .gap(px(8.))
                            .items_center()
                            .child(self.button(
                                "probe-local-asr",
                                self.t("检测本机服务", "Test Local Service"),
                                Act::Ai(AiAction::ProbeAsr),
                                false,
                            ))
                            .when_some(self.d.tx_probe.as_ref(), |r, probe| {
                                r.child(
                                    type_size(12., if probe.reachable { p.good } else { p.muted })
                                        .flex_1()
                                        .child(probe.message.clone()),
                                )
                            }),
                    ),
            )
            .child(self.ai_toggle(
                "tx-auto-enabled",
                self.t(
                    "自动本地转写（默认关闭）",
                    "Auto local transcription (off by default)",
                ),
                self.t(
                    "仅对开启后新增的无字幕视频生效，绝不回扫历史收藏，也不改为云端转写。",
                    "Applies only to newly saved videos without captions. Never backfills older clips or uses cloud ASR.",
                ),
                cfg.enabled,
                AiAction::TxToggle("enabled"),
            ))
            .children(asr_platforms.iter().enumerate().map(|(i, plat)| {
                let on = cfg.platforms.iter().any(|x| x == &plat.id);
                let label = match locale {
                    UiLocale::ZhCn => format!("允许自动处理 {} 视频", plat.title),
                    UiLocale::EnUs => format!("Auto-transcribe {} videos", plat.title),
                };
                self.ai_toggle(
                    ("tx-platform", i),
                    &label,
                    self.t(
                        "有平台字幕时自动跳过；无字幕时才会用本机服务转写。",
                        "Skipped when platform captions exist; runs locally only when captions are missing.",
                    ),
                    on,
                    AiAction::TxPlatform(plat.id.clone()),
                )
            }))
            .child(self.ai_toggle(
                "tx-allow-fetch",
                self.t("允许自动联网获取音频", "Allow fetching audio track"),
                self.t(
                    "本机转写推理不联网，但获取在线视频音频轨需要联网。",
                    "Local inference stays offline, while fetching an online video's audio requires network access.",
                ),
                cfg.allow_audio_fetch,
                AiAction::TxToggle("allow_audio_fetch"),
            ))
            .child(self.ai_toggle(
                "tx-include-imports",
                self.t("允许自动处理本地导入视频", "Auto-transcribe imported videos"),
                self.t("独立授权，默认关闭。", "Separate opt-in; off by default."),
                cfg.include_imports,
                AiAction::TxToggle("include_imports"),
            ))
            .child(self.ai_toggle(
                "tx-keep-audio",
                self.t("长期保留下载的音频", "Keep downloaded audio files"),
                self.t(
                    "默认关闭：转写完成后自动清理本次临时音频。",
                    "Off by default: temporary audio is removed once transcription finishes.",
                ),
                cfg.keep_audio,
                AiAction::TxToggle("keep_audio"),
            ))
            .child(
                row()
                    .gap(px(8.))
                    .items_center()
                    .flex_wrap()
                    .child(type_size(13., p.ink).child(self.t("单条时长上限", "Max video length")))
                    .child(fill())
                    .child(
                        row()
                            .p(px(2.5))
                            .gap(px(2.))
                            .rounded(px(8.))
                            .bg(rgb(p.soft))
                            .border_1()
                            .border_color(rgb(p.line))
                            .children(
                                [
                                    ("tx-dur-any", None, self.t("不限", "Any")),
                                    ("tx-dur-15", Some(15), self.t("15 分钟", "15m")),
                                    ("tx-dur-30", Some(30), self.t("30 分钟", "30m")),
                                    ("tx-dur-60", Some(60), self.t("60 分钟", "60m")),
                                ]
                                .into_iter()
                                .map(|(id, val, label)| {
                                    self.seg_btn(
                                        id,
                                        label,
                                        cfg.max_duration_minutes == val,
                                        Act::Ai(AiAction::TxMaxDuration(val)),
                                    )
                                }),
                            ),
                    ),
            )
            .child(
                row()
                    .w_full()
                    .flex_wrap()
                    .pt(px(8.))
                    .gap(px(8.))
                    .items_center()
                    .when(policy_dirty, |r| {
                        r.child(
                            type_size(12., p.amber)
                                .flex_1()
                                .min_w_0()
                                .child(self.t(
                                    "有未保存的转写策略修改。",
                                    "You have unsaved transcription policy changes.",
                                )),
                        )
                        .child(self.button(
                            "save-tx-settings",
                            self.t("保存转写设置", "Save Settings"),
                            Act::Ai(AiAction::TxSave),
                            !ep_dirty,
                        ))
                    })
                    .when(!policy_dirty, |r| {
                        r.child(fill()).child(
                            type_size(12., p.muted)
                                .child(self.t("转写策略已同步", "Policy up to date")),
                        )
                    }),
            )
            .child(
                type_size(12., p.muted)
                    .pt(px(8.))
                    .border_t_1()
                    .border_color(rgb(p.line))
                    .child(self.t(
                        "全局默认权限（asr）始终保持关闭；自动策略只在上述勾选范围内生效，且随时关闭即停止后续任务。",
                        "Global default ASR permission stays off; automatic policy applies only within the scope enabled above and stops immediately when turned off.",
                    )),
            )
    }

    pub(super) fn rules_page(&self) -> Div {
        let p = self.p;
        let b = self.d.book();
        let locale = self.d.locale;
        col()
            .gap(px(9.))
            .mt(px(5.))
            .child(title(18., p.text).child(self.t("允许 AI 做什么", "AI Permissions")))
            .child(type_size(13., p.muted).child(self.t(
                "关闭的权限无法在对话中使用。联网、笔记和计算每次提问单独确认。",
                "Disabled permissions cannot be used in chat. Web search, personal notes, and compute require per-turn confirmation.",
            )))
            .children(
                [
                    (
                        "cloud",
                        self.t("允许云端处理", "Allow Cloud Processing"),
                        self.t(
                            "允许将问题与相关文本交给公网云端模型（本机回环 Ollama / LM Studio / oMLX 无需此开关）。",
                            "Allow sending prompts and relevant clips to cloud models (not needed for local Ollama / LM Studio / oMLX).",
                        ),
                        b.cloud,
                    ),
                    (
                        "web",
                        self.t("联网补充", "Web Search"),
                        self.t(
                            "可搜索或读取公开网页。关闭后仍可使用已授权的云端模型。",
                            "Allow searching and reading public web pages. Cloud models still work when this is off.",
                        ),
                        b.web,
                    ),
                    (
                        "notes",
                        self.t("个人笔记", "Personal Notes"),
                        self.t(
                            "仅限所选资料范围内的个人记录，默认不随问题发送。",
                            "Limited to personal notes within the selected scope; off by default per turn.",
                        ),
                        b.notes,
                    ),
                    (
                        "calc",
                        self.t("隔离计算", "Sandboxed Compute"),
                        self.t(
                            "只在独立的临时环境中处理文本和计算。",
                            "Run text transforms and math inside an isolated temporary sandbox.",
                        ),
                        b.calc,
                    ),
                ]
                .into_iter()
                .map(|(id, name, hint, on)| self.ai_toggle(id, name, hint, on, AiAction::Rule(id))),
            )
            .when(!self.d.sample, |e| {
                e.child(
                    col()
                        .mt(px(12.))
                        .pt(px(12.))
                        .border_t_1()
                        .border_color(rgb(p.line))
                        .gap(px(8.))
                        .child(
                            title(16., p.text)
                                .child(self.t("联网搜索服务（可选）", "Web Search Provider (Optional)")),
                        )
                        .child(type_size(12.5, p.muted).child(self.t(
                            "仅在开启「联网补充」且提问时使用。留空或关闭则使用默认环境配置。",
                            "Used only when Web Search is enabled for a turn. Leave unset to use environment defaults.",
                        )))
                        .child(row().flex_wrap().gap(px(6.)).children(
                            [
                                ("", self.t("不指定", "Default")),
                                ("tavily", "Tavily"),
                                ("brave", "Brave"),
                                ("searxng", "SearXNG"),
                            ]
                            .into_iter()
                            .map(|(id, label)| {
                                self.button(
                                    format!("search-prov-{id}"),
                                    label,
                                    Act::SetSearchProvider(id.into()),
                                    self.d.search_provider == id,
                                )
                            }),
                        ))
                        .when(self.d.search_provider == "searxng", |r| {
                            r.child(
                                Input::new(&self.d.search_url_input)
                                    .aria_label(self.t("SearXNG 地址", "SearXNG URL")),
                            )
                        })
                        .when(
                            matches!(self.d.search_provider.as_str(), "tavily" | "brave"),
                            |r| {
                                let key_hint = self.d.search_settings.as_ref().map(|s| {
                                    if s.has_key {
                                        if !s.env_var.is_empty() {
                                            match locale {
                                                UiLocale::ZhCn => {
                                                    format!("已检测到密钥（环境变量 {}）。", s.env_var)
                                                }
                                                UiLocale::EnUs => format!(
                                                    "API key detected via environment variable {}.",
                                                    s.env_var
                                                ),
                                            }
                                        } else if s.key_source == "secret_store" {
                                            self.t(
                                                "已在本机安全存储中配置密钥（留空保留原值）。",
                                                "API key stored in local keychain (leave blank to keep).",
                                            )
                                            .into()
                                        } else {
                                            match locale {
                                                UiLocale::ZhCn => {
                                                    format!("已配置密钥（来源：{}）。", s.key_source)
                                                }
                                                UiLocale::EnUs => format!(
                                                    "API key configured (source: {}).",
                                                    s.key_source
                                                ),
                                            }
                                        }
                                    } else {
                                        self.t("尚未配置 API Key。", "No API key configured.")
                                            .into()
                                    }
                                });
                                r.when_some(key_hint, |col_el, hint| {
                                    col_el.child(type_size(12., p.muted).child(hint))
                                })
                                .child(
                                    Input::new(&self.d.search_key_input)
                                        .aria_label(
                                            self.t("搜索服务 API Key", "Search provider API key"),
                                        )
                                        .content_type(InputContentType::Password),
                                )
                            },
                        )
                        .child(row().justify_end().child(self.button(
                            "save-search-settings",
                            self.t("保存搜索设置", "Save Search Settings"),
                            Act::SaveSearchSettings,
                            false,
                        ))),
                )
            })
            .child(
                type_size(12.5, p.muted)
                    .pt(px(14.))
                    .border_t_1()
                    .border_color(rgb(p.line))
                    .child(self.t(
                        "视频转写与画面理解仍需独立授权。此处的开关不会改变这些权限。",
                        "Video transcription and visual analysis still require separate approval. These switches do not change them.",
                    )),
            )
    }

    fn field(&self, label: &'static str, input: &Entity<InputState>, password: bool) -> Div {
        col()
            .flex_1()
            .min_w(px(180.))
            .gap(px(5.))
            .child(type_size(13., self.p.ink).child(label))
            .child(
                Input::new(input)
                    .aria_label(label)
                    .when(password, |f| f.content_type(InputContentType::Password)),
            )
    }

    fn form_buttons(&self, confirm: &'static str, action: AiAction) -> Div {
        row()
            .flex_wrap()
            .gap(px(9.))
            .justify_end()
            .child(self.button(
                "cancel-editor",
                self.t("取消", "Cancel"),
                Act::Ai(AiAction::Close),
                false,
            ))
            .child(self.button(
                "save-editor",
                if self.d.busy() {
                    self.t("处理中…", "Working…")
                } else {
                    confirm
                },
                Act::Ai(action),
                true,
            ))
    }

    fn ai_editor(&self, editor: &Editor) -> Div {
        let p = self.p;
        let locale = self.d.locale;
        let form = col()
            .w_full()
            .gap(px(14.))
            .p(px(20.))
            .border_1()
            .border_color(rgb(p.line))
            .rounded(px(14.));
        match editor {
            Editor::Provider {
                id,
                name,
                url,
                key,
                enabled,
                unbind,
                allow_local_http,
            } => {
                let bound = self
                    .d
                    .book()
                    .providers
                    .iter()
                    .any(|s| s.id == *id && s.has_key);
                form.child(
                    row()
                        .w_full()
                        .flex_wrap()
                        .gap(px(8.))
                        .child(title(18., p.text).child(if id.is_empty() {
                            self.t("添加供应商", "Add Provider")
                        } else {
                            self.t("编辑供应商", "Edit Provider")
                        }))
                        .child(fill())
                        .child(self.form_buttons(
                            self.t("保存供应商", "Save Provider"),
                            AiAction::Save,
                        )),
                )
                .child(
                    row()
                        .flex_wrap()
                        .gap(px(6.))
                        .child(
                            type_size(12.5, p.muted)
                                .child(self.t("本地模型快速填充：", "Local presets:")),
                        )
                        .child(self.button(
                            "preset-ollama",
                            "Ollama (:11434)",
                            Act::Ai(AiAction::LocalPreset("ollama")),
                            false,
                        ))
                        .child(self.button(
                            "preset-lmstudio",
                            "LM Studio (:1234)",
                            Act::Ai(AiAction::LocalPreset("lmstudio")),
                            false,
                        ))
                        .child(self.button(
                            "preset-omlx",
                            "oMLX (:8000)",
                            Act::Ai(AiAction::LocalPreset("omlx")),
                            false,
                        )),
                )
                .child(self.field(self.t("供应商名称", "Provider Name"), name, false))
                .child(self.field(self.t("接口地址 · Base URL", "Base URL"), url, false))
                .child(type_size(12., p.muted).child(if *allow_local_http {
                    self.t(
                        "仅允许本机回环 HTTP（127.0.0.1 / localhost / [::1]），自动追加 /chat/completions。本机服务可留空 API Key。",
                        "Allows loopback HTTP only (127.0.0.1 / localhost / [::1]). Appends /chat/completions automatically; API key is optional for local servers.",
                    )
                } else {
                    self.t(
                        "使用公网 HTTPS 地址，自动追加 /chat/completions。更改地址后需重新绑定密钥。",
                        "Uses a public HTTPS base URL with /chat/completions appended automatically. Changing the URL requires re-entering the API key.",
                    )
                }))
                .child(self.ai_toggle(
                    "allow-local-http",
                    self.t(
                        "允许本机回环 HTTP（Ollama / LM Studio / oMLX）",
                        "Allow loopback HTTP (Ollama / LM Studio / oMLX)",
                    ),
                    self.t(
                        "仅放行 127.0.0.1 / localhost，仍严格禁止局域网与公网明文 HTTP。",
                        "Allows 127.0.0.1 / localhost only; LAN and public plaintext HTTP remain blocked.",
                    ),
                    *allow_local_http,
                    AiAction::Toggle("allow_local_http"),
                ))
                .child(self.field(
                    if bound {
                        self.t(
                            "API Key · 留空保留现有密钥",
                            "API Key · leave blank to keep current key",
                        )
                    } else if *allow_local_http {
                        self.t("API Key（本地模型可选）", "API Key (optional for local)")
                    } else {
                        "API Key"
                    },
                    key,
                    true,
                ))
                .when(bound, |e| {
                    e.child(self.ai_toggle(
                        "unbind",
                        self.t("解除密钥绑定", "Unbind API Key"),
                        self.t(
                            "不会删除本机凭证文件。",
                            "Does not delete your local credential file.",
                        ),
                        *unbind,
                        AiAction::Toggle("unbind"),
                    ))
                })
                .child(self.ai_toggle(
                    "provider-enabled",
                    self.t("在对话中启用", "Enable for Chat"),
                    self.t(
                        "后台整理的连接单独指定。",
                        "Background processing connection is assigned separately.",
                    ),
                    *enabled,
                    AiAction::Toggle("enabled"),
                ))
            }
            Editor::Model {
                name,
                model,
                context,
                output,
                draft,
                ..
            } => {
                let wire = &draft.wire;
                form.child(
                    row()
                        .w_full()
                        .flex_wrap()
                        .gap(px(8.))
                        .child(title(18., p.text).child(if draft.id.is_empty() {
                            self.t("添加模型", "Add Model")
                        } else {
                            self.t("编辑模型", "Edit Model")
                        }))
                        .child(fill())
                        .child(self.form_buttons(
                            self.t("保存模型", "Save Model"),
                            AiAction::Save,
                        )),
                )
                .child(
                    row()
                        .flex_wrap()
                        .items_end()
                        .gap(px(14.))
                        .child(self.field(self.t("显示名称", "Display Name"), name, false))
                        .child(self.field(self.t("模型 ID", "Model ID"), model, false)),
                )
                .child(
                    row()
                        .flex_wrap()
                        .items_end()
                        .gap(px(14.))
                        .child(self.field(
                            self.t("上下文窗口 · Token", "Context Window (tokens)"),
                            context,
                            false,
                        ))
                        .child(self.field(
                            self.t("最大输出 · Token", "Max Output (tokens)"),
                            output,
                            false,
                        )),
                )
                .child(
                    title(13., p.text)
                        .child(self.t("Chat Completions 参数格式", "Chat Completions Protocol")),
                )
                .child(row().gap(px(6.)).flex_wrap().children(
                    [
                        ("compatible", self.t("通用兼容", "Standard Compatible")),
                        ("reasoning", "Reasoning Effort"),
                        ("deepseek", self.t("DeepSeek 思考", "DeepSeek Thinking")),
                    ]
                    .into_iter()
                    .map(|(id, label)| {
                        self.button(id, label, Act::Ai(AiAction::Wire(id)), id == wire)
                    }),
                ))
                .child(type_size(12., p.muted).child(match wire.as_str() {
                    "deepseek" => self.t(
                        "发送 thinking 与 reasoning_effort。使用工具时按协议回传本轮思考内容。",
                        "Sends thinking and reasoning_effort parameters, preserving reasoning traces during tool calls.",
                    ),
                    "reasoning" => self.t(
                        "发送 reasoning_effort（none / low / medium / high）与 max_completion_tokens。",
                        "Sends reasoning_effort (none / low / medium / high) and max_completion_tokens.",
                    ),
                    _ => self.t(
                        "只发送通用参数，使用 max_tokens，不追加思考字段。",
                        "Sends standard parameters with max_tokens and no reasoning fields.",
                    ),
                }))
                .when(wire != "compatible", |e| {
                    e.child(title(13., p.text).child(self.t(
                        "选择此模型支持的思考档位",
                        "Supported Reasoning Levels",
                    )))
                    .child(row().gap(px(6.)).flex_wrap().children(
                        wire_levels(wire).iter().enumerate().map(|(i, &level)| {
                            let selected = draft.levels.iter().any(|v| v == level);
                            press(("allow-effort", i), Act::Ai(AiAction::Allowed(level)), self.cx)
                                .h(px(28.))
                                .px(px(11.))
                                .flex()
                                .items_center()
                                .rounded(px(7.))
                                .border_1()
                                .border_color(rgb(if selected { p.accent } else { p.line }))
                                .bg(rgb(if selected { p.wash } else { p.soft }))
                                .text_size(px(12.5))
                                .font_weight(if selected {
                                    FontWeight::MEDIUM
                                } else {
                                    FontWeight::NORMAL
                                })
                                .text_color(rgb(if selected { p.accent } else { p.muted }))
                                .child(effort_label_for(locale, level))
                        }),
                    ))
                })
                .child(self.ai_toggle(
                    "model-tools",
                    self.t("支持工具调用", "Supports Tool Calling"),
                    self.t(
                        "纸燕需要使用工具读取资料和提交带出处的答案。",
                        "Siftark uses tool calling to read clips and return cited answers.",
                    ),
                    draft.tools,
                    AiAction::Toggle("tools"),
                ))
                .child(self.ai_toggle(
                    "model-enabled",
                    self.t("在对话中启用", "Enable for Chat"),
                    "",
                    draft.enabled,
                    AiAction::Toggle("enabled"),
                ))
            }
            Editor::Confirm { mid, background } => {
                let Some((s, m)) = self.d.book().find(mid) else {
                    return form.child(self.form_buttons(self.t("返回", "Back"), AiAction::Close));
                };
                form.child(title(18., p.text).child(if *background {
                    self.t("更改后台整理模型", "Assign Background Model")
                } else {
                    self.t("测试模型", "Test Model")
                }))
                .child(title(14., p.ink).child(format!("{} · {}", s.name, m.model)))
                .child(type_size(13., p.muted).child(s.url.clone()))
                .child(type_size(14., p.ink).child(if *background {
                    self.t(
                        "已授权的获取、摘要、翻译和后续整理会使用这条连接。可能发送收藏文本并产生费用。以后修改对话设置不会自动改变这项选择。",
                        "Approved summaries, translations, and background processing will use this connection. Clip text may be sent and incur API charges. Switching chat models later will not change this.",
                    )
                } else {
                    self.t(
                        "只发送一次固定测试请求，不带收藏、笔记和对话。可能产生一次费用。",
                        "Sends one minimal probe request without any clips, notes, or chat history. May incur a small API fee.",
                    )
                }))
                .child(self.form_buttons(
                    if *background {
                        self.t("用于后台整理", "Use for Background")
                    } else {
                        self.t("发送测试", "Run Test")
                    },
                    AiAction::Apply,
                ))
            }
        }
    }

    fn model_row(&self, i: usize, m: &AiModel) -> Div {
        let b = self.d.book();
        let p = self.p;
        let locale = self.d.locale;
        let label = m
            .levels
            .iter()
            .map(|e| effort_label_for(locale, e))
            .collect::<Vec<_>>()
            .join(" / ");
        let meta_line = match locale {
            UiLocale::ZhCn => format!("上下文 {} · 输出 {} · 思考 {}", m.context, m.output, label),
            UiLocale::EnUs => format!(
                "Context {} · Output {} · Reasoning {}",
                m.context, m.output, label
            ),
        };
        col()
            .gap(px(5.))
            .pt(px(11.))
            .pb(px(9.))
            .border_t_1()
            .border_color(rgb(p.line))
            .child(
                row()
                    .flex_wrap()
                    .gap(px(6.))
                    .child(title(14., p.text).truncate().child(m.name.clone()))
                    .when(!m.enabled, |e| {
                        e.child(self.pill(self.t("已停用", "Disabled"), p.muted, p.soft))
                    })
                    .when(!m.tools, |e| {
                        e.child(self.pill(self.t("不支持工具", "No tools"), p.amber, p.soft))
                    })
                    .when(m.id == b.default, |e| {
                        e.child(self.pill(self.t("新对话默认", "Default"), p.accent, p.wash))
                    })
                    .child(fill())
                    .child(self.icon(
                        ("edit-model", i),
                        "pencil",
                        self.t("编辑模型", "Edit model"),
                        Act::Ai(AiAction::EditModel(m.id.clone())),
                    )),
            )
            .child(type_size(12.5, p.muted).child(m.model.clone()))
            .child(type_size(12., p.muted).child(meta_line))
            .child(
                row()
                    .mt(px(4.))
                    .gap(px(6.))
                    .flex_wrap()
                    .child(self.button(
                        ("test-model", i),
                        self.t("测试", "Test"),
                        Act::Ai(AiAction::Test(m.id.clone())),
                        false,
                    ))
                    .when(m.id != b.default, |e| {
                        e.child(self.button(
                            ("default-model", i),
                            self.t("设为默认", "Set Default"),
                            Act::Command(
                                "select_default",
                                json!({"version":b.revision,"mid":m.id,"background":false}),
                            ),
                            false,
                        ))
                    })
                    .child(self.button(
                        ("assign-model", i),
                        self.t("用于后台整理", "Use for Background"),
                        Act::Ai(AiAction::Background(m.id.clone())),
                        false,
                    ))
                    .when_some(self.d.supplier(), |r, s| {
                        let pending_key = PendingDelete::Model {
                            revision: b.revision.clone(),
                            pid: s.id.clone(),
                            mid: m.id.clone(),
                        };
                        if is_pending_delete(&pending_key) {
                            let rev = b.revision.clone();
                            let pid = s.id.clone();
                            let mid = m.id.clone();
                            r.child(self.local_button(
                                ("confirm-delete-model", i),
                                self.t("确认删除", "Confirm Delete"),
                                true,
                                move |desk, w, cx| {
                                    set_pending_delete(None);
                                    desk.act(
                                        Act::Command(
                                            "delete_model",
                                            json!({"version": rev, "pid": pid, "mid": mid}),
                                        ),
                                        w,
                                        cx,
                                    );
                                },
                            ))
                            .child(self.local_button(
                                ("cancel-delete-model", i),
                                self.t("取消", "Cancel"),
                                false,
                                |_, _, _| set_pending_delete(None),
                            ))
                        } else {
                            let key = pending_key;
                            r.child(self.local_button(
                                ("delete-model", i),
                                self.t("删除", "Delete"),
                                false,
                                move |_, _, _| set_pending_delete(Some(key.clone())),
                            ))
                        }
                    }),
            )
    }

    pub(super) fn models_page(&self) -> Div {
        let d = self.d;
        if let Some(editor) = &d.ai.editor {
            return self.ai_editor(editor);
        }
        let b = d.book();
        let p = self.p;
        let locale = d.locale;
        let current = d.supplier();
        let nav =
            col()
                .gap(px(4.))
                .p(px(8.))
                .bg(rgb(p.side))
                .rounded(px(12.))
                .when(!self.compact, |e| e.w(px(168.)).flex_shrink_0())
                .children(b.providers.iter().enumerate().map(|(i, s)| {
                    let selected = current.is_some_and(|c| c.id == s.id);
                    press(
                        ("provider", i),
                        Act::Ai(AiAction::Provider(s.id.clone())),
                        self.cx,
                    )
                    .flex()
                    .items_center()
                    .rounded(px(8.))
                    .gap(px(9.))
                    .p(px(10.))
                    .when(selected, |e| e.bg(rgb(p.paper)).shadow_sm())
                    .hover(move |e| e.bg(rgb(p.hover)))
                    .child(div().size(px(7.)).rounded_full().flex_shrink_0().bg(rgb(
                        if !s.enabled {
                            p.hint
                        } else if s.has_key || s.allow_local_http {
                            p.good
                        } else {
                            p.amber
                        },
                    )))
                    .child(
                        type_size(13.5, if selected { p.accent } else { p.ink })
                            .truncate()
                            .child(s.name.clone()),
                    )
                }));
        col()
            .gap(px(14.))
            .child(
                row()
                    .flex_wrap()
                    .gap(px(9.))
                    .child(title(18., p.text).child(self.t("模型连接", "Providers & Models")))
                    .child(fill())
                    .child(self.button(
                        "add-provider",
                        self.t("＋ 添加供应商", "+ Add Provider"),
                        Act::Ai(AiAction::EditProvider(String::new())),
                        true,
                    )),
            )
            .when(current.is_none(), |e| {
                e.child(self.empty(
                    "sliders-horizontal",
                    self.t("还没有模型连接", "No providers configured"),
                    self.t(
                        "先添加兼容 Chat Completions 的供应商，再填写模型 ID。",
                        "Add a Chat Completions compatible provider first, then register your models.",
                    ),
                ))
            })
            .when_some(current, |e, s| {
                let pending_prov = PendingDelete::Provider {
                    revision: b.revision.clone(),
                    pid: s.id.clone(),
                };
                let models_heading = match locale {
                    UiLocale::ZhCn => format!("模型   {}", s.models.len()),
                    UiLocale::EnUs => format!("Models  {}", s.models.len()),
                };
                e.child(
                    div()
                        .flex()
                        .w_full()
                        .min_w_0()
                        .items_start()
                        .gap(px(16.))
                        .when(self.compact, |e| e.flex_col().items_stretch())
                        .child(nav)
                        .child(
                            col()
                                .flex_1()
                                .gap(px(8.))
                                .p(px(16.))
                                .rounded(px(12.))
                                .border_1()
                                .border_color(rgb(p.line))
                                .child(
                                    row()
                                        .w_full()
                                        .flex_wrap()
                                        .gap(px(6.))
                                        .child(title(17., p.text).truncate().child(s.name.clone()))
                                        .child(fill())
                                        .child(self.button(
                                            "edit-provider",
                                            self.t("编辑连接", "Edit"),
                                            Act::Ai(AiAction::EditProvider(s.id.clone())),
                                            false,
                                        ))
                                        .map(|r| {
                                            if is_pending_delete(&pending_prov) {
                                                let rev = b.revision.clone();
                                                let pid = s.id.clone();
                                                r.child(self.local_button(
                                                    "confirm-delete-provider",
                                                    self.t("确认删除", "Confirm Delete"),
                                                    true,
                                                    move |desk, w, cx| {
                                                        set_pending_delete(None);
                                                        desk.act(
                                                            Act::Command(
                                                                "delete_provider",
                                                                json!({"version": rev, "pid": pid}),
                                                            ),
                                                            w,
                                                            cx,
                                                        );
                                                    },
                                                ))
                                                .child(self.local_button(
                                                    "cancel-delete-provider",
                                                    self.t("取消", "Cancel"),
                                                    false,
                                                    |_, _, _| set_pending_delete(None),
                                                ))
                                            } else {
                                                let key = pending_prov;
                                                r.child(self.local_button(
                                                    "delete-provider",
                                                    self.t("删除供应商", "Delete"),
                                                    false,
                                                    move |_, _, _| {
                                                        set_pending_delete(Some(key.clone()))
                                                    },
                                                ))
                                            }
                                        }),
                                )
                                .child(type_size(13., p.muted).child(s.url.clone()))
                                .child(
                                    type_size(
                                        12.5,
                                        if (s.has_key || s.allow_local_http) && s.enabled {
                                            p.good
                                        } else {
                                            p.amber
                                        },
                                    )
                                    .child(if !s.enabled {
                                        self.t("对话已停用", "Disabled for chat")
                                    } else if s.has_key {
                                        self.t(
                                            "已绑定密钥 · Chat Completions",
                                            "API key bound · Chat Completions",
                                        )
                                    } else if s.allow_local_http {
                                        self.t(
                                            "本机回环服务 · Chat Completions",
                                            "Local loopback · Chat Completions",
                                        )
                                    } else {
                                        self.t(
                                            "未绑定密钥 · 请编辑连接",
                                            "API key missing · Edit connection",
                                        )
                                    }),
                                )
                                .child(
                                    row()
                                        .w_full()
                                        .flex_wrap()
                                        .gap(px(6.))
                                        .mt(px(9.))
                                        .child(title(14., p.text).child(models_heading))
                                        .child(fill())
                                        .child(self.button(
                                            "add-model",
                                            self.t("＋ 添加模型", "+ Add Model"),
                                            Act::Ai(AiAction::EditModel(String::new())),
                                            false,
                                        )),
                                )
                                .children(
                                    s.models
                                        .iter()
                                        .enumerate()
                                        .map(|(i, m)| self.model_row(i, m)),
                                ),
                        ),
                )
            })
            .child(type_size(12., p.muted).child(self.t(
                "模型和思考强度可在输入框切换。只有明确指定后，后台整理才会更换连接。",
                "Switch chat models and reasoning effort directly in the composer. Background processing only changes when explicitly assigned.",
            )))
    }
}

#[cfg(test)]
mod tests {
    use super::{PendingDelete, bundled_siftark_cmd, is_pending_delete, set_pending_delete};

    #[test]
    fn pending_delete_requires_exact_revision_and_target_match() {
        set_pending_delete(None);
        let target = PendingDelete::Provider {
            revision: "rev-1".into(),
            pid: "p1".into(),
        };
        assert!(!is_pending_delete(&target));
        set_pending_delete(Some(target.clone()));
        assert!(is_pending_delete(&target));
        assert!(!is_pending_delete(&PendingDelete::Provider {
            revision: "rev-2".into(),
            pid: "p1".into(),
        }));
        assert!(!is_pending_delete(&PendingDelete::Model {
            revision: "rev-1".into(),
            pid: "p1".into(),
            mid: "m1".into(),
        }));
        set_pending_delete(None);
        assert!(!is_pending_delete(&target));
    }

    #[test]
    fn bundled_cmd_is_cached_and_non_empty() {
        let first = bundled_siftark_cmd();
        let second = bundled_siftark_cmd();
        assert!(!first.is_empty());
        assert!(std::ptr::eq(first, second));
    }
}
