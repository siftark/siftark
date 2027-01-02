//! A paged view of explicitly fetched previews. Nothing here opens a connection.
use super::*;
use crate::i18n::UiLocale;

const PAGE: usize = 12;

impl Ui<'_, '_> {
    pub(super) fn updates(&self, list: &SourceList, group: usize) -> Div {
        let d = self.d;
        let p = self.p;
        let locale = d.locale;
        let collect = &d.collect;
        let state = &collect.updates;
        let sources = list.group(group);
        let busy = d.updating_group();
        let failures = sources
            .iter()
            .filter_map(|s| state.errors.get(&s.url).map(|error| (s, error)))
            .collect::<Vec<_>>();
        let ready = sources
            .iter()
            .filter(|s| collect.feed(&s.url).is_some() && !state.errors.contains_key(&s.url))
            .count();
        let check_label = match locale {
            UiLocale::ZhCn => format!("检查 {} 个来源", sources.len()),
            UiLocale::EnUs => {
                if sources.len() == 1 {
                    "Check 1 Feed".into()
                } else {
                    format!("Check {} Feeds", sources.len())
                }
            }
        };
        let mut page = self
            .column()
            .max_w(px(788.))
            .pt(px(37.))
            .gap(px(13.))
            .child(
                row()
                    .w_full()
                    .flex_wrap()
                    .gap(px(10.))
                    .child(title(25., p.text).child(self.t("合并收件", "Combined Feed")))
                    .child(fill())
                    .child(self.button(
                        "feed-list",
                        self.t("我的订阅", "Subscriptions"),
                        Act::Go(Route::Inbox(None)),
                        false,
                    ))
                    .when(!sources.is_empty(), |e| {
                        if busy {
                            e.child(self.button(
                                "stop-group",
                                if state.stopping {
                                    self.t("即将停止", "Stopping…")
                                } else {
                                    self.t("停止", "Stop")
                                },
                                Act::Collect(Collect::StopGroup),
                                false,
                            ))
                        } else {
                            e.child(self.button(
                                "refresh-group",
                                check_label,
                                Act::Collect(Collect::SyncGroup(false)),
                                true,
                            ))
                        }
                    }),
            );
        if sources.is_empty() {
            return page.child(self.empty(
                "rss",
                self.t("这组没有订阅", "No feeds in this group"),
                self.t(
                    "返回我的订阅，选择其他来源或导入 OPML。",
                    "Go back to Subscriptions to pick another feed or import an OPML list.",
                ),
            ));
        }
        if list.groups() > 1 {
            let group_label = match locale {
                UiLocale::ZhCn => format!("来源组  {} / {}", group + 1, list.groups()),
                UiLocale::EnUs => format!("Group {} / {}", group + 1, list.groups()),
            };
            page = page.child(
                row()
                    .flex_wrap()
                    .gap(px(10.))
                    .when(group > 0, |e| {
                        e.child(self.icon(
                            "prev-source-group",
                            "chevron-left",
                            self.t("上一组", "Previous group"),
                            Act::Go(Route::Updates(group - 1)),
                        ))
                    })
                    .child(title(13., p.ink).child(group_label))
                    .when(group + 1 < list.groups(), |e| {
                        e.child(self.icon(
                            "next-source-group",
                            "chevron-right",
                            self.t("下一组", "Next group"),
                            Act::Go(Route::Updates(group + 1)),
                        ))
                    }),
            );
        }
        let names = sources
            .iter()
            .map(|s| s.title.as_str())
            .collect::<Vec<_>>()
            .join("   ·   ");
        page = page.child(
            col()
                .gap(px(5.))
                .child(type_size(13., p.ink).line_clamp(3).child(names))
                .child(type_size(12.5, p.muted).child(if d.sample {
                    self.t(
                        "本机示例，不访问外部网站。",
                        "Local sample feeds — no external network requests.",
                    )
                } else if d.nav.ai_ready {
                    self.t(
                        "检查时仅取公开目录。收藏后按当前 AI 设置整理，可能产生模型用量。",
                        "Checks fetch public feed indexes only. Clipped articles use your AI settings and may incur model usage.",
                    )
                } else {
                    self.t(
                        "只在检查时读取这组公开目录。选择收藏后才获取正文。",
                        "Reads public feed indexes only when checked. Full text is fetched only when you clip an item.",
                    )
                })),
        );
        if busy {
            let name = sources
                .iter()
                .find(|s| Some(s.url.as_str()) == d.reading_index())
                .map(|s| s.title.as_str())
                .unwrap_or_default();
            let done = state.total - state.pending.len();
            let reading_label = match locale {
                UiLocale::ZhCn => format!("正在读取   {done} / {}    {name}", state.total),
                UiLocale::EnUs => format!("Checking {done} / {}  {name}", state.total),
            };
            page = page.child(
                row()
                    .gap(px(8.))
                    .child(glyph("refresh-cw", 14., p.accent))
                    .child(type_size(13., p.accent).truncate().child(reading_label)),
            );
        } else if !failures.is_empty() {
            let retry_label = match locale {
                UiLocale::ZhCn => format!("重试 {} 个失败来源", failures.len()),
                UiLocale::EnUs => format!("Retry {} Failed", failures.len()),
            };
            page = page.child(
                row()
                    .w_full()
                    .flex_wrap()
                    .gap(px(11.))
                    .child(
                        col()
                            .flex_1()
                            .min_w_0()
                            .gap(px(4.))
                            .children(failures.iter().map(|(s, error)| {
                                type_size(13., p.amber)
                                    .line_clamp(2)
                                    .child(format!("{} · {}", s.title, error))
                            })),
                    )
                    .child(self.button(
                        "retry-group",
                        retry_label,
                        Act::Collect(Collect::SyncGroup(true)),
                        false,
                    )),
            );
        }
        let mut stories = collect.stories(sources);
        let fresh = stories.iter().filter(|s| s.item.id.is_none()).count();
        let stats_label = match locale {
            UiLocale::ZhCn => format!(
                "已读目录 {ready}/{}    {} 条   ·   未收藏 {fresh}",
                sources.len(),
                stories.len()
            ),
            UiLocale::EnUs => format!(
                "Loaded {ready}/{} feeds · {} items · {fresh} unclipped",
                sources.len(),
                stories.len()
            ),
        };
        page = page.child(
            row()
                .w_full()
                .flex_wrap()
                .gap(px(8.))
                .mt(px(6.))
                .child(
                    type_size(13., p.muted)
                        .truncate()
                        .flex_1()
                        .child(stats_label),
                )
                .when(!stories.is_empty(), |e| {
                    e.child(self.button(
                        "unseen",
                        if collect.unseen_only {
                            self.t("显示全部", "Show All")
                        } else {
                            self.t("只看未收藏", "Unclipped Only")
                        },
                        Act::Collect(Collect::Filter(!collect.unseen_only)),
                        false,
                    ))
                }),
        );
        if collect.unseen_only {
            stories.retain(|s| s.item.id.is_none());
        }
        if stories.is_empty() {
            if busy {
                return page;
            }
            let (head, help) = if ready == 0 {
                (
                    self.t("还没有收到文章", "No articles loaded yet"),
                    self.t(
                        "检查本组来源，按发布日期合并阅读。重复文章只出现一次。",
                        "Check this group to combine posts by date. Duplicates appear only once.",
                    ),
                )
            } else if collect.unseen_only {
                (
                    self.t("暂时没有未收藏的文章", "No unclipped articles"),
                    self.t(
                        "试试显示全部，或检查其他来源。",
                        "Try showing all items, or check another feed group.",
                    ),
                )
            } else {
                (
                    self.t("目录里没有可用文章", "No usable articles found"),
                    self.t(
                        "可以回到我的订阅，单独查看每个来源。",
                        "Return to Subscriptions to inspect individual feeds.",
                    ),
                )
            };
            return page.child(self.empty("rss", head, help));
        }
        let pages = stories.len().div_ceil(PAGE);
        let current = state.page.min(pages - 1);
        let visible = stories.iter().skip(current * PAGE).take(PAGE);
        page.child(
            col()
                .gap(px(5.))
                .children(visible.enumerate().map(|(slot, s)| {
                    col()
                        .gap(px(5.))
                        .child(
                            row()
                                .gap(px(7.))
                                .child(glyph("rss", 13., p.amber))
                                .child(
                                    title(12.5, p.ink)
                                        .truncate()
                                        .flex_1()
                                        .child(s.source.title.clone()),
                                )
                                .child(self.icon(
                                    ("source", slot),
                                    "arrow-up-right",
                                    self.t("查看来源", "Open feed"),
                                    Act::Go(Route::Inbox(Some(s.source.url.clone()))),
                                )),
                        )
                        .child(self.feed_item(&s.source.url, s.index, slot, s.item))
                })),
        )
        .when(pages > 1, |e| {
            e.child(
                row()
                    .w_full()
                    .flex_wrap()
                    .justify_center()
                    .gap(px(10.))
                    .when(current > 0, |e| {
                        e.child(self.button(
                            "previous-stories",
                            self.t("上一页", "Previous"),
                            Act::Collect(Collect::DigestPage(current - 1)),
                            false,
                        ))
                    })
                    .child(type_size(13., p.muted).child(format!("{} / {pages}", current + 1)))
                    .when(current + 1 < pages, |e| {
                        e.child(self.button(
                            "next-stories",
                            self.t("下一页", "Next"),
                            Act::Collect(Collect::DigestPage(current + 1)),
                            false,
                        ))
                    }),
            )
        })
    }
}
