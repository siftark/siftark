use super::*;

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
    fn limit_row(&self, field: Limit, mut value: Limits) -> Div {
        let p = self.p;
        let (name, unit) = match field {
            Limit::Model => ("每轮 AI 请求上限", "次"),
            Limit::Tool => ("每轮工具调用上限", "次"),
            Limit::Timeout => ("单次请求等待时间", "秒"),
        };
        let lower = field.shift(value, -1);
        let upper = field.shift(value, 1);
        row()
            .w_full()
            .gap(px(6.))
            .py(px(3.))
            .child(type_size(14., p.ink).child(name))
            .child(fill())
            .child(
                self.icon(
                    ("minus", field as usize),
                    "minus",
                    "减少",
                    Act::SetLimits(Some(lower)),
                )
                .when(lower == value, |e| e.opacity(0.25).cursor_default()),
            )
            .child(
                type_size(14., p.text)
                    .min_w(px(65.))
                    .text_center()
                    .child(format!("{} {unit}", field.field(&mut value))),
            )
            .child(
                self.icon(
                    ("plus", field as usize),
                    "plus",
                    "增加",
                    Act::SetLimits(Some(upper)),
                )
                .when(upper == value, |e| e.opacity(0.25).cursor_default()),
            )
    }

    fn model(&self, config: Option<&ModelStatus>) -> Div {
        let d = self.d;
        let p = self.p;
        let (name, detail) = if d.sample {
            (
                "离线体验库".to_owned(),
                "对话和摘要是本机示例。这里可以搜索、批注和导出，正式版可使用你的资料和模型。",
            )
        } else if let Some(config) = config {
            let detail = if d.nav.model.is_empty() {
                "对话连接单独设置。可在模型列表指定后台整理使用的模型。"
            } else if !config.has_key {
                "后台整理缺少密钥。请在供应商与模型中更新连接，再指定为后台整理模型。"
            } else if !config.allowed {
                "云端处理已关闭，请在 Agent 权限中启用。"
            } else {
                "整理与翻译使用这条连接。切换对话模型不改变后台设置。"
            };
            let name = if d.nav.model.is_empty() {
                "对话用量与限制".into()
            } else {
                format!("后台整理 · {} · {}", d.nav.model, config.host)
            };
            (name, detail)
        } else {
            (
                "尚未配置模型".to_owned(),
                "打开供应商与模型，添加连接和模型 ID。",
            )
        };
        col()
            .rounded(px(12.))
            .bg(rgb(p.soft))
            .p(px(17.))
            .gap(px(8.))
            .child(
                row()
                    .gap(px(8.))
                    .child(glyph("sparkles", 17., p.muted))
                    .child(title(15., p.text).truncate().child(name))
                    .child(fill())
                    .child(
                        type_size(13., if d.nav.ai_ready { p.good } else { p.muted })
                            .flex_shrink_0()
                            .child(if d.nav.ai_ready {
                                "文本处理已启用"
                            } else {
                                "未启用整理"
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
                            .child(
                                type_size(12.5, p.muted)
                                    .flex_1()
                                    .min_w_0()
                                    .child("提高额度可能增加模型费用。"),
                            )
                            .child(self.button(
                                "discard-limits",
                                "撤销",
                                Act::SetLimits(None),
                                false,
                            ))
                            .child(self.button(
                                "save-limits",
                                "保存额度",
                                Act::Command("save_limits", json!(edits)),
                                true,
                            )),
                    )
                })
            })
    }

    fn trend(&self, days: &[Day]) -> Div {
        let p = self.p;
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
                            format!("{first} 至 {}", group[group.len() - 1].date)
                        };
                        let tooltip = format!("{label}  ·  {n} 次请求");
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
        let header = self
            .column()
            .gap(px(17.))
            .child(title(25., p.text).child("AI 与用量"))
            .when(!self.d.sample, |e| e.child(self.ai_tabs()))
            .when(self.d.sample, |e| {
                e.child(
                    row()
                        .gap(px(7.))
                        .flex_wrap()
                        .child(self.button(
                            "tab-usage",
                            "概览与外观",
                            Act::Ai(AiAction::Tab(AiTab::Usage)),
                            self.d.ai.tab != AiTab::General,
                        ))
                        .child(self.button(
                            "tab-general",
                            "资料库与 MCP",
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
                .gap(px(5.))
                .child(type_size(12., p.muted).child(label))
                .child(title(19., p.text).truncate().child(value))
        };
        let intervals = [7, 30, 90, 365].into_iter().map(|days| {
            self.button(
                ("days", days as usize),
                format!("{days} 天"),
                Act::Go(Route::Settings(days)),
                days == u.days,
            )
        });
        let counts = row()
            .w_full()
            .gap(px(14.))
            .py(px(15.))
            .border_y_1()
            .border_color(rgb(p.line))
            .child(stat("请求次数", format_thousands(info.requests)))
            .child(stat(
                "Token 总量",
                info.tokens
                    .map(format_thousands)
                    .unwrap_or_else(|| "—".into()),
            ))
            .child(stat("成功率", percentage(info.success_rate)))
            .child(stat("缓存命中率", percentage(info.cache_rate)));
        let active_tz = if !u.timezone.is_empty() {
            u.timezone.as_str()
        } else if !u.default_timezone.is_empty() {
            u.default_timezone.as_str()
        } else {
            "UTC"
        };
        header
            .child(self.model(u.config.as_ref()))
            .child(
                row()
                    .w_full()
                    .flex_wrap()
                    .gap(px(8.))
                    .mt(px(9.))
                    .child(title(17., p.text).flex_shrink_0().child("模型用量"))
                    .child(fill())
                    .children(intervals),
            )
            .child(
                row()
                    .w_full()
                    .flex_wrap()
                    .gap(px(6.))
                    .child(type_size(12., p.muted).child("币种"))
                    .children(["USD", "CNY"].into_iter().map(|cur| {
                        self.button(
                            format!("cur-{cur}"),
                            cur,
                            Act::SetUsagePrefs {
                                currency: Some(cur.into()),
                                timezone: None,
                            },
                            u.currency == cur,
                        )
                    }))
                    .child(fill())
                    .child(type_size(12., p.muted).child(format!("时区：{active_tz}")))
                    .children(
                        ["UTC", "Asia/Shanghai", "America/New_York"]
                            .into_iter()
                            .map(|tz| {
                                self.button(
                                    format!("tz-{tz}"),
                                    tz,
                                    Act::SetUsagePrefs {
                                        currency: None,
                                        timezone: Some(tz.into()),
                                    },
                                    active_tz == tz,
                                )
                            }),
                    ),
            )
            .child(counts)
            .when(info.requests > 0, |e| e.child(self.trend(&u.trend)))
            .child(type_size(12.5, p.muted).child(if info.requests == 0 {
                "这段时间没有模型请求。".into()
            } else {
                format!(
                    "{} 次请求有 Token 记录。缺少计量数据时显示「—」。",
                    format_thousands(info.token_requests)
                )
            }))
            .when_some(info.cost.as_ref(), |e, cost| {
                e.child(type_size(13., p.muted).child(format!(
                    "按当前单价估算，{} 次请求约 {} {}。",
                    format_thousands(info.cost_requests),
                    format_cost(cost),
                    u.currency
                )))
            })
            .children(u.models.iter().enumerate().map(|(i, m)| {
                let prov = m.provider.clone().unwrap_or_default();
                let mod_name = m.model.clone().unwrap_or_default();
                let editing = self.d.editing_price.as_ref()
                    == Some(&(prov.clone(), mod_name.clone(), u.currency.clone()));
                col()
                    .w_full()
                    .gap(px(6.))
                    .child(
                        row()
                            .w_full()
                            .gap(px(12.))
                            .py(px(7.))
                            .child(
                                col()
                                    .flex_1()
                                    .child(title(14., p.text).truncate().child(
                                        if mod_name.is_empty() {
                                            "历史记录".to_owned()
                                        } else {
                                            mod_name.clone()
                                        },
                                    ))
                                    .child(type_size(12., p.hint).truncate().child(prov.clone())),
                            )
                            .child(
                                type_size(13., p.ink)
                                    .child(format!("{} 次", format_thousands(m.requests))),
                            )
                            .child(
                                type_size(13., p.ink).child(
                                    m.tokens
                                        .map(|v| format!("{} Token", format_thousands(v)))
                                        .unwrap_or_else(|| "—".into()),
                                ),
                            )
                            .when(
                                !self.d.sample && !prov.is_empty() && !mod_name.is_empty(),
                                |r| {
                                    r.child(self.button(
                                        ("edit-price", i),
                                        "设置单价",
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
                                    div().w(px(140.)).child(
                                        Input::new(&self.d.price_input).aria_label(format!(
                                            "{} 输入单价/百万Token",
                                            u.currency
                                        )),
                                    ),
                                )
                                .child(
                                    div().w(px(140.)).child(
                                        Input::new(&self.d.price_output).aria_label(format!(
                                            "{} 输出单价/百万Token",
                                            u.currency
                                        )),
                                    ),
                                )
                                .child(
                                    div().w(px(140.)).child(
                                        Input::new(&self.d.price_cache).aria_label(format!(
                                            "{} 缓存单价/百万Token",
                                            u.currency
                                        )),
                                    ),
                                )
                                .child(self.button("save-price", "保存", Act::SaveModelPrice, true))
                                .child(self.button(
                                    "cancel-price",
                                    "取消",
                                    Act::CancelPrice,
                                    false,
                                )),
                        )
                    })
            }))
            .child(
                row()
                    .mt(px(16.))
                    .child(title(16., p.text).child("窗口外观"))
                    .child(fill())
                    .gap(px(7.))
                    .children(
                        [
                            (ColorScheme::System, "跟随系统"),
                            (ColorScheme::Light, "浅色"),
                            (ColorScheme::Dark, "深色"),
                        ]
                        .into_iter()
                        .map(|(choice, label)| {
                            self.button(
                                label,
                                label,
                                Act::SetTheme(choice),
                                self.d.nav.theme == choice,
                            )
                        }),
                    ),
            )
            .child(
                row()
                    .mt(px(12.))
                    .pt(px(12.))
                    .border_t_1()
                    .border_color(rgb(p.line))
                    .child(type_size(12., p.hint).child("客户端版本"))
                    .child(fill())
                    .child(type_size(12., p.muted).child(format!(
                        "纸燕 · Siftark v{} (Build {})",
                        env!("CARGO_PKG_VERSION"),
                        env!("CLIP_BUNDLE_BUILD")
                    ))),
            )
    }
}

#[cfg(test)]
mod tests {
    use super::{Limit, Limits, percentage};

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
}
