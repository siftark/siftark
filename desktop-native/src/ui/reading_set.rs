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
                    .child(title(13., p.ink).child("今日选读")),
            )
            .child(type_size(13., p.muted).child(format!("{} / {}", i + 1, set.items.len())))
            .child(fill())
            .when(i > 0, |d| {
                d.child(self.icon(
                    "prev-reading",
                    "chevron-left",
                    "上一篇",
                    Act::Go(set.route(i - 1)),
                ))
            })
            .when(i + 1 < set.items.len(), |d| {
                d.child(self.icon(
                    "next-reading",
                    "chevron-right",
                    "下一篇，保留未读状态",
                    Act::Go(set.route(i + 1)),
                ))
            })
    }
    pub(super) fn end_of_reading(&self, set: &ReadingSet, i: usize, read: bool) -> Div {
        let p = self.p;
        let next = set.items.get(i + 1);
        let prompt = match (read, next.is_some()) {
            (false, true) => "读完并继续",
            (false, false) => "读完，回到今日",
            (true, true) => "下一篇",
            (true, false) => "回到今日",
        };
        row()
            .mt(px(25.))
            .pt(px(18.))
            .gap(px(12.))
            .border_t_1()
            .border_color(rgb(p.line))
            .child(
                col()
                    .flex_1()
                    .gap(px(3.))
                    .child(type_size(12., p.muted).child(if next.is_some() {
                        "下一篇"
                    } else {
                        "本组最后一篇"
                    }))
                    .when_some(next, |d, (_, name)| {
                        d.child(title(15., p.ink).line_clamp(2).child(name.clone()))
                    })
                    .when(next.is_none(), |d| {
                        d.child(title(15., p.ink).child("回到今日选读"))
                    }),
            )
            .child(self.button("finish-reading", prompt, Act::ReadThrough, true))
    }
}
