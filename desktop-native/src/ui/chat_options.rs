use super::*;
use crate::i18n::UiLocale;
use std::cell::RefCell;

// Rounded from serialized system instructions and tool definitions in the offline
// model fixture. Retrieval, model-specific tokenization and follow-up tools vary.
const SYSTEM_AND_TOOLS_ESTIMATE: usize = 4_400;

fn estimate(s: &str) -> usize {
    let plain = s.chars().filter(char::is_ascii).count();
    plain.div_ceil(4) + s.chars().count() - plain
}

#[derive(Default)]
struct TokenEstimateCache {
    article_key: Option<(String, usize)>,
    article_tokens: usize,
    history_key: Option<(String, usize, usize)>,
    history_tokens: usize,
}

thread_local! {
    static TOKEN_CACHE: RefCell<TokenEstimateCache> = RefCell::new(TokenEstimateCache::default());
}

fn cached_article_tokens(a: &Article) -> usize {
    let capture_key = a.capture.as_deref().unwrap_or(a.id.as_str());
    let doc_count = a.docs.len();
    TOKEN_CACHE.with_borrow_mut(|cache| {
        if let Some((ref key, count)) = cache.article_key
            && key == capture_key
            && count == doc_count
        {
            return cache.article_tokens;
        }
        let tokens = a.docs.iter().map(|block| estimate(&block.text)).sum();
        cache.article_key = Some((capture_key.to_owned(), doc_count));
        cache.article_tokens = tokens;
        tokens
    })
}

fn cached_history_tokens(c: &Chat) -> usize {
    let msg_count = c.messages.len();
    let last_len = c.messages.last().map_or(0, |m| m.text.len());
    TOKEN_CACHE.with_borrow_mut(|cache| {
        if let Some((ref key, count, tail_len)) = cache.history_key
            && key == &c.id
            && count == msg_count
            && tail_len == last_len
        {
            return cache.history_tokens;
        }
        let tokens = c
            .messages
            .iter()
            .rev()
            .take(10)
            .map(|t| estimate(&t.text))
            .sum();
        cache.history_key = Some((c.id.clone(), msg_count, last_len));
        cache.history_tokens = tokens;
        tokens
    })
}

impl Ui<'_, '_> {
    fn context_parts(&self, m: &AiModel) -> [usize; 5] {
        let d = self.d;
        let draft = estimate(&d.composer.read(self.cx).value());
        let history = d
            .current_chat()
            .filter(|_| d.use_history())
            .map_or(0, cached_history_tokens);
        let original = match d.ask_scope() {
            Some(AskScope::Capture { .. } | AskScope::Session(_)) => {
                d.active_article().map(cached_article_tokens).unwrap_or(0)
            }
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

    fn context_ratio(&self, m: &AiModel) -> f64 {
        if m.context == 0 {
            return 0.0;
        }
        let used = self.context_parts(m).iter().sum::<usize>();
        used as f64 / m.context as f64
    }

    fn can_toggle_split_scope(&self) -> bool {
        let d = self.d;
        super::chat::show_split_scope_toggle(
            matches!(d.page, Page::Shelf(_)),
            false,
            d.sample,
            self.split_mode,
            d.active_article().is_some_and(|a| a.capture.is_some()),
            d.article_draft_locked(),
        )
    }

    fn split_scope_label(&self) -> String {
        let d = self.d;
        let is_article =
            matches!(d.ask_scope(), Some(AskScope::Capture { .. })) || d.article_draft_locked();
        if is_article {
            self.t("仅本篇", "This Clip").into()
        } else if let Some(tid) = d.route.topic() {
            d.nav
                .topics
                .iter()
                .find(|t| t.id == tid)
                .map(|t| t.title.clone())
                .unwrap_or_else(|| self.t("当前专题", "Topic").into())
        } else {
            self.t("全部收藏", "All Clips").into()
        }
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
                    self.t("纸燕助手", "Siftark Assistant").into()
                } else if b.providers.is_empty() {
                    self.t("配置 AI", "Set up AI").into()
                } else {
                    self.t("选择模型", "Select Model").into()
                }
            });
        let action = if b.providers.is_empty() {
            AiAction::Tab(AiTab::Models)
        } else {
            AiAction::Menu(AiMenu::Models)
        };
        let effort = match d.locale {
            UiLocale::ZhCn => effort_label(&c.effort),
            UiLocale::EnUs => effort_label_for(UiLocale::EnUs, &c.effort),
        };
        let effort_badge = match d.locale {
            UiLocale::ZhCn => format!("· 思考{effort}"),
            UiLocale::EnUs => format!("· {effort}"),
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
                0.56
            }))
            .when(d.ai.menu == Some(AiMenu::Models), |e| e.bg(rgb(p.wash)))
            .hover(move |s| s.bg(rgb(p.hover)))
            .child(glyph("sliders-horizontal", 14., p.ink))
            .child(title(13., p.text).truncate().child(name))
            .when(
                b.find(&c.model)
                    .is_some_and(|(_, m)| m.wire != "compatible"),
                |e| e.child(type_size(12., p.muted).flex_shrink_0().child(effort_badge)),
            )
            .child(glyph("chevron-down", 13., p.hint))
    }

    /// 1-line setup CTA shown only when `!chat_ready()`.
    pub(super) fn destination(&self) -> Stateful<Div> {
        let d = self.d;
        let b = d.book();
        let (tab, message) = if b.providers.is_empty() {
            (
                AiTab::Models,
                self.t(
                    "添加供应商和模型以启用对话 →",
                    "Add a provider & model to start →",
                ),
            )
        } else if !b.cloud {
            (
                AiTab::Rules,
                self.t(
                    "云端处理已关闭，前往权限开启 →",
                    "Cloud AI is off — enable in Permissions →",
                ),
            )
        } else {
            (
                AiTab::Models,
                self.t(
                    "请检查模型与密钥配置 →",
                    "Check model & API key in Settings →",
                ),
            )
        };
        press("setup-ai-cta", Act::Ai(AiAction::Tab(tab)), self.cx)
            .min_w_0()
            .rounded(px(5.))
            .px(px(4.))
            .py(px(1.))
            .hover(move |s| s.bg(rgb(self.p.soft)))
            .child(type_size(11.5, self.p.amber).truncate().child(message))
    }

    pub(super) fn chat_controls(&self, beside: bool) -> impl IntoElement {
        let d = self.d;
        let p = self.p;
        let b = d.book();
        let mut granted = vec![];
        if d.web {
            granted.push(self.t("联网", "Web"));
        }
        if d.ai.notes {
            granted.push(self.t("笔记", "Notes"));
        }
        if d.nav.features.vault_enabled && d.ai.x_vault {
            granted.push(self.t("X 深度", "X Vault"));
        }
        if d.ai.calc {
            granted.push(self.t("计算", "Calc"));
        }
        let color = if granted.is_empty() {
            p.muted
        } else {
            p.accent
        };
        let rights = if granted.is_empty() {
            self.t("仅原文", "Source").into()
        } else {
            granted.join("·")
        };
        let c = d.choice();
        let can_toggle_split = self.can_toggle_split_scope();
        let is_article_scope =
            matches!(d.ask_scope(), Some(AskScope::Capture { .. })) || d.article_draft_locked();
        let scope_label = if beside {
            self.t("本篇", "This Clip").into()
        } else if can_toggle_split {
            self.split_scope_label()
        } else {
            self.scope_name()
        };
        let scope_tip = if is_article_scope {
            self.t(
                "当前：仅本篇（点击切到列表范围）",
                "Scope: This clip (click to switch to list)",
            )
        } else {
            self.t(
                "当前：列表范围（点击切到仅本篇）",
                "Scope: List (click to switch to this clip)",
            )
        };
        let context_info = b.find(&c.model).and_then(|(_, m)| {
            let ratio = self.context_ratio(m);
            (ratio > 0.50).then_some(ratio)
        });
        let ctx_tip = self.t("查看上下文估算", "View context estimate");
        row()
            .flex_wrap()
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
                .pr(px(5.))
                .rounded(px(6.))
                .when(can_toggle_split && is_article_scope, |e| e.bg(rgb(p.wash)))
                .hover(move |s| s.bg(rgb(p.hover)))
                .max_w(relative(if beside { 0.36 } else { 0.42 }))
                .gap(px(5.))
                .pl(px(5.))
                .child(glyph(
                    "book-open",
                    14.,
                    if can_toggle_split && is_article_scope {
                        p.accent
                    } else {
                        p.muted
                    },
                ))
                .child(
                    type_size(
                        12.,
                        if can_toggle_split && is_article_scope {
                            p.accent
                        } else {
                            p.muted
                        },
                    )
                    .truncate()
                    .child(scope_label),
                )
                .audit_landmark("chat-scope"),
            )
            .when(can_toggle_split, |el| {
                el.child(
                    press("toggle-ask-scope", Act::ToggleAskScope, self.cx)
                        .flex()
                        .items_center()
                        .justify_center()
                        .flex_shrink_0()
                        .size(px(24.))
                        .rounded(px(6.))
                        .bg(rgb(if is_article_scope { p.wash } else { p.soft }))
                        .hover(move |s| s.bg(rgb(p.hover)))
                        .tooltip(move |w, cx| Tooltip::new(scope_tip).build(w, cx))
                        .child(glyph(
                            "arrow-left-right",
                            12.5,
                            if is_article_scope { p.accent } else { p.muted },
                        )),
                )
            })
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
                .max_w(relative(if beside {
                    if context_info.is_some() { 0.40 } else { 0.58 }
                } else {
                    0.46
                }))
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
            .when_some(context_info, |el, ratio| {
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
                                    .bg(rgb(if ratio > 0.85 { p.amber } else { p.accent }))
                                    .w(relative(ratio.clamp(0.025, 1.) as f32)),
                            ),
                    )
                    .child(type_size(12., ink).child(format!("≈{:.0}%", ratio * 100.)))
                    .tooltip(move |w, cx| Tooltip::new(ctx_tip).build(w, cx)),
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
            self.t("已停用", "Disabled").into()
        } else if !supplier.has_key && !supplier.allow_local_http {
            self.t("未配置密钥", "No API key").into()
        } else if !item.tools {
            self.t("不支持工具", "No tools").into()
        } else {
            match self.d.locale {
                UiLocale::ZhCn => format!("{}K 上下文", item.context / 1000),
                UiLocale::EnUs => format!("{}K ctx", item.context / 1000),
            }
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

    fn context_menu_link(&self, m: &AiModel) -> Stateful<Div> {
        let p = self.p;
        let ratio = self.context_ratio(m);
        let id = if ratio > 0.50 {
            "menu-chat-context"
        } else {
            "chat-context"
        };
        let ink = if ratio > 0.85 { p.amber } else { p.muted };
        press(id, Act::Ai(AiAction::Menu(AiMenu::Context)), self.cx)
            .flex()
            .items_center()
            .w_full()
            .gap(px(8.))
            .px(px(6.))
            .py(px(5.))
            .rounded(px(7.))
            .border_t_1()
            .border_color(rgb(p.line))
            .hover(move |s| s.bg(rgb(p.soft)))
            .child(type_size(12., p.muted).child(self.t("上下文估算", "Context Window")))
            .child(fill())
            .child(type_size(12., ink).child(format!("≈{:.1}%", ratio * 100.)))
            .child(glyph("chevron-right", 13., p.hint))
    }

    pub(super) fn chat_menu(&self, menu: AiMenu, beside: bool) -> impl IntoElement {
        let p = self.p;
        let d = self.d;
        let b = d.book();
        let c = d.choice();
        let chosen = b.find(&c.model);
        let head = match menu {
            AiMenu::Models => self.t("选择模型", "Select Model"),
            AiMenu::Rights => self.t("本次权限", "Permissions"),
            AiMenu::Scope => self.t("资料范围", "Scope"),
            AiMenu::Context => self.t("上下文估算", "Context Estimate"),
            AiMenu::Confirm => self.t("确认本次提问", "Confirm Request"),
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
                    .flex_wrap()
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
                                self.t("权限设置", "Permissions")
                            } else {
                                self.t("管理模型", "Manage Models")
                            },
                        )),
                    )
                    .child(self.icon(
                        "close-options",
                        "x",
                        self.t("收起", "Close"),
                        Act::Ai(AiAction::Close),
                    )),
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
                                .unwrap_or_else(|| self.t("当前版本", "current version"));
                            let detail = match d.locale {
                                UiLocale::ZhCn => format!("仅本篇 · {date}。追问沿用此版本。"),
                                UiLocale::EnUs => {
                                    format!(
                                        "This clip only · {date}. Follow-ups stay on this capture."
                                    )
                                }
                            };
                            (a.title.clone(), detail)
                        } else {
                            (
                                self.scope_name(),
                                self.t(
                                    "发送后，对话将沿用这个资料范围。",
                                    "This conversation will stay within this scope once sent.",
                                )
                                .to_owned(),
                            )
                        }
                    }
                    Some(AskScope::Session(_)) => match d.current_chat() {
                        Some(c) => (c.label.clone(), c.scope_detail.clone()),
                        None => (
                            self.scope_name(),
                            self.t(
                                "发送后，对话将沿用这个资料范围。",
                                "This conversation will stay within this scope once sent.",
                            )
                            .to_owned(),
                        ),
                    },
                    _ => (
                        self.scope_name(),
                        self.t(
                            "发送后，对话将沿用这个资料范围。",
                            "This conversation will stay within this scope once sent.",
                        )
                        .to_owned(),
                    ),
                };
                let can_toggle_split = self.can_toggle_split_scope();
                let is_article = matches!(d.ask_scope(), Some(AskScope::Capture { .. }))
                    || d.article_draft_locked();
                let switch_label = if is_article {
                    if d.route.topic().is_some() {
                        self.t("切换到当前专题", "Switch to Current Topic")
                    } else {
                        self.t("切换到全部收藏", "Switch to All Clips")
                    }
                } else {
                    self.t("切换到仅问本篇", "Switch to This Clip Only")
                };
                card.child(title(14., p.text).child(name))
                    .child(type_size(13., p.ink).child(detail))
                    .when(can_toggle_split, |card| {
                        card.child(row().child(self.button(
                            "scope-menu-toggle",
                            switch_label,
                            Act::ToggleAskScope,
                            false,
                        )))
                    })
                    .child(type_size(12., p.muted).child(self.t(
                        "从其他收藏或专题发起新对话，可更换范围。",
                        "Start a new chat from another clip or topic to change scope.",
                    )))
                    .when_some(chosen, |card, (_, m)| {
                        card.child(self.context_menu_link(m))
                    })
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
                    list = list.child(
                        type_size(13., p.muted)
                            .child(self.t("请先添加模型。", "Add a model first.")),
                    );
                }
                card.child(list).when_some(chosen, |card, (_, m)| {
                    if m.wire == "compatible" {
                        return card
                            .child(type_size(12., p.muted).child(self.t(
                                "通用兼容模式沿用模型默认设置，不发送思考参数。",
                                "Compatible mode uses model defaults without reasoning parameters.",
                            )))
                            .child(self.context_menu_link(m));
                    }
                    let hint = if m.levels.len() == 1 {
                        self.t("固定档位", "Fixed level")
                    } else {
                        self.t("仅当前对话", "Current chat only")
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
                        .px(px(4.))
                        .py(px(4.))
                        .when(selected, |e| e.bg(rgb(p.paper)).shadow_sm())
                        .child(title(12., ink).child(effort_label_for(d.locale, level)))
                    });
                    let info = if d.different_recipient() && d.current_chat().is_some() {
                        self.t(
                            "新连接不接收先前对话。",
                            "A new provider will not receive prior conversation turns.",
                        )
                    } else {
                        self.t(
                            "出处核对独立执行，后台整理沿用原设置。",
                            "Citation checks run independently; background processing keeps its own model.",
                        )
                    };
                    card.child(
                        row()
                            .flex_wrap()
                            .border_t_1()
                            .border_color(rgb(p.line))
                            .pt(px(9.))
                            .child(title(13., p.text).child(self.t("回答思考强度", "Reasoning Effort")))
                            .child(fill())
                            .child(type_size(12., p.muted).child(hint)),
                    )
                    .child(
                        row()
                            .flex_wrap()
                            .p(px(3.))
                            .rounded(px(8.))
                            .bg(rgb(p.soft))
                            .children(levels),
                    )
                    .child(type_size(12., p.muted).child(info))
                    .child(self.context_menu_link(m))
                })
            }
            AiMenu::Rights => {
                let mut choices = Vec::with_capacity(4);
                if d.nav.features.vault_enabled {
                    choices.push((
                        "x-vault",
                        self.vault_label(),
                        self.t(
                            "允许模型查阅归档中的转写、分镜和仓库资料",
                            "Allow the model to inspect archived transcripts, frames, and repo data",
                        ),
                        b.cloud,
                        d.ai.x_vault,
                    ));
                }
                choices.extend([
                    (
                        "web",
                        self.t("联网补充", "Web Search"),
                        self.t("允许搜索和读取公开网页", "Search and read public web pages"),
                        b.web,
                        d.web,
                    ),
                    (
                        "notes",
                        self.t("使用我的笔记", "Include My Notes"),
                        self.t(
                            "相关个人记录会交给所选模型",
                            "Send relevant personal notes to the selected model",
                        ),
                        b.notes,
                        d.ai.notes,
                    ),
                    (
                        "calc",
                        self.t("隔离计算", "Sandboxed Compute"),
                        self.t(
                            "在临时环境中计算和处理文本",
                            "Run calculations and text transforms in a sandbox",
                        ),
                        b.calc,
                        d.ai.calc,
                    ),
                ]);
                let forbidden = self.t("已在权限设置中禁止", "Disabled in Permissions settings");
                let rights = choices.into_iter().map(|(key, name, hint, allow, yes)| {
                    let detail = if allow { hint } else { forbidden };
                    self.ai_toggle(key, name, detail, yes, AiAction::Tool(key))
                });
                let scope_header = match d.locale {
                    UiLocale::ZhCn => format!("资料范围 · {}", self.scope_name()),
                    UiLocale::EnUs => format!("Scope · {}", self.scope_name()),
                };
                card.child(type_size(12., p.muted).truncate().child(scope_header))
                    .children(rights)
                    .child(type_size(12., p.muted).child(self.t(
                        "仅限本次提问，下次恢复为仅原文。",
                        "Applies to this turn only; resets to source-only next turn.",
                    )))
            }
            AiMenu::Context => card.when_some(chosen, |card, (_, m)| {
                let parts = self.context_parts(m);
                let total = parts.iter().sum::<usize>();
                let labels = [
                    self.t("待发问题", "Draft Prompt"),
                    self.t("最近对话", "Recent History"),
                    self.t("当前画面原文", "Active Source"),
                    self.t("系统与工具", "System & Tools"),
                    self.t("预留回答", "Reserved Output"),
                ];
                let lines = labels.into_iter().zip(parts).map(|(label, n)| {
                    row()
                        .gap(px(8.))
                        .child(type_size(13., p.muted).child(label))
                        .child(fill())
                        .child(type_size(13., p.text).child(n.to_string()))
                });
                let detail = if total >= m.context {
                    self.t(
                        "估算已满。可缩小范围或换用更大窗口。",
                        "Estimated window is full. Narrow scope or choose a larger model.",
                    )
                    .to_owned()
                } else {
                    let left = m.context - total;
                    match d.locale {
                        UiLocale::ZhCn => format!(
                            "预计还可用 {left} Token。检索补充另占空间，实际用量以模型返回为准。"
                        ),
                        UiLocale::EnUs => format!(
                            "~{left} tokens remaining. Retrieved snippets use extra space; actual usage comes from the model."
                        ),
                    }
                };
                let ink = if total >= m.context { p.amber } else { p.muted };
                let edit = AiAction::EditModel(c.model.clone());
                let heading = match d.locale {
                    UiLocale::ZhCn => format!("约 {total} / {} Token", m.context),
                    UiLocale::EnUs => format!("~{total} / {} tokens", m.context),
                };
                card.child(title(16., p.text).child(heading))
                    .children(lines)
                    .child(type_size(12., ink).child(detail))
                    .child(self.button(
                        "edit-capacity",
                        self.t("修改模型容量", "Edit Model Limits"),
                        Act::Ai(edit),
                        false,
                    ))
            }),
            AiMenu::Confirm => card.when_some(chosen, |card, (supplier, m)| {
                let content = if d.ai.notes {
                    self.t("问题、原文和相关笔记", "Prompt, source text & notes")
                } else {
                    self.t("问题和相关原文", "Prompt & relevant source text")
                };
                let history = if d.use_history() {
                    self.t(
                        "携带同一接收方、相同资料权限的近期对话",
                        "Includes recent turns with the same provider & permissions",
                    )
                } else {
                    self.t("不携带先前对话", "Does not include prior turns")
                };
                let web = if d.web {
                    self.t("允许联网", "Web search on")
                } else {
                    self.t("不搜网页", "No web search")
                };
                let calc = if d.ai.calc {
                    self.t("允许隔离计算", "Sandbox compute on")
                } else {
                    self.t("不执行计算", "No sandbox compute")
                };
                let effort = if m.wire == "compatible" {
                    self.t("模型默认", "Model default").to_string()
                } else {
                    let lbl = effort_label_for(d.locale, &c.effort);
                    match d.locale {
                        UiLocale::ZhCn => format!("思考{lbl}"),
                        UiLocale::EnUs => format!("Reasoning: {lbl}"),
                    }
                };
                let content = if d.nav.features.vault_enabled && d.ai.x_vault {
                    match d.locale {
                        UiLocale::ZhCn => {
                            format!("{content}、X 归档片段（含转写、分镜说明及外链档案）")
                        }
                        UiLocale::EnUs => {
                            format!("{content}, plus X vault snippets (transcripts, frames & links)")
                        }
                    }
                } else {
                    content.to_string()
                };
                let body = format!("{content} · {effort}\n{history}\n{web} · {calc}");
                let back = self.button(
                    "back-draft",
                    self.t("返回修改", "Back"),
                    Act::Ai(AiAction::Close),
                    false,
                );
                let grant = self.button(
                    "grant-once",
                    self.t("只允许这一次", "Allow Once"),
                    Act::Ai(AiAction::Confirm),
                    true,
                );
                card.child(title(13., p.text).child(format!("{} · {}", supplier.name, m.model)))
                    .child(type_size(12., p.muted).child(supplier.url.clone()))
                    .child(type_size(13., p.ink).child(body))
                    .child(
                        row()
                            .flex_wrap()
                            .justify_end()
                            .gap(px(7.))
                            .child(back)
                            .child(grant),
                    )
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

#[cfg(test)]
mod tests {
    use super::{
        Article, Block, Chat, Message, cached_article_tokens, cached_history_tokens, estimate,
    };

    fn sample_block(id: &str, text: &str) -> Block {
        Block {
            before: vec![],
            after: vec![],
            parts: vec![],
            translated_parts: vec![],
            id: id.into(),
            translated: None,
            kind: "p".into(),
            text: text.into(),
            pos: Some(1),
            ms: None,
            end_ms: None,
            time_precision: None,
            x_role: None,
            x_post: None,
        }
    }

    fn sample_article(capture: &str, docs: Vec<Block>) -> Article {
        Article {
            id: "r1".into(),
            translation: None,
            title: "t".into(),
            post_author: None,
            url: "https://example.org".into(),
            platform: "web".into(),
            source_kind: "web".into(),
            source_label: "Web".into(),
            content_archetype: String::new(),
            embedded_media: vec![],
            repairable_images: 0,
            playback: None,
            video_metadata: None,
            needs_reparse: false,
            stage_progress: None,
            repo_profile: None,
            author_name: None,
            author_handle: None,
            avatar: None,
            reply_count: 0,
            capture: Some(capture.into()),
            read: false,
            pinned: false,
            status: "ready".into(),
            action: String::new(),
            message: String::new(),
            label: String::new(),
            readable: true,
            overview: String::new(),
            points: vec![],
            summary: vec![],
            summary_clipped: false,
            docs,
            next: None,
            total: None,
            focus: None,
            version_note: None,
            bookmark: None,
            versions: vec![],
            images: vec![],
            unplaced: vec![],
            topics: vec![],
            tags: vec![],
            notes: vec![],
            comments: vec![],
            transcription: None,
            threads: vec![],
            chat: None,
        }
    }

    #[test]
    fn token_cache_reuses_and_invalidates_on_capture_or_count() {
        let a1 = sample_article("cap-1", vec![sample_block("d1", "hello world")]);
        let t1 = cached_article_tokens(&a1);
        assert_eq!(t1, estimate("hello world"));

        // Same key (capture_id, doc_count) hits cache cleanly.
        assert_eq!(cached_article_tokens(&a1), t1);

        // Changing doc_count invalidates cache.
        let a2 = sample_article(
            "cap-1",
            vec![
                sample_block("d1", "hello world"),
                sample_block("d2", "second paragraph"),
            ],
        );
        let t2 = cached_article_tokens(&a2);
        assert_eq!(t2, estimate("hello world") + estimate("second paragraph"));

        // Changing capture_id invalidates cache.
        let a3 = sample_article("cap-2", vec![sample_block("d1", "short")]);
        assert_eq!(cached_article_tokens(&a3), estimate("short"));

        let mut chat = Chat {
            scope_detail: String::new(),
            history_vault: None,
            history_notes: None,
            selection: None,
            recipient: None,
            id: "sess-1".into(),
            label: String::new(),
            title: String::new(),
            messages: vec![Message {
                model_name: None,
                role: "user".into(),
                text: "first question".into(),
                sources: vec![],
                actions: vec![],
                candidates: vec![],
            }],
            full: false,
            active: None,
            events: vec![],
        };
        let h1 = cached_history_tokens(&chat);
        assert_eq!(h1, estimate("first question"));
        chat.messages.push(Message {
            model_name: None,
            role: "assistant".into(),
            text: "detailed answer".into(),
            sources: vec![],
            actions: vec![],
            candidates: vec![],
        });
        assert_eq!(
            cached_history_tokens(&chat),
            estimate("first question") + estimate("detailed answer")
        );
    }
}
