//! A paged view of explicitly fetched previews. Nothing here opens a connection.
use super::*;

const PAGE: usize = 12;

impl Ui<'_, '_> {
    pub(super) fn updates(&self, list: &SourceList, group: usize) -> Div {
        let d = self.d;
        let p = self.p;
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
        let mut page = self
            .column()
            .max_w(px(788.))
            .pt(px(37.))
            .gap(px(13.))
            .child(
                row()
                    .gap(px(10.))
                    .child(title(25., p.text).child("合并收件"))
                    .child(fill())
                    .child(self.button("feed-list", "我的订阅", Act::Go(Route::Inbox(None)), false))
                    .when(!sources.is_empty(), |e| {
                        if busy {
                            e.child(self.button(
                                "stop-group",
                                if state.stopping {
                                    "即将停止"
                                } else {
                                    "停止"
                                },
                                Act::Collect(Collect::StopGroup),
                                false,
                            ))
                        } else {
                            e.child(self.button(
                                "refresh-group",
                                format!("检查 {} 个来源", sources.len()),
                                Act::Collect(Collect::SyncGroup(false)),
                                true,
                            ))
                        }
                    }),
            );
        if sources.is_empty() {
            return page.child(self.empty(
                "rss",
                "这组没有订阅",
                "返回我的订阅，选择其他来源或导入 OPML。",
            ));
        }
        if list.groups() > 1 {
            page = page.child(
                row()
                    .gap(px(10.))
                    .when(group > 0, |e| {
                        e.child(self.icon(
                            "prev-source-group",
                            "chevron-left",
                            "上一组",
                            Act::Go(Route::Updates(group - 1)),
                        ))
                    })
                    .child(title(13., p.ink).child(format!(
                        "来源组  {} / {}",
                        group + 1,
                        list.groups()
                    )))
                    .when(group + 1 < list.groups(), |e| {
                        e.child(self.icon(
                            "next-source-group",
                            "chevron-right",
                            "下一组",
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
                    "本机示例，不访问外部网站。"
                } else if d.nav.ai_ready {
                    "检查时仅取公开目录。收藏后按当前 AI 设置整理，可能产生模型用量。"
                } else {
                    "只在检查时读取这组公开目录。选择收藏后才获取正文。"
                })),
        );
        if busy {
            let name = sources
                .iter()
                .find(|s| Some(s.url.as_str()) == d.reading_index())
                .map(|s| s.title.as_str())
                .unwrap_or_default();
            page = page.child(
                row()
                    .gap(px(8.))
                    .child(glyph("refresh-cw", 14., p.accent))
                    .child(type_size(13., p.accent).truncate().child(format!(
                        "正在读取   {} / {}    {name}",
                        state.total - state.pending.len(),
                        state.total
                    ))),
            );
        } else if !failures.is_empty() {
            page = page.child(
                row()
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
                        format!("重试 {} 个失败来源", failures.len()),
                        Act::Collect(Collect::SyncGroup(true)),
                        false,
                    )),
            );
        }
        let mut stories = collect.stories(sources);
        let fresh = stories.iter().filter(|s| s.item.id.is_none()).count();
        page = page.child(
            row()
                .gap(px(8.))
                .mt(px(6.))
                .child(type_size(13., p.muted).truncate().flex_1().child(format!(
                    "已读目录 {ready}/{}    {} 条   ·   未收藏 {fresh}",
                    sources.len(),
                    stories.len()
                )))
                .when(!stories.is_empty(), |e| {
                    e.child(self.button(
                        "unseen",
                        if collect.unseen_only {
                            "显示全部"
                        } else {
                            "只看未收藏"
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
                    "还没有收到文章",
                    "检查本组来源，按发布日期合并阅读。重复文章只出现一次。",
                )
            } else if collect.unseen_only {
                ("暂时没有未收藏的文章", "试试显示全部，或检查其他来源。")
            } else {
                ("目录里没有可用文章", "可以回到我的订阅，单独查看每个来源。")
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
                                    "查看来源",
                                    Act::Go(Route::Inbox(Some(s.source.url.clone()))),
                                )),
                        )
                        .child(self.feed_item(&s.source.url, s.index, slot, s.item))
                })),
        )
        .when(pages > 1, |e| {
            e.child(
                row()
                    .justify_center()
                    .gap(px(10.))
                    .when(current > 0, |e| {
                        e.child(self.button(
                            "previous-stories",
                            "上一页",
                            Act::Collect(Collect::DigestPage(current - 1)),
                            false,
                        ))
                    })
                    .child(type_size(13., p.muted).child(format!("{} / {pages}", current + 1)))
                    .when(current + 1 < pages, |e| {
                        e.child(self.button(
                            "next-stories",
                            "下一页",
                            Act::Collect(Collect::DigestPage(current + 1)),
                            false,
                        ))
                    }),
            )
        })
    }
}
