use super::*;

impl Ui<'_, '_> {
    pub(super) fn figure(&self, kind: &'static str, index: usize, image: &Figure) -> Div {
        let p = self.p;
        let fallback_msg = self.t("这张图片无法显示。", "This image couldn't be displayed.");
        let frame = col()
            .flex_shrink_0()
            .w_full()
            .mt(px(11.))
            .mb(px(18.))
            .gap(px(7.));
        let image_part = if let Some(path) = image.path_arc() {
            press((kind, index), Act::Preview(Some(image.clone())), self.cx)
                .w_full()
                .rounded(px(11.))
                .overflow_hidden()
                .bg(rgb(p.soft))
                .hover(|s| s.opacity(0.9))
                .child(
                    img(path)
                        .w_full()
                        .h(px(310.))
                        .object_fit(ObjectFit::Contain)
                        .with_fallback(move || {
                            type_size(13., p.muted)
                                .p(px(16.))
                                .child(fallback_msg)
                                .into_any_element()
                        }),
                )
                .into_any_element()
        } else {
            row()
                .w_full()
                .gap(px(7.))
                .rounded(px(8.))
                .p(px(12.))
                .bg(rgb(p.soft))
                .child(glyph("image", 16., p.hint))
                .child(
                    type_size(13., p.muted)
                        .flex_1()
                        .min_w_0()
                        .child(image.status.clone().unwrap_or_default()),
                )
                .audit_landmark("figure-placeholder")
                .into_any_element()
        };
        frame
            .child(image_part)
            .when(!image.caption.is_empty(), |e| {
                e.child(
                    type_size(12.5, p.muted)
                        .text_center()
                        .child(image.caption.clone()),
                )
            })
    }

    pub(super) fn preview(&self, image: &Figure) -> Stateful<Div> {
        let fallback_msg = self.t("这张图片无法显示。", "This image couldn't be displayed.");
        let Some(path) = image.path_arc() else {
            return press("picture-preview", Act::Preview(None), self.cx)
                .absolute()
                .inset_0()
                .occlude()
                .flex()
                .items_center()
                .justify_center()
                .bg(rgba(0x14151bf5))
                .child(type_size(14., 0xf3f3f3).child(fallback_msg));
        };
        press("picture-preview", Act::Preview(None), self.cx)
            .absolute()
            .inset_0()
            .occlude()
            .flex()
            .flex_col()
            .bg(rgba(0x14151bf5))
            .px(px(36.))
            .pt(px(24.))
            .pb(px(18.))
            .gap(px(14.))
            .child(
                row()
                    .child(fill())
                    .child(
                        type_size(13., 0xcacbd1)
                            .child(self.t("点击图片或按 Esc 返回", "Click or press Esc to close")),
                    )
                    .child(glyph("x", 18., 0xffffff).ml(px(9.))),
            )
            .child(
                img(path)
                    .flex_1()
                    .min_h_0()
                    .w_full()
                    .object_fit(ObjectFit::Contain)
                    .with_fallback(move || {
                        type_size(14., 0xf3f3f3)
                            .p(px(22.))
                            .child(fallback_msg)
                            .into_any_element()
                    }),
            )
            .when(!image.caption.is_empty(), |e| {
                e.child(
                    type_size(14., 0xf2f2f4)
                        .text_center()
                        .child(image.caption.clone()),
                )
            })
    }
}
