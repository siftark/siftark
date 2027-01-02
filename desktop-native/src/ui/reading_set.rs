use super::*;

impl Ui<'_, '_> {
    pub(super) fn reading_controls(&self, set: &ReadingSet, i: usize) -> Div {
        let p = self.p;
        row()
            .gap(px(9.))
            .mb(px(15.))
            .child(
                press("reading-home", Act::Go(set.home.clone()), self.cx)
                    .flex()
                    .items_center()
                    .gap(px(6.))
                    .rounded(px(7.))
                    .px(px(7.))
                    .py(px(4.))
                    .hover(move |e| e.bg(rgb(p.soft)))
                    .child(glyph("sunrise", 16., p.muted))
                    .child(title(13., p.ink).child(self.t("今日选读", "Today"))),
            )
            .child(type_size(13., p.muted).child(format!("{} / {}", i + 1, set.items.len())))
            .child(fill())
            .when(i > 0, |d| {
                d.child(self.icon(
                    "prev-reading",
                    "chevron-left",
                    self.t("上一篇", "Previous"),
                    Act::Go(set.route(i - 1)),
                ))
            })
            .when(i + 1 < set.items.len(), |d| {
                d.child(self.icon(
                    "next-reading",
                    "chevron-right",
                    self.t("下一篇，保留未读状态", "Next (keep unread)"),
                    Act::Go(set.route(i + 1)),
                ))
            })
    }
    pub(super) fn end_of_reading(&self, set: &ReadingSet, i: usize, read: bool) -> Div {
        let p = self.p;
        let next = set.items.get(i + 1);
        let prompt = match (read, next.is_some()) {
            (false, true) => self.t("读完并继续", "Finish & Next"),
            (false, false) => self.t("读完，回到今日", "Finish & Return"),
            (true, true) => self.t("下一篇", "Next"),
            (true, false) => self.t("回到今日", "Back to Today"),
        };
        row()
            .mt(px(25.))
            .pt(px(18.))
            .gap(px(12.))
            .flex_wrap()
            .border_t_1()
            .border_color(rgb(p.line))
            .child(
                col()
                    .flex_1()
                    .gap(px(3.))
                    .child(type_size(12., p.muted).child(if next.is_some() {
                        self.t("下一篇", "Up Next")
                    } else {
                        self.t("本组最后一篇", "Last in Session")
                    }))
                    .when_some(next, |d, (_, name)| {
                        d.child(title(15., p.ink).line_clamp(2).child(name.clone()))
                    })
                    .when(next.is_none(), |d| {
                        d.child(title(15., p.ink).child(self.t("回到今日选读", "Back to Today")))
                    }),
            )
            .child(self.button("finish-reading", prompt, Act::ReadThrough, true))
    }
}
