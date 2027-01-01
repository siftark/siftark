//! AI preferences are rendered in the current GPUI window.
use super::*;
use gpui_component::input::{InputContentType, InputState};

impl Ui<'_, '_> {
    pub(super) fn ai_toggle(
        &self,
        id: impl Into<ElementId>,
        name: &str,
        hint: &str,
        on: bool,
        action: AiAction,
    ) -> Stateful<Div> {
        let p = self.p;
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
                    .bg(rgb(if on { p.accent } else { p.hint }))
                    .when(on, |d| d.justify_end())
                    .child(div().size(px(15.)).rounded_full().bg(rgb(p.paper))),
            )
    }
    pub(super) fn ai_tabs(&self) -> Div {
        let t = self.d.ai.tab;
        row()
            .gap(px(7.))
            .flex_wrap()
            .child(self.button(
                "tab-models",
                "供应商与模型",
                Act::Ai(AiAction::Tab(AiTab::Models)),
                t == AiTab::Models,
            ))
            .child(self.button(
                "tab-rules",
                "Agent 权限",
                Act::Ai(AiAction::Tab(AiTab::Rules)),
                t == AiTab::Rules,
            ))
            .child(self.button(
                "tab-transcription",
                "视频与转写",
                Act::Ai(AiAction::Tab(AiTab::Transcription)),
                t == AiTab::Transcription,
            ))
            .child(self.button(
                "tab-general",
                "资料库与 MCP",
                Act::Ai(AiAction::Tab(AiTab::General)),
                t == AiTab::General,
            ))
            .child(self.button(
                "tab-usage",
                "用量与限制",
                Act::Ai(AiAction::Tab(AiTab::Usage)),
                t == AiTab::Usage,
            ))
    }

    pub(super) fn general_page(&self) -> Div {
        let p = self.p;
        let root_display = if self.d.nav.features.library_root.is_empty() {
            "~/Documents/Siftark Library".to_owned()
        } else {
            self.d.nav.features.library_root.clone()
        };
        let bundled_cmd = std::env::current_exe()
            .ok()
            .and_then(|exe| {
                exe.ancestors()
                    .nth(2)
                    .map(|p| p.join("Resources/bin/siftark"))
            })
            .filter(|p| p.is_file())
            .map(|p| p.to_string_lossy().into_owned())
            .unwrap_or_else(|| "siftark".to_owned());
        let cmd_json = serde_json::to_string(&bundled_cmd).unwrap_or_else(|_| "\"siftark\"".into());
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
                path_hint: "终端命令".into(),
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
        col()
            .gap(px(16.))
            .mt(px(5.))
            .child(
                col()
                    .rounded(px(12.))
                    .bg(rgb(p.soft))
                    .p(px(16.))
                    .gap(px(10.))
                    .child(
                        row()
                            .gap(px(8.))
                            .items_center()
                            .child(glyph("folder", 16., p.accent))
                            .child(title(15., p.text).child("资料库目录")),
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
                                "更改资料库目录",
                                Act::ChooseLibraryRoot,
                                false,
                            ))
                            .when(self.d.in_session_sample, |r| {
                                r.child(self.button(
                                    "settings-exit-sample",
                                    "返回我的资料库",
                                    Act::ExitSampleVault,
                                    true,
                                ))
                            })
                            .when(!self.d.sample, |r| {
                                r.child(self.button(
                                    "settings-sample-vault",
                                    "体验内置示例库",
                                    Act::OpenSampleVault,
                                    false,
                                ))
                            }),
                    ),
            )
            .child(
                col()
                    .rounded(px(12.))
                    .bg(rgb(p.soft))
                    .p(px(16.))
                    .gap(px(8.))
                    .child(
                        row()
                            .gap(px(8.))
                            .items_center()
                            .child(glyph("sparkles", 16., p.accent))
                            .child(title(15., p.text).child("本地语义搜索模型"))
                            .child(fill())
                            .when_some(self.d.embedding_status.as_ref(), |r, st| {
                                let ready = st.installed || st.mode == "hybrid";
                                r.child(
                                    type_size(12., if ready { p.good } else { p.muted })
                                        .child(if ready {
                                            "本地混合检索已就绪"
                                        } else {
                                            "当前仅关键词检索 (FTS5)"
                                        }),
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
                                format!("未下载 {}（{sz}），关键词检索仍可完整离线使用。", st.model)
                            }
                        } else {
                            "支持按需下载离线多语言语义模型（约 1.2 GB），不强制内置进安装包。".to_owned()
                        },
                    ))
                    .when_some(
                        self.d.embedding_status.as_ref().filter(|st| st.job.active),
                        |e, st| {
                            let pct = (st.job.percent as f32 / 100.).clamp(0.04, 1.0);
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
                                                    "{}{} {}%",
                                                    if st.job.kind == "reindex" {
                                                        "重建索引"
                                                    } else {
                                                        "下载模型"
                                                    },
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
                                                "取消",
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
                                Some(format!("上次任务失败：{err}"))
                            } else if st.job.cancelled {
                                Some("上次下载已取消，可随时重试。".to_owned())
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
                                Input::new(&self.d.hf_endpoint_input)
                                    .aria_label("可选镜像地址"),
                            )
                            .child(row().gap(px(8.)).child(self.button(
                                "download-embeddings",
                                "按需下载语义模型（~1.2 GB）",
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
                            e.child(row().gap(px(8.)).child(self.button(
                                "reindex-embeddings",
                                "重建语义索引",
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
                                .gap(px(8.))
                                .items_center()
                                .child(glyph("archive", 16., p.accent))
                                .child(title(15., p.text).child("本机备份与恢复")),
                        )
                        .child(type_size(12.5, p.muted).child(
                            "一键生成一致性备份（含数据库、正文与附件校验），恢复只写入全新的空目录，不会覆盖当前资料库。不含 API 密钥。",
                        ))
                        .when_some(self.d.backup_status.as_ref(), |r, msg| {
                            r.child(type_size(12.5, p.ink).child(msg.clone()))
                        })
                        .child(
                            row()
                                .flex_wrap()
                                .gap(px(8.))
                                .child(self.button(
                                    "backup-create",
                                    "立即备份…",
                                    Act::BackupCreate,
                                    false,
                                ))
                                .child(self.button(
                                    "backup-verify",
                                    "校验备份…",
                                    Act::BackupVerify,
                                    false,
                                ))
                                .child(self.button(
                                    "backup-restore",
                                    "恢复到新目录…",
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
                            .gap(px(8.))
                            .items_center()
                            .child(glyph("plug", 16., p.accent))
                            .child(title(15., p.text).child("连接 AI 助手 (MCP)")),
                    )
                    .child(type_size(12.5, p.muted).child(
                        "一键复制对应客户端的配置，即可在 Claude Desktop、Claude Code、Cursor 或 Codex 中直接检索纸燕资料库。",
                    ))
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
                        e.when(!client.path_hint.is_empty(), |e| {
                            e.child(
                                type_size(12., p.hint)
                                    .font_family("Menlo")
                                    .child(format!("配置位置：{}", client.path_hint)),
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
                            format!("复制 {} 配置", client.name),
                            Act::Copy(client.snippet.clone()),
                            true,
                        )))
                    }),
            )
    }
    pub(super) fn transcription_page(&self) -> Div {
        let p = self.p;
        let Some(cfg) = self.d.tx_settings.as_ref() else {
            return col()
                .gap(px(10.))
                .mt(px(5.))
                .child(title(18., p.text).child("视频与转写"))
                .child(type_size(13., p.muted).child("正在读取转写设置…"));
        };
        let is_local = cfg.endpoint_mode == "local";
        let asr_platforms = &self.d.nav.features.asr_platforms;
        col()
            .gap(px(12.))
            .mt(px(5.))
            .child(title(18., p.text).child("视频与转写"))
            .child(
                col()
                    .rounded(px(12.))
                    .bg(rgb(p.soft))
                    .p(px(14.))
                    .gap(px(8.))
                    .child(
                        row()
                            .gap(px(8.))
                            .items_center()
                            .child(title(14., p.text).child("本机转写服务"))
                            .child(fill())
                            .child(type_size(
                                12.,
                                if is_local { p.good } else { p.amber },
                            ).child(if is_local {
                                "回环地址"
                            } else {
                                "非本机地址"
                            })),
                    )
                    .child(type_size(12.5, p.muted).child(if cfg.endpoint.is_empty() {
                        "尚未配置".to_owned()
                    } else {
                        cfg.endpoint.clone()
                    }))
                    .when(!self.d.sample, |e| {
                        e.child(
                            col()
                                .gap(px(6.))
                                .pt(px(4.))
                                .child(
                                    Input::new(&self.d.tx_endpoint_input)
                                        .aria_label("转写服务地址"),
                                )
                                .child(
                                    Input::new(&self.d.tx_key_input)
                                        .aria_label("转写服务 API Key")
                                        .content_type(InputContentType::Password),
                                )
                                .child(row().justify_end().child(self.button(
                                    "save-asr-endpoint",
                                    "保存服务地址",
                                    Act::SaveAsrEndpoint,
                                    false,
                                ))),
                        )
                    })
                    .when(self.d.tx_dirty, |e| {
                        e.child(
                            type_size(12., p.amber)
                                .child("有未保存的转写设置修改，请点击下方「保存转写设置」。"),
                        )
                    })
                    .when(cfg.endpoint_drifted, |e| {
                        e.child(
                            type_size(12., p.error)
                                .child("检测到转写地址变化，之前的自动授权已停用。"),
                        )
                    })
                    .child(
                        row()
                            .gap(px(8.))
                            .items_center()
                            .child(self.button(
                                "probe-local-asr",
                                "检测本机服务",
                                Act::Ai(AiAction::ProbeAsr),
                                false,
                            ))
                            .when_some(self.d.tx_probe.as_ref(), |r, probe| {
                                r.child(
                                    type_size(
                                        12.,
                                        if probe.reachable { p.good } else { p.muted },
                                    )
                                    .flex_1()
                                    .child(probe.message.clone()),
                                )
                            }),
                    ),
            )
            .child(self.ai_toggle(
                "tx-auto-enabled",
                "自动本地转写（默认关闭）",
                "仅对开启后新增的无字幕视频生效，绝不回扫历史收藏，也不改为云端转写。",
                cfg.enabled,
                AiAction::TxToggle("enabled"),
            ))
            .children(asr_platforms.iter().enumerate().map(|(i, plat)| {
                let on = cfg.platforms.iter().any(|x| x == &plat.id);
                let label = format!("允许自动处理 {} 视频", plat.title);
                self.ai_toggle(
                    ("tx-platform", i),
                    &label,
                    "有平台字幕时自动跳过；无字幕时才会用本机服务转写。",
                    on,
                    AiAction::TxPlatform(plat.id.clone()),
                )
            }))
            .child(self.ai_toggle(
                "tx-allow-fetch",
                "允许自动联网获取音频",
                "本机转写推理不联网，但获取在线视频音频轨需要联网。",
                cfg.allow_audio_fetch,
                AiAction::TxToggle("allow_audio_fetch"),
            ))
            .child(self.ai_toggle(
                "tx-include-imports",
                "允许自动处理本地导入视频",
                "独立授权，默认关闭。",
                cfg.include_imports,
                AiAction::TxToggle("include_imports"),
            ))
            .child(self.ai_toggle(
                "tx-keep-audio",
                "长期保留下载的音频",
                "默认关闭：转写完成后自动清理本次临时音频。",
                cfg.keep_audio,
                AiAction::TxToggle("keep_audio"),
            ))
            .child(
                row()
                    .gap(px(8.))
                    .items_center()
                    .flex_wrap()
                    .child(type_size(13., p.ink).child("单条时长上限"))
                    .child(fill())
                    .children(
                        [
                            (None, "不限"),
                            (Some(15), "15 分钟"),
                            (Some(30), "30 分钟"),
                            (Some(60), "60 分钟"),
                        ]
                        .into_iter()
                        .map(|(val, label)| {
                            self.button(
                                label,
                                label,
                                Act::Ai(AiAction::TxMaxDuration(val)),
                                cfg.max_duration_minutes == val,
                            )
                        }),
                    ),
            )
            .child(
                row()
                    .pt(px(8.))
                    .justify_end()
                    .child(self.button(
                        "save-tx-settings",
                        "保存转写设置",
                        Act::Ai(AiAction::TxSave),
                        true,
                    )),
            )
            .child(
                type_size(12., p.muted)
                    .pt(px(8.))
                    .border_t_1()
                    .border_color(rgb(p.line))
                    .child("全局默认权限（asr）始终保持关闭；自动策略只在上述勾选范围内生效，且随时关闭即停止后续任务。"),
            )
    }
    pub(super) fn rules_page(&self) -> Div {
        let p = self.p;
        let b = self.d.book();
        col()
            .gap(px(9.))
            .mt(px(5.))
            .child(title(18., p.text).child("允许 AI 做什么"))
            .child(
                type_size(13., p.muted)
                    .child("关闭的权限无法在对话中使用。联网、笔记和计算每次提问单独确认。"),
            )
            .children(
                [
                    (
                        "cloud",
                        "允许云端处理",
                        "允许将问题与相关文本交给公网云端模型（本机回环 Ollama / LM Studio / oMLX 无需此开关）。",
                        b.cloud,
                    ),
                    (
                        "web",
                        "联网补充",
                        "可搜索或读取公开网页。关闭后仍可使用已授权的云端模型。",
                        b.web,
                    ),
                    (
                        "notes",
                        "个人笔记",
                        "仅限所选资料范围内的个人记录，默认不随问题发送。",
                        b.notes,
                    ),
                    (
                        "calc",
                        "隔离计算",
                        "只在独立的临时环境中处理文本和计算。",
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
                        .child(title(16., p.text).child("联网搜索服务（可选）"))
                        .child(type_size(12.5, p.muted).child(
                            "仅在开启「联网补充」且提问时使用。留空或关闭则使用默认环境配置。",
                        ))
                        .child(row().flex_wrap().gap(px(6.)).children(
                            [
                                ("", "不指定"),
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
                                    .aria_label("SearXNG 地址"),
                            )
                        })
                        .when(
                            matches!(self.d.search_provider.as_str(), "tavily" | "brave"),
                            |r| {
                                let key_hint = self.d.search_settings.as_ref().map(|s| {
                                    if s.has_key {
                                        if !s.env_var.is_empty() {
                                            format!("已检测到密钥（环境变量 {}）。", s.env_var)
                                        } else if s.key_source == "secret_store" {
                                            "已在本机安全存储中配置密钥（留空保留原值）。".into()
                                        } else {
                                            format!("已配置密钥（来源：{}）。", s.key_source)
                                        }
                                    } else {
                                        "尚未配置 API Key。".into()
                                    }
                                });
                                r.when_some(key_hint, |col_el, hint| {
                                    col_el.child(type_size(12., p.muted).child(hint))
                                })
                                .child(
                                    Input::new(&self.d.search_key_input)
                                        .aria_label("搜索服务 API Key")
                                        .content_type(InputContentType::Password),
                                )
                            },
                        )
                        .child(row().justify_end().child(self.button(
                            "save-search-settings",
                            "保存搜索设置",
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
                    .child("视频转写与画面理解仍需独立授权。此处的开关不会改变这些权限。"),
            )
    }
    fn field(&self, label: &'static str, input: &Entity<InputState>, password: bool) -> Div {
        col()
            .flex_1()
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
            .gap(px(9.))
            .justify_end()
            .child(self.button("cancel-editor", "取消", Act::Ai(AiAction::Close), false))
            .child(self.button(
                "save-editor",
                if self.d.busy() {
                    "处理中…"
                } else {
                    confirm
                },
                Act::Ai(action),
                true,
            ))
    }

    fn ai_editor(&self, editor: &Editor) -> Div {
        let p = self.p;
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
                        .gap(px(8.))
                        .child(title(18., p.text).child(if id.is_empty() {
                            "添加供应商"
                        } else {
                            "编辑供应商"
                        }))
                        .child(fill())
                        .child(self.form_buttons("保存供应商", AiAction::Save)),
                )
                .child(
                    row()
                        .flex_wrap()
                        .gap(px(6.))
                        .child(type_size(12.5, p.muted).child("本地模型快速填充："))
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
                .child(self.field("供应商名称", name, false))
                .child(self.field("接口地址 · Base URL", url, false))
                .child(type_size(12., p.muted).child(if *allow_local_http {
                    "仅允许本机回环 HTTP（127.0.0.1 / localhost / [::1]），自动追加 /chat/completions。本机服务可留空 API Key。"
                } else {
                    "使用公网 HTTPS 地址，自动追加 /chat/completions。更改地址后需重新绑定密钥。"
                }))
                .child(self.ai_toggle(
                    "allow-local-http",
                    "允许本机回环 HTTP（Ollama / LM Studio / oMLX）",
                    "仅放行 127.0.0.1 / localhost，仍严格禁止局域网与公网明文 HTTP。",
                    *allow_local_http,
                    AiAction::Toggle("allow_local_http"),
                ))
                .child(self.field(
                    if bound {
                        "API Key · 留空保留现有密钥"
                    } else if *allow_local_http {
                        "API Key（本地模型可选）"
                    } else {
                        "API Key"
                    },
                    key,
                    true,
                ))
                .when(bound, |e| {
                    e.child(self.ai_toggle(
                        "unbind",
                        "解除密钥绑定",
                        "不会删除本机凭证文件。",
                        *unbind,
                        AiAction::Toggle("unbind"),
                    ))
                })
                .child(self.ai_toggle(
                    "provider-enabled",
                    "在对话中启用",
                    "后台整理的连接单独指定。",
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
                        .gap(px(8.))
                        .child(title(18.,p.text).child(if draft.id.is_empty(){"添加模型"}else{"编辑模型"}))
                        .child(fill())
                        .child(self.form_buttons("保存模型",AiAction::Save)),
                )
                    .child(row().items_end().gap(px(14.))
                        .child(self.field("显示名称",name,false))
                        .child(self.field("模型 ID",model,false)))
                    .child(row().items_end().gap(px(14.))
                        .child(self.field("上下文窗口 · Token",context,false))
                        .child(self.field("最大输出 · Token",output,false)))
                    .child(title(13.,p.text).child("Chat Completions 参数格式"))
                    .child(row().gap(px(6.)).flex_wrap().children([
                        ("compatible","通用兼容"),("reasoning","Reasoning Effort"),("deepseek","DeepSeek 思考")
                    ].into_iter().map(|(id,label)|self.button(id,label,Act::Ai(AiAction::Wire(id)),id==wire))))
                    .child(type_size(12.,p.muted).child(match wire.as_str(){
                        "deepseek"=>"发送 thinking 与 reasoning_effort。使用工具时按协议回传本轮思考内容。",
                        "reasoning"=>"发送 reasoning_effort（none / low / medium / high）与 max_completion_tokens。",
                        _=>"只发送通用参数，使用 max_tokens，不追加思考字段。",
                    }))
                    .when(wire!="compatible",|e|e
                        .child(title(13.,p.text).child("选择此模型支持的思考档位"))
                        .child(row().gap(px(6.)).flex_wrap().children(wire_levels(wire).iter().enumerate().map(|(i,&level)|{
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
                                .font_weight(if selected { FontWeight::MEDIUM } else { FontWeight::NORMAL })
                                .text_color(rgb(if selected { p.accent } else { p.muted }))
                                .child(effort_label(level))
                        }))))
                    .child(self.ai_toggle("model-tools","支持工具调用","纸燕需要使用工具读取资料和提交带出处的答案。",draft.tools,AiAction::Toggle("tools")))
                    .child(self.ai_toggle("model-enabled","在对话中启用","",draft.enabled,AiAction::Toggle("enabled")))
            }
            Editor::Confirm { mid, background } => {
                let Some((s, m)) = self.d.book().find(mid) else {
                    return form.child(self.form_buttons("返回", AiAction::Close));
                };
                form.child(title(18.,p.text).child(if *background{"更改后台整理模型"}else{"测试模型"}))
                    .child(title(14.,p.ink).child(format!("{} · {}",s.name,m.model)))
                    .child(type_size(13.,p.muted).child(s.url.clone()))
                    .child(type_size(14.,p.ink).child(if *background{
                        "已授权的获取、摘要、翻译和后续整理会使用这条连接。可能发送收藏文本并产生费用。以后修改对话设置不会自动改变这项选择。"
                    }else{"只发送一次固定测试请求，不带收藏、笔记和对话。可能产生一次费用。"}))
                    .child(self.form_buttons(if *background{"用于后台整理"}else{"发送测试"},AiAction::Apply))
            }
        }
    }

    fn model_row(&self, i: usize, m: &AiModel) -> Div {
        let b = self.d.book();
        let p = self.p;
        let label = m
            .levels
            .iter()
            .map(|e| effort_label(e))
            .collect::<Vec<_>>()
            .join(" / ");
        col()
            .gap(px(5.))
            .pt(px(11.))
            .pb(px(9.))
            .border_t_1()
            .border_color(rgb(p.line))
            .child(
                row()
                    .gap(px(6.))
                    .child(title(14., p.text).truncate().child(m.name.clone()))
                    .when(!m.enabled, |e| {
                        e.child(self.pill("已停用", p.muted, p.soft))
                    })
                    .when(!m.tools, |e| {
                        e.child(self.pill("不支持工具", p.amber, p.soft))
                    })
                    .when(m.id == b.default, |e| {
                        e.child(self.pill("新对话默认", p.accent, p.wash))
                    })
                    .child(fill())
                    .child(self.icon(
                        ("edit-model", i),
                        "pencil",
                        "编辑模型",
                        Act::Ai(AiAction::EditModel(m.id.clone())),
                    )),
            )
            .child(type_size(12.5, p.muted).child(m.model.clone()))
            .child(type_size(12., p.muted).child(format!(
                "上下文 {} · 输出 {} · 思考 {}",
                m.context, m.output, label
            )))
            .child(
                row()
                    .mt(px(4.))
                    .gap(px(6.))
                    .flex_wrap()
                    .child(self.button(
                        ("test-model", i),
                        "测试",
                        Act::Ai(AiAction::Test(m.id.clone())),
                        false,
                    ))
                    .when(m.id != b.default, |e| {
                        e.child(self.button(
                            ("default-model", i),
                            "设为默认",
                            Act::Command(
                                "select_default",
                                json!({"version":b.revision,"mid":m.id,"background":false}),
                            ),
                            false,
                        ))
                    })
                    .child(self.button(
                        ("assign-model", i),
                        "用于后台整理",
                        Act::Ai(AiAction::Background(m.id.clone())),
                        false,
                    ))
                    .when_some(self.d.supplier(), |r, s| {
                        r.child(self.button(
                            ("delete-model", i),
                            "删除",
                            Act::Command(
                                "delete_model",
                                json!({"version": b.revision, "pid": s.id, "mid": m.id}),
                            ),
                            false,
                        ))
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
                    .gap(px(9.))
                    .child(title(18., p.text).child("模型连接"))
                    .child(fill())
                    .child(self.button(
                        "add-provider",
                        "＋ 添加供应商",
                        Act::Ai(AiAction::EditProvider(String::new())),
                        true,
                    )),
            )
            .when(current.is_none(), |e| {
                e.child(self.empty(
                    "sliders-horizontal",
                    "还没有模型连接",
                    "先添加兼容 Chat Completions 的供应商，再填写模型 ID。",
                ))
            })
            .when_some(current, |e, s| {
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
                                        .gap(px(6.))
                                        .child(title(17., p.text).truncate().child(s.name.clone()))
                                        .child(fill())
                                        .child(self.button(
                                            "edit-provider",
                                            "编辑连接",
                                            Act::Ai(AiAction::EditProvider(s.id.clone())),
                                            false,
                                        ))
                                        .child(self.button(
                                            "delete-provider",
                                            "删除供应商",
                                            Act::Command(
                                                "delete_provider",
                                                json!({"version": b.revision, "pid": s.id}),
                                            ),
                                            false,
                                        )),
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
                                        "对话已停用"
                                    } else if s.has_key {
                                        "已绑定密钥 · Chat Completions"
                                    } else if s.allow_local_http {
                                        "本机回环服务 · Chat Completions"
                                    } else {
                                        "未绑定密钥 · 请编辑连接"
                                    }),
                                )
                                .child(
                                    row()
                                        .mt(px(9.))
                                        .child(
                                            title(14., p.text)
                                                .child(format!("模型   {}", s.models.len())),
                                        )
                                        .child(fill())
                                        .child(self.button(
                                            "add-model",
                                            "＋ 添加模型",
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
            .child(
                type_size(12., p.muted)
                    .child("模型和思考强度可在输入框切换。只有明确指定后，后台整理才会更换连接。"),
            )
    }
}
