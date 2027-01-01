use super::*;

// Rounded from serialized system instructions and tool definitions in the offline
// model fixture. Retrieval, model-specific tokenization and follow-up tools vary.
const SYSTEM_AND_TOOLS_ESTIMATE: usize = 4_400;

fn estimate(s: &str) -> usize {
    let plain = s.chars().filter(char::is_ascii).count();
    plain.div_ceil(4) + s.chars().count() - plain
}

impl Ui<'_, '_> {
    fn context_parts(&self, m: &AiModel) -> [usize; 5] {
        let d = self.d;
        let draft = estimate(&d.composer.read(self.cx).value());
        let history = d.current_chat().filter(|_| d.use_history()).map_or(0, |c| {
            c.messages
                .iter()
                .rev()
                .take(10)
                .map(|t| estimate(&t.text))
                .sum()
        });
        let original = match d.ask_scope() {
            Some(AskScope::Capture { .. } | AskScope::Session(_)) => d
                .active_article()
                .map(|a| a.docs.iter().map(|block| estimate(&block.text)).sum())
                .unwrap_or(0),
            _ => 0,
        };
        [
            draft,
            history,
            original,
            SYSTEM_AND_TOOLS_ESTIMATE,
            m.output.min(d.book().answer_limit).min(m.context / 2),
        ]
    }

    pub(super) fn model_picker(&self) -> Stateful<Div> {
        let d = self.d;
        let p = self.p;
        let c = d.choice();
        let b = d.book();
        let name = b
            .find(&c.model)
            .map(|(_, m)| m.name.clone())
            .unwrap_or_else(|| {
                if d.chat_ready() {
                    "纸燕助手".into()
                } else if b.providers.is_empty() {
                    "配置 AI".into()
                } else {
                    "选择模型".into()
                }
            });
        let action = if b.providers.is_empty() {
            AiAction::Tab(AiTab::Models)
        } else {
            AiAction::Menu(AiMenu::Models)
        };
        press("model-info", Act::Ai(action), self.cx)
            .flex()
            .min_w_0()
            .items_center()
            .rounded(px(7.))
            .gap(px(6.))
            .px(px(6.))
            .h(px(29.))
            .max_w(relative(if matches!(d.route, Route::Beside(..)) {
                0.82
            } else {
                0.50
            }))
            .when(d.ai.menu == Some(AiMenu::Models), |e| e.bg(rgb(p.wash)))
            .hover(move |s| s.bg(rgb(p.hover)))
            .child(glyph("sliders-horizontal", 14., p.ink))
            .child(title(13., p.text).truncate().child(name))
            .when(
                b.find(&c.model)
                    .is_some_and(|(_, m)| m.wire != "compatible"),
                |e| {
                    e.child(
                        type_size(12., p.muted)
                            .flex_shrink_0()
                            .child(format!("· 思考{}", effort_label(&c.effort))),
                    )
                },
            )
            .child(glyph("chevron-down", 13., p.hint))
    }

    pub(super) fn destination(&self) -> Div {
        let d = self.d;
        let b = d.book();
        let use_vault = d.nav.features.vault_enabled && d.ai.x_vault;
        let vault_lbl = self.vault_label();
        let message = if d.chat_ready() {
            b.find(&d.choice().model)
                .map_or("本机演示".into(), |(p, _)| {
                    format!(
                        "{} 处理问题和{} · {}",
                        p.name,
                        if use_vault && d.ai.notes {
                            format!("原文、笔记、{vault_lbl}")
                        } else if use_vault {
                            format!("原文、{vault_lbl}")
                        } else if d.ai.notes {
                            "原文、笔记".into()
                        } else {
                            "原文".into()
                        },
                        if d.web {
                            "允许联网"
                        } else {
                            "不搜网页"
                        }
                    )
                })
        } else if b.providers.is_empty() {
            "请先添加供应商和模型".into()
        } else if !b.cloud {
            "云端处理已关闭".into()
        } else {
            "请检查模型与密钥".into()
        };
        type_size(11.5, self.p.muted).truncate().child(message)
    }

    pub(super) fn chat_controls(&self, beside: bool) -> impl IntoElement {
        let d = self.d;
        let p = self.p;
        let b = d.book();
        let mut granted = vec![];
        if d.web {
            granted.push("联网");
        }
        if d.ai.notes {
            granted.push("笔记");
        }
        if d.nav.features.vault_enabled && d.ai.x_vault {
            granted.push("X 深度");
        }
        if d.ai.calc {
            granted.push("计算");
        }
        let color = if granted.is_empty() {
            p.muted
        } else {
            p.accent
        };
        let rights = if granted.is_empty() {
            "仅原文".into()
        } else {
            granted.join("·")
        };
        let c = d.choice();
        row()
            .gap(px(5.))
            .w_full()
            .child(
                press(
                    "chat-scope",
                    Act::Ai(AiAction::Menu(AiMenu::Scope)),
                    self.cx,
                )
                .flex()
                .items_center()
                .min_w_0()
                .overflow_hidden()
                .h(px(25.))
                .pr(px(4.))
                .rounded(px(6.))
                .hover(move |s| s.bg(rgb(p.hover)))
                .max_w(relative(if beside { 0.31 } else { 0.42 }))
                .gap(px(5.))
                .pl(px(4.))
                .child(glyph("book-open", 14., p.muted))
                .child(type_size(12., p.muted).truncate().child(if beside {
                    "本篇".into()
                } else {
                    self.scope_name()
                }))
                .audit_landmark("chat-scope"),
            )
            .child(
                press(
                    "chat-rights",
                    Act::Ai(AiAction::Menu(AiMenu::Rights)),
                    self.cx,
                )
                .flex()
                .items_center()
                .min_w_0()
                .overflow_hidden()
                .max_w(relative(if beside { 0.42 } else { 0.46 }))
                .gap(px(5.))
                .px(px(6.))
                .h(px(25.))
                .rounded(px(6.))
                .hover(move |s| s.bg(rgb(p.hover)))
                .child(glyph("shield-check", 14., color))
                .child(type_size(12., color).truncate().child(rights))
                .child(glyph("chevron-down", 12., p.hint))
                .audit_landmark("chat-rights"),
            )
            .child(fill())
            .when_some(b.find(&c.model), |el, (_, m)| {
                let used = self.context_parts(m).iter().sum::<usize>();
                let ratio = if m.context == 0 {
                    0.0
                } else {
                    used as f64 / m.context as f64
                };
                let ink = if ratio > 0.85 { p.amber } else { p.muted };
                el.child(
                    press(
                        "chat-context",
                        Act::Ai(AiAction::Menu(AiMenu::Context)),
                        self.cx,
                    )
                    .flex()
                    .items_center()
                    .flex_shrink_0()
                    .gap(px(6.))
                    .px(px(6.))
                    .h(px(25.))
                    .rounded(px(6.))
                    .hover(move |s| s.bg(rgb(p.hover)))
                    .child(
                        div()
                            .w(px(if beside { 24. } else { 38. }))
                            .h(px(4.))
                            .rounded_full()
                            .bg(rgb(p.line))
                            .child(
                                div()
                                    .h_full()
                                    .rounded_full()
                                    .bg(rgb(p.accent))
                                    .w(relative(ratio.clamp(0.025, 1.) as f32)),
                            ),
                    )
                    .child(type_size(12., ink).child(format!("≈{:.1}%", ratio * 100.)))
                    .tooltip(|w, cx| Tooltip::new("查看上下文估算").build(w, cx)),
                )
            })
            .audit_landmark("chat-controls")
    }

    fn picker_item(
        &self,
        index: usize,
        supplier: &Supplier,
        item: &AiModel,
        selected: bool,
    ) -> Stateful<Div> {
        let p = self.p;
        let label = if !supplier.enabled || !item.enabled {
            "已停用".into()
        } else if !supplier.has_key && !supplier.allow_local_http {
            "未配置密钥".into()
        } else if !item.tools {
            "不支持工具".into()
        } else {
            format!("{}K 上下文", item.context / 1000)
        };
        let take = AiAction::Pick(item.id.clone());
        let ink = if selected { p.accent } else { p.text };
        let hint = format!("{} · {}", supplier.name, label);
        press(("choose-model", index), Act::Ai(take), self.cx)
            .flex()
            .flex_shrink_0()
            .items_center()
            .gap(px(9.))
            .py(px(7.))
            .px(px(9.))
            .rounded(px(9.))
            .when(selected, |e| e.bg(rgb(p.wash)))
            .hover(move |s| s.bg(rgb(p.hover)))
            .child(glyph(
                "layers",
                16.,
                if selected { p.accent } else { p.muted },
            ))
            .child(
                col()
                    .flex_1()
                    .min_w_0()
                    .child(title(13.5, ink).truncate().child(item.name.clone()))
                    .child(type_size(12., p.muted).truncate().child(hint)),
            )
            .when(selected, |e| e.child(glyph("check", 16., p.accent)))
    }

    pub(super) fn chat_menu(&self, menu: AiMenu, beside: bool) -> impl IntoElement {
        let p = self.p;
        let d = self.d;
        let b = d.book();
        let c = d.choice();
        let chosen = b.find(&c.model);
        let head = match menu {
            AiMenu::Models => "选择模型",
            AiMenu::Rights => "本次权限",
            AiMenu::Scope => "资料范围",
            AiMenu::Context => "上下文估算",
            AiMenu::Confirm => "确认本次提问",
        };
        let card = col()
            .id("options-panel")
            .overflow_y_scroll()
            .max_h(px(if beside {
                280.
            } else if self.compact {
                260.
            } else {
                340.
            }))
            .w_full()
            .rounded(px(14.))
            .p(px(11.))
            .gap(px(7.))
            .bg(rgb(p.paper))
            .border_1()
            .border_color(rgb(p.line))
            .shadow_lg()
            .occlude()
            .on_mouse_down_out(self.cx.listener(|s, _, _, cx| {
                s.ai.menu = None;
                s.ai.confirm = None;
                cx.notify();
            }))
            .child(
                row()
                    .flex_shrink_0()
                    .gap(px(8.))
                    .pl(px(5.))
                    .child(title(14., p.text).child(head))
                    .child(fill())
                    .child(
                        press(
                            "manage-ai",
                            Act::Ai(AiAction::Tab(if menu == AiMenu::Rights {
                                AiTab::Rules
                            } else {
                                AiTab::Models
                            })),
                            self.cx,
                        )
                        .child(type_size(12., p.accent).child(
                            if menu == AiMenu::Rights {
                                "权限设置"
                            } else {
                                "管理模型"
                            },
                        )),
                    )
                    .child(self.icon("close-options", "x", "收起", Act::Ai(AiAction::Close))),
            );
        let card = match menu {
            AiMenu::Scope => {
                let (name, detail) = match d.ask_scope() {
                    Some(AskScope::Capture { .. }) => {
                        if let Some(a) = d.active_article() {
                            let date = a
                                .versions
                                .iter()
                                .find(|v| Some(&v.id) == a.capture.as_ref())
                                .and_then(|v| v.date.get(..10))
                                .unwrap_or("当前版本");
                            (
                                a.title.clone(),
                                format!("仅本篇 · {date}。追问沿用此版本。"),
                            )
                        } else {
                            (
                                self.scope_name(),
                                "发送后，对话将沿用这个资料范围。".to_owned(),
                            )
                        }
                    }
                    Some(AskScope::Session(_)) => match d.current_chat() {
                        Some(c) => (c.label.clone(), c.scope_detail.clone()),
                        None => (
                            self.scope_name(),
                            "发送后，对话将沿用这个资料范围。".to_owned(),
                        ),
                    },
                    _ => (
                        self.scope_name(),
                        "发送后，对话将沿用这个资料范围。".to_owned(),
                    ),
                };
                card.child(title(14., p.text).child(name))
                    .child(type_size(13., p.ink).child(detail))
                    .child(
                        type_size(12., p.muted).child("从其他收藏或专题发起新对话，可更换范围。"),
                    )
            }
            AiMenu::Models => {
                let items = b
                    .providers
                    .iter()
                    .flat_map(|s| s.models.iter().map(move |m| (s, m)));
                let mut list = col()
                    .id("model-list")
                    .overflow_y_scroll()
                    .max_h(px(170.))
                    .gap(px(2.))
                    .flex_shrink_0();
                for (i, (supplier, item)) in items.enumerate() {
                    list = list.child(self.picker_item(i, supplier, item, item.id == c.model));
                }
                if b.providers.iter().all(|s| s.models.is_empty()) {
                    list = list.child(type_size(13., p.muted).child("请先添加模型。"));
                }
                card.child(list).when_some(chosen, |card, (_, m)| {
                    if m.wire == "compatible" {
                        return card.child(
                            type_size(12., p.muted)
                                .child("通用兼容模式沿用模型默认设置，不发送思考参数。"),
                        );
                    }
                    let hint = if m.levels.len() == 1 {
                        "固定档位"
                    } else {
                        "仅当前对话"
                    };
                    let levels = m.levels.iter().enumerate().map(|(i, level)| {
                        let selected = *level == c.effort;
                        let ink = if selected { p.accent } else { p.muted };
                        press(
                            ("effort", i),
                            Act::Ai(AiAction::Level(level.clone())),
                            self.cx,
                        )
                        .flex_1()
                        .rounded(px(6.))
                        .text_center()
                        .py(px(4.))
                        .when(selected, |e| e.bg(rgb(p.paper)).shadow_sm())
                        .child(title(12.5, ink).child(effort_label(level)))
                    });
                    let info = if d.different_recipient() && d.current_chat().is_some() {
                        "新连接不接收先前对话。"
                    } else {
                        "出处核对独立执行，后台整理沿用原设置。"
                    };
                    card.child(
                        row()
                            .border_t_1()
                            .border_color(rgb(p.line))
                            .pt(px(9.))
                            .child(title(13., p.text).child("回答思考强度"))
                            .child(fill())
                            .child(type_size(12., p.muted).child(hint)),
                    )
                    .child(
                        row()
                            .p(px(3.))
                            .rounded(px(8.))
                            .bg(rgb(p.soft))
                            .children(levels),
                    )
                    .child(type_size(12., p.muted).child(info))
                })
            }
            AiMenu::Rights => {
                let mut choices = Vec::with_capacity(4);
                if d.nav.features.vault_enabled {
                    choices.push((
                        "x-vault",
                        self.vault_label(),
                        "允许模型查阅归档中的转写、分镜和仓库资料",
                        b.cloud,
                        d.ai.x_vault,
                    ));
                }
                choices.extend([
                    ("web", "联网补充", "允许搜索和读取公开网页", b.web, d.web),
                    (
                        "notes",
                        "使用我的笔记",
                        "相关个人记录会交给所选模型",
                        b.notes,
                        d.ai.notes,
                    ),
                    (
                        "calc",
                        "隔离计算",
                        "在临时环境中计算和处理文本",
                        b.calc,
                        d.ai.calc,
                    ),
                ]);
                let rights = choices.into_iter().map(|(key, name, hint, allow, yes)| {
                    let detail = if allow {
                        hint
                    } else {
                        "已在权限设置中禁止"
                    };
                    self.ai_toggle(key, name, detail, yes, AiAction::Tool(key))
                });
                card.child(
                    type_size(12., p.muted)
                        .truncate()
                        .child(format!("资料范围 · {}", self.scope_name())),
                )
                .children(rights)
                .child(type_size(12., p.muted).child("仅限本次提问，下次恢复为仅原文。"))
            }
            AiMenu::Context => card.when_some(chosen, |card, (_, m)| {
                let parts = self.context_parts(m);
                let total = parts.iter().sum::<usize>();
                let labels = [
                    "待发问题",
                    "最近对话",
                    "当前画面原文",
                    "系统与工具",
                    "预留回答",
                ];
                let lines = labels.into_iter().zip(parts).map(|(label, n)| {
                    row()
                        .child(type_size(13., p.muted).child(label))
                        .child(fill())
                        .child(type_size(13., p.text).child(n.to_string()))
                });
                let detail = if total >= m.context {
                    "估算已满。可缩小范围或换用更大窗口。".to_owned()
                } else {
                    format!(
                        "预计还可用 {} Token。检索补充另占空间，实际用量以模型返回为准。",
                        m.context - total
                    )
                };
                let ink = if total >= m.context { p.amber } else { p.muted };
                let edit = AiAction::EditModel(c.model.clone());
                card.child(title(16., p.text).child(format!("约 {total} / {} Token", m.context)))
                    .children(lines)
                    .child(type_size(12., ink).child(detail))
                    .child(self.button("edit-capacity", "修改模型容量", Act::Ai(edit), false))
            }),
            AiMenu::Confirm => card.when_some(chosen, |card, (supplier, m)| {
                let content = if d.ai.notes {
                    "问题、原文和相关笔记"
                } else {
                    "问题和相关原文"
                };
                let history = if d.use_history() {
                    "携带同一接收方、相同资料权限的近期对话"
                } else {
                    "不携带先前对话"
                };
                let web = if d.web {
                    "允许联网"
                } else {
                    "不搜索网页"
                };
                let calc = if d.ai.calc {
                    "允许隔离计算"
                } else {
                    "不执行计算"
                };
                let effort = if m.wire == "compatible" {
                    "模型默认".to_string()
                } else {
                    format!("思考{}", effort_label(&c.effort))
                };
                let content = if d.nav.features.vault_enabled && d.ai.x_vault {
                    format!("{content}、X 归档片段（含转写、分镜说明及外链档案）")
                } else {
                    content.to_string()
                };
                let body = format!("{content} · {effort}\n{history}\n{web} · {calc}");
                let back = self.button("back-draft", "返回修改", Act::Ai(AiAction::Close), false);
                let grant = self.button(
                    "grant-once",
                    "只允许这一次",
                    Act::Ai(AiAction::Confirm),
                    true,
                );
                card.child(title(13., p.text).child(format!("{} · {}", supplier.name, m.model)))
                    .child(type_size(12., p.muted).child(supplier.url.clone()))
                    .child(type_size(13., p.ink).child(body))
                    .child(row().justify_end().gap(px(7.)).child(back).child(grant))
            }),
        };
        div()
            .absolute()
            .bottom(relative(1.))
            .pb(px(7.))
            .w(px(if beside { 294. } else { 350. }))
            .max_w_full()
            .when(
                matches!(menu, AiMenu::Scope | AiMenu::Rights | AiMenu::Models),
                |e| e.left(px(0.)),
            )
            .when(matches!(menu, AiMenu::Context | AiMenu::Confirm), |e| {
                e.right(px(0.))
            })
            .child(card)
            .audit_overlay("chat-menu")
    }
}
