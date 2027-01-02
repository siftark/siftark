use super::*;
use crate::i18n::UiLocale;

fn percentage(v: Option<f64>) -> String {
    v.map(|n| format!("{:.1}%", n * 100.))
        .unwrap_or_else(|| "—".into())
}

fn format_thousands(n: u64) -> String {
    let raw = n.to_string();
    let mut out = String::with_capacity(raw.len() + raw.len() / 3);
    for (idx, ch) in raw.chars().rev().enumerate() {
        if idx > 0 && idx % 3 == 0 {
            out.push(',');
        }
        out.push(ch);
    }
    out.chars().rev().collect()
}

fn format_cost(raw: &str) -> String {
    if let Ok(val) = raw.trim().parse::<f64>() {
        if val == 0.0 {
            return "0.00".into();
        }
        if val < 0.01 {
            return format!("{val:.4}");
        }
        return format!("{val:.2}");
    }
    raw.to_owned()
}

fn short_tz_label(locale: UiLocale, tz: &str) -> String {
    match tz {
        "UTC" => "UTC".into(),
        "Asia/Shanghai" => crate::i18n::t(locale, "上海", "Shanghai").into(),
        "America/New_York" => crate::i18n::t(locale, "纽约", "New York").into(),
        other => other.rsplit('/').next().unwrap_or(other).replace('_', " "),
    }
}

#[derive(Clone, Copy)]
enum Limit {
    Model,
    Tool,
    Timeout,
}

impl Limit {
    fn field<'a>(&self, v: &'a mut Limits) -> &'a mut i32 {
        match self {
            Limit::Model => &mut v.max_model_calls,
            Limit::Tool => &mut v.max_tool_calls,
            Limit::Timeout => &mut v.request_timeout_s,
        }
    }
    fn shift(self, mut v: Limits, direction: i32) -> Limits {
        let (min, max, step) = match self {
            Limit::Model => (2, 16, 1),
            Limit::Tool => (1, 40, 1),
            Limit::Timeout => (15, 600, 15),
        };
        let value = self.field(&mut v);
        *value = (*value + direction * step).clamp(min, max);
        v
    }
}

impl Ui<'_, '_> {
    pub(super) fn seg_btn(
        &self,
        id: impl Into<ElementId>,
        text: impl Into<SharedString>,
        active: bool,
        act: Act,
    ) -> Stateful<Div> {
        let p = self.p;
        press(id, act, self.cx)
            .h(px(25.))
            .px(px(10.))
            .flex()
            .items_center()
            .justify_center()
            .text_size(px(12.5))
            .rounded(px(6.))
            .flex_shrink_0()
            .text_color(rgb(if active { p.text } else { p.muted }))
            .when(active, |d| {
                d.bg(rgb(if p.dark { p.hover } else { p.paper }))
                    .shadow_sm()
                    .font_weight(FontWeight::MEDIUM)
            })
            .when(!active, |d| d.hover(move |s| s.text_color(rgb(p.text))))
            .child(text.into())
    }

    pub(super) fn appearance_segment(&self) -> Div {
        let p = self.p;
        row()
            .p(px(3.))
            .gap(px(2.))
            .rounded(px(9.))
            .bg(rgb(p.soft))
            .border_1()
            .border_color(rgb(p.line))
            .children(
                [
                    (
                        "theme-system",
                        ColorScheme::System,
                        self.t("跟随系统", "System"),
                    ),
                    ("theme-light", ColorScheme::Light, self.t("浅色", "Light")),
                    ("theme-dark", ColorScheme::Dark, self.t("深色", "Dark")),
                ]
                .into_iter()
                .map(|(id, choice, label)| {
                    self.seg_btn(id, label, self.d.nav.theme == choice, Act::SetTheme(choice))
                }),
            )
    }

    fn limit_row(&self, field: Limit, mut value: Limits) -> Div {
        let p = self.p;
        let (name, unit) = match field {
            Limit::Model => (
                self.t("每轮 AI 请求上限", "Max AI requests per turn"),
                self.t("次", ""),
            ),
            Limit::Tool => (
                self.t("每轮工具调用上限", "Max tool calls per turn"),
                self.t("次", ""),
            ),
            Limit::Timeout => (
                self.t("单次请求等待时间", "Request timeout"),
                self.t("秒", "s"),
            ),
        };
        let lower = field.shift(value, -1);
        let upper = field.shift(value, 1);
        let num = *field.field(&mut value);
        let formatted_val = if unit.is_empty() {
            num.to_string()
        } else if matches!(self.d.locale, UiLocale::ZhCn) {
            format!("{num} {unit}")
        } else {
            format!("{num}{unit}")
        };
        let minus_el = if lower == value {
            row()
                .id(("minus", field as usize))
                .size(px(29.))
                .rounded(px(7.))
                .justify_center()
                .flex_shrink_0()
                .opacity(0.25)
                .cursor_default()
                .child(glyph("minus", 16., p.ink))
                .into_any_element()
        } else {
            self.icon(
                ("minus", field as usize),
                "minus",
                self.t("减少", "Decrease"),
                Act::SetLimits(Some(lower)),
            )
            .into_any_element()
        };
        let plus_el = if upper == value {
            row()
                .id(("plus", field as usize))
                .size(px(29.))
                .rounded(px(7.))
                .justify_center()
                .flex_shrink_0()
                .opacity(0.25)
                .cursor_default()
                .child(glyph("plus", 16., p.ink))
                .into_any_element()
        } else {
            self.icon(
                ("plus", field as usize),
                "plus",
                self.t("增加", "Increase"),
                Act::SetLimits(Some(upper)),
            )
            .into_any_element()
        };
        row()
            .w_full()
            .flex_wrap()
            .gap(px(6.))
            .py(px(3.))
            .child(type_size(14., p.ink).child(name))
            .child(fill())
            .child(minus_el)
            .child(
                type_size(14., p.text)
                    .min_w(px(65.))
                    .text_center()
                    .child(formatted_val),
            )
            .child(plus_el)
    }

    fn model(&self, config: Option<&ModelStatus>) -> Div {
        let d = self.d;
        let p = self.p;
        let (name, detail) = if d.sample {
            (
                self.t("离线体验库", "Offline Sample Vault").to_owned(),
                self.t(
                    "对话和摘要是本机示例。这里可以搜索、批注和导出，正式版可使用你的资料和模型。",
                    "Chats and summaries here are local samples. Search, annotate, and export freely; use your own library and models in regular mode.",
                ),
            )
        } else if let Some(config) = config {
            let detail = if d.nav.model.is_empty() {
                self.t(
                    "对话连接单独设置。可在模型列表指定后台整理使用的模型。",
                    "Chat connections are configured separately. Assign a model for background processing in Models.",
                )
            } else if !config.has_key {
                self.t(
                    "后台整理缺少密钥。请在供应商与模型中更新连接，再指定为后台整理模型。",
                    "Background processing has no API key. Update the provider in Models and reassign it.",
                )
            } else if !config.allowed {
                self.t(
                    "云端处理已关闭，请在 Agent 权限中启用。",
                    "Cloud processing is off. Enable it under Permissions.",
                )
            } else {
                self.t(
                    "整理与翻译使用这条连接。切换对话模型不改变后台设置。",
                    "Summaries and translations use this connection. Switching your chat model does not change it.",
                )
            };
            let name = if d.nav.model.is_empty() {
                self.t("对话用量与限制", "Usage & Limits").into()
            } else {
                match d.locale {
                    UiLocale::ZhCn => format!("后台整理 · {} · {}", d.nav.model, config.host),
                    UiLocale::EnUs => format!("Background · {} · {}", d.nav.model, config.host),
                }
            };
            (name, detail)
        } else {
            (
                self.t("尚未配置模型", "No Model Configured").to_owned(),
                self.t(
                    "打开供应商与模型，添加连接和模型 ID。",
                    "Open Models to add a provider connection and model ID.",
                ),
            )
        };
        col()
            .rounded(px(12.))
            .bg(rgb(p.soft))
            .p(px(17.))
            .gap(px(8.))
            .child(
                row()
                    .flex_wrap()
                    .gap(px(8.))
                    .child(glyph("sparkles", 17., p.muted))
                    .child(title(15., p.text).truncate().child(name))
                    .child(fill())
                    .child(
                        type_size(13., if d.nav.ai_ready { p.good } else { p.muted })
                            .flex_shrink_0()
                            .child(if d.nav.ai_ready {
                                self.t("文本处理已启用", "Processing Ready")
                            } else {
                                self.t("未启用整理", "Processing Off")
                            }),
                    ),
            )
            .child(type_size(13., p.muted).line_height(px(21.)).child(detail))
            .when_some(config, |e, c| {
                let edits = d.limit_edits.unwrap_or(c.limits);
                e.child(
                    col()
                        .mt(px(6.))
                        .pt(px(8.))
                        .border_t_1()
                        .border_color(rgb(p.line))
                        .child(self.limit_row(Limit::Model, edits))
                        .child(self.limit_row(Limit::Tool, edits))
                        .child(self.limit_row(Limit::Timeout, edits)),
                )
                .when(edits != c.limits, |e| {
                    e.child(
                        row()
                            .w_full()
                            .flex_wrap()
                            .gap(px(9.))
                            .mt(px(6.))
                            .child(type_size(12.5, p.muted).flex_1().min_w_0().child(self.t(
                                "提高额度可能增加模型费用。",
                                "Higher limits may increase model API costs.",
                            )))
                            .child(self.button(
                                "discard-limits",
                                self.t("撤销", "Reset"),
                                Act::SetLimits(None),
                                false,
                            ))
                            .child(self.button(
                                "save-limits",
                                self.t("保存额度", "Save Limits"),
                                Act::Command("save_limits", json!(edits)),
                                true,
                            )),
                    )
                })
            })
    }

    fn trend(&self, days: &[Day]) -> Div {
        let p = self.p;
        let locale = self.d.locale;
        let block = days.len().div_ceil(31).max(1);
        let batches = days.chunks(block);
        let total = |group: &[Day]| group.iter().map(|d| d.requests).sum::<u64>();
        let peak = batches.clone().map(total).max().unwrap_or(0).max(1);
        col()
            .gap(px(6.))
            .child(
                row()
                    .w_full()
                    .gap(px(3.))
                    .items_end()
                    .children(batches.enumerate().map(|(i, group)| {
                        let n = total(group);
                        let first = &group[0].date;
                        let label = if group.len() == 1 {
                            first.clone()
                        } else {
                            let end = &group[group.len() - 1].date;
                            match locale {
                                UiLocale::ZhCn => format!("{first} 至 {end}"),
                                UiLocale::EnUs => format!("{first} – {end}"),
                            }
                        };
                        let tooltip = match locale {
                            UiLocale::ZhCn => format!("{label}  ·  {n} 次请求"),
                            UiLocale::EnUs => {
                                if n == 1 {
                                    format!("{label} · 1 request")
                                } else {
                                    format!("{label} · {n} requests")
                                }
                            }
                        };
                        div()
                            .id(("trend", i))
                            .flex_1()
                            .h(px(56.))
                            .flex()
                            .items_end()
                            .tooltip(move |w, cx| Tooltip::new(tooltip.clone()).build(w, cx))
                            .child(
                                div()
                                    .w_full()
                                    .h(px((n as f32 / peak as f32 * 55.).max(2.)))
                                    .rounded(px(3.))
                                    .bg(rgb(if n > 0 { p.accent } else { p.line })),
                            )
                    })),
            )
            .when_some(days.first().zip(days.last()), |e, (start, end)| {
                e.child(
                    row()
                        .justify_between()
                        .child(type_size(12., p.muted).child(start.date.clone()))
                        .child(type_size(12., p.muted).child(end.date.clone())),
                )
            })
    }

    pub(super) fn settings(&self, u: &Usage) -> Div {
        let p = self.p;
        let locale = self.d.locale;
        let header = self
            .column()
            .gap(px(17.))
            .child(title(25., p.text).child(self.t("AI 与用量", "AI & Usage")))
            .when(!self.d.sample, |e| e.child(self.ai_tabs()))
            .when(self.d.sample, |e| {
                e.child(
                    row()
                        .gap(px(7.))
                        .flex_wrap()
                        .child(self.button(
                            "tab-usage",
                            self.t("概览与外观", "Overview"),
                            Act::Ai(AiAction::Tab(AiTab::Usage)),
                            self.d.ai.tab != AiTab::General,
                        ))
                        .child(self.button(
                            "tab-general",
                            self.t("通用与 MCP", "General"),
                            Act::Ai(AiAction::Tab(AiTab::General)),
                            self.d.ai.tab == AiTab::General,
                        )),
                )
            });
        if self.d.ai.tab == AiTab::General {
            return header.child(self.general_page());
        }
        if !self.d.sample {
            match self.d.ai.tab {
                AiTab::Models => return header.child(self.models_page()),
                AiTab::Rules => return header.child(self.rules_page()),
                AiTab::Transcription => return header.child(self.transcription_page()),
                AiTab::General | AiTab::Usage => {}
            }
        }
        let info = &u.summary;
        let stat = |label: &'static str, value: String| {
            col()
                .flex_1()
                .min_w(px(110.))
                .gap(px(5.))
                .child(type_size(12., p.muted).child(label))
                .child(title(19., p.text).truncate().child(value))
        };
        let intervals = [
            (7, self.t("7天", "7d")),
            (30, self.t("30天", "30d")),
            (90, self.t("90天", "90d")),
            (365, self.t("1年", "1y")),
        ]
        .into_iter()
        .map(|(days, label)| {
            self.seg_btn(
                ("days", days as usize),
                label,
                days == u.days,
                Act::Go(Route::Settings(days)),
            )
        });
        let counts = row()
            .w_full()
            .flex_wrap()
            .gap(px(14.))
            .py(px(15.))
            .border_y_1()
            .border_color(rgb(p.line))
            .child(stat(
                self.t("请求次数", "Requests"),
                format_thousands(info.requests),
            ))
            .child(stat(
                self.t("Token 总量", "Tokens"),
                info.tokens
                    .map(format_thousands)
                    .unwrap_or_else(|| "—".into()),
            ))
            .child(stat(
                self.t("成功率", "Success Rate"),
                percentage(info.success_rate),
            ))
            .child(stat(
                self.t("缓存命中率", "Cache Hit"),
                percentage(info.cache_rate),
            ));
        let active_tz = if !u.timezone.is_empty() {
            u.timezone.as_str()
        } else if !u.default_timezone.is_empty() {
            u.default_timezone.as_str()
        } else {
            "UTC"
        };
        let mut tz_choices: Vec<String> = vec![
            "UTC".into(),
            "Asia/Shanghai".into(),
            "America/New_York".into(),
        ];
        if !u.default_timezone.is_empty() && !tz_choices.iter().any(|t| t == &u.default_timezone) {
            tz_choices.insert(0, u.default_timezone.clone());
        }
        if !active_tz.is_empty() && !tz_choices.iter().any(|t| t == active_tz) {
            tz_choices.insert(0, active_tz.to_owned());
        }
        let no_req_text = if info.requests == 0 {
            self.t(
                "这段时间没有模型请求。",
                "No model requests in this period.",
            )
            .into()
        } else {
            let n = format_thousands(info.token_requests);
            match locale {
                UiLocale::ZhCn => format!("{n} 次请求有 Token 记录。缺少计量数据时显示「—」。"),
                UiLocale::EnUs => {
                    format!("{n} requests recorded token counts. Missing metrics display as “—”.")
                }
            }
        };
        let version_label = match locale {
            UiLocale::ZhCn => format!(
                "纸燕 · Siftark v{} (Build {})",
                env!("CARGO_PKG_VERSION"),
                env!("CLIP_BUNDLE_BUILD")
            ),
            UiLocale::EnUs => format!(
                "Siftark v{} (Build {})",
                env!("CARGO_PKG_VERSION"),
                env!("CLIP_BUNDLE_BUILD")
            ),
        };
        header
            .child(self.model(u.config.as_ref()))
            .child(
                row()
                    .w_full()
                    .flex_wrap()
                    .gap(px(8.))
                    .mt(px(9.))
                    .child(
                        title(17., p.text)
                            .flex_shrink_0()
                            .child(self.t("模型用量", "Model Usage")),
                    )
                    .child(fill())
                    .child(
                        row()
                            .p(px(2.5))
                            .gap(px(2.))
                            .rounded(px(8.))
                            .bg(rgb(p.soft))
                            .border_1()
                            .border_color(rgb(p.line))
                            .children(intervals),
                    ),
            )
            .child(
                row()
                    .w_full()
                    .flex_wrap()
                    .gap(px(10.))
                    .child(
                        row()
                            .gap(px(6.))
                            .child(type_size(12., p.muted).child(self.t("币种", "Currency")))
                            .child(
                                row()
                                    .p(px(2.5))
                                    .gap(px(2.))
                                    .rounded(px(8.))
                                    .bg(rgb(p.soft))
                                    .border_1()
                                    .border_color(rgb(p.line))
                                    .children(["USD", "CNY"].into_iter().map(|cur| {
                                        self.seg_btn(
                                            format!("cur-{cur}"),
                                            cur,
                                            u.currency == cur,
                                            Act::SetUsagePrefs {
                                                currency: Some(cur.into()),
                                                timezone: None,
                                            },
                                        )
                                    })),
                            ),
                    )
                    .child(fill())
                    .child(
                        row()
                            .flex_wrap()
                            .gap(px(6.))
                            .child(type_size(12., p.muted).child(self.t("时区", "Timezone")))
                            .child(
                                row()
                                    .flex_wrap()
                                    .p(px(2.5))
                                    .gap(px(2.))
                                    .rounded(px(8.))
                                    .bg(rgb(p.soft))
                                    .border_1()
                                    .border_color(rgb(p.line))
                                    .children(tz_choices.into_iter().map(|tz| {
                                        let label = short_tz_label(locale, &tz);
                                        let tip = tz.clone();
                                        self.seg_btn(
                                            format!("tz-{tz}"),
                                            label,
                                            active_tz == tz,
                                            Act::SetUsagePrefs {
                                                currency: None,
                                                timezone: Some(tz),
                                            },
                                        )
                                        .tooltip(
                                            move |w, cx| Tooltip::new(tip.clone()).build(w, cx),
                                        )
                                    })),
                            ),
                    ),
            )
            .child(counts)
            .when(info.requests > 0, |e| e.child(self.trend(&u.trend)))
            .child(type_size(12.5, p.muted).child(no_req_text))
            .when_some(info.cost.as_ref(), |e, cost| {
                let reqs = format_thousands(info.cost_requests);
                let formatted = format_cost(cost);
                let line = match locale {
                    UiLocale::ZhCn => {
                        format!(
                            "按当前单价估算，{reqs} 次请求约 {formatted} {}。",
                            u.currency
                        )
                    }
                    UiLocale::EnUs => format!(
                        "Estimated {formatted} {} across {reqs} priced requests.",
                        u.currency
                    ),
                };
                e.child(type_size(13., p.muted).child(line))
            })
            .children(u.models.iter().enumerate().map(|(i, m)| {
                let prov = m.provider.clone().unwrap_or_default();
                let mod_name = m.model.clone().unwrap_or_default();
                let editing = self.d.editing_price.as_ref()
                    == Some(&(prov.clone(), mod_name.clone(), u.currency.clone()));
                let req_label = match locale {
                    UiLocale::ZhCn => format!("{} 次", format_thousands(m.requests)),
                    UiLocale::EnUs => format!("{} req", format_thousands(m.requests)),
                };
                let tok_label = m
                    .tokens
                    .map(|v| match locale {
                        UiLocale::ZhCn => format!("{} Token", format_thousands(v)),
                        UiLocale::EnUs => format!("{} tok", format_thousands(v)),
                    })
                    .unwrap_or_else(|| "—".into());
                let in_aria = match locale {
                    UiLocale::ZhCn => format!("{} 输入单价/百万Token", u.currency),
                    UiLocale::EnUs => format!("{} input price per 1M tokens", u.currency),
                };
                let out_aria = match locale {
                    UiLocale::ZhCn => format!("{} 输出单价/百万Token", u.currency),
                    UiLocale::EnUs => format!("{} output price per 1M tokens", u.currency),
                };
                let cache_aria = match locale {
                    UiLocale::ZhCn => format!("{} 缓存单价/百万Token", u.currency),
                    UiLocale::EnUs => format!("{} cache price per 1M tokens", u.currency),
                };
                col()
                    .w_full()
                    .gap(px(6.))
                    .child(
                        row()
                            .w_full()
                            .flex_wrap()
                            .gap(px(12.))
                            .py(px(7.))
                            .child(
                                col()
                                    .flex_1()
                                    .min_w(px(150.))
                                    .child(title(14., p.text).truncate().child(
                                        if mod_name.is_empty() {
                                            self.t("历史记录", "Historical").to_owned()
                                        } else {
                                            mod_name.clone()
                                        },
                                    ))
                                    .child(type_size(12., p.hint).truncate().child(prov.clone())),
                            )
                            .child(type_size(13., p.ink).flex_shrink_0().child(req_label))
                            .child(type_size(13., p.ink).flex_shrink_0().child(tok_label))
                            .when(
                                !self.d.sample && !prov.is_empty() && !mod_name.is_empty(),
                                |r| {
                                    r.child(self.button(
                                        ("edit-price", i),
                                        self.t("设置单价", "Pricing"),
                                        Act::EditPrice(prov.clone(), mod_name.clone()),
                                        false,
                                    ))
                                },
                            ),
                    )
                    .when(editing, |c| {
                        c.child(
                            row()
                                .gap(px(6.))
                                .flex_wrap()
                                .pb(px(8.))
                                .child(
                                    div()
                                        .w(px(140.))
                                        .child(Input::new(&self.d.price_input).aria_label(in_aria)),
                                )
                                .child(
                                    div().w(px(140.)).child(
                                        Input::new(&self.d.price_output).aria_label(out_aria),
                                    ),
                                )
                                .child(
                                    div().w(px(140.)).child(
                                        Input::new(&self.d.price_cache).aria_label(cache_aria),
                                    ),
                                )
                                .child(self.button(
                                    "save-price",
                                    self.t("保存", "Save"),
                                    Act::SaveModelPrice,
                                    true,
                                ))
                                .child(self.button(
                                    "cancel-price",
                                    self.t("取消", "Cancel"),
                                    Act::CancelPrice,
                                    false,
                                )),
                        )
                    })
            }))
            .child(
                row()
                    .w_full()
                    .flex_wrap()
                    .mt(px(16.))
                    .gap(px(8.))
                    .child(title(16., p.text).child(self.t("窗口外观", "Appearance")))
                    .child(fill())
                    .child(self.appearance_segment()),
            )
            .child(
                row()
                    .w_full()
                    .flex_wrap()
                    .gap(px(8.))
                    .mt(px(12.))
                    .pt(px(12.))
                    .border_t_1()
                    .border_color(rgb(p.line))
                    .child(type_size(12., p.hint).child(self.t("客户端版本", "App Version")))
                    .child(fill())
                    .child(type_size(12., p.muted).child(version_label)),
            )
    }
}

#[cfg(test)]
mod tests {
    use super::{Limit, Limits, UiLocale, percentage, short_tz_label};

    #[test]
    fn edits_do_not_overshoot_bounds_or_change_other_fields() {
        let v = Limits {
            max_model_calls: 16,
            max_tool_calls: 1,
            request_timeout_s: 597,
        };
        assert_eq!(Limit::Model.shift(v, 1), v);
        assert_eq!(Limit::Tool.shift(v, -1), v);
        assert_eq!(
            Limit::Timeout.shift(v, 1),
            Limits {
                request_timeout_s: 600,
                ..v
            }
        );
        assert_eq!(
            Limit::Timeout.shift(
                Limits {
                    request_timeout_s: 17,
                    ..v
                },
                -1
            ),
            Limits {
                request_timeout_s: 15,
                ..v
            }
        );
    }

    #[test]
    fn reported_zero_is_distinct_from_missing_data() {
        assert_eq!(percentage(None), "—");
        assert_eq!(percentage(Some(0.)), "0.0%");
        assert_eq!(percentage(Some(0.852)), "85.2%");
    }

    #[test]
    fn short_tz_labels_stay_compact_in_both_locales() {
        assert_eq!(short_tz_label(UiLocale::ZhCn, "UTC"), "UTC");
        assert_eq!(short_tz_label(UiLocale::ZhCn, "Asia/Shanghai"), "上海");
        assert_eq!(short_tz_label(UiLocale::EnUs, "Asia/Shanghai"), "Shanghai");
        assert_eq!(
            short_tz_label(UiLocale::EnUs, "America/New_York"),
            "New York"
        );
        assert_eq!(
            short_tz_label(UiLocale::EnUs, "America/Los_Angeles"),
            "Los Angeles"
        );
    }
}
