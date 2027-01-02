//! Transparent, zero-release-cost GPUI layout geometry audit for headless and offscreen tests.
//!
//! Under `#[cfg(not(feature = "ui-test"))]`, all helpers compile away to identity.
//! Under `#[cfg(feature = "ui-test")]`, `AuditBox<E>` records exact post-layout
//! `Bounds<Pixels>`, active `content_mask`, parent nesting, and actual paint visibility without
//! altering Taffy layout.

#[cfg(not(feature = "ui-test"))]
mod imp {
    pub(in crate::ui) trait AuditExt: Sized {
        #[inline(always)]
        fn audit_landmark(self, _name: &'static str) -> Self {
            self
        }
        #[inline(always)]
        fn audit_bleed(self, _name: &'static str, _bleed_x: f32) -> Self {
            self
        }
        #[inline(always)]
        fn audit_overlay(self, _name: &'static str) -> Self {
            self
        }
    }
    impl<T: Sized> AuditExt for T {}
}

#[cfg(feature = "ui-test")]
mod imp {
    use anyhow::{Result, bail};
    use gpui::{
        App, Bounds, Element, ElementId, GlobalElementId, InspectorElementId, IntoElement,
        LayoutId, Pixels, Size, Window, px, size,
    };
    use std::cell::RefCell;

    #[derive(Clone, Debug)]
    pub(crate) struct AuditNode {
        pub(crate) name: &'static str,
        pub(crate) bounds: Bounds<Pixels>,
        pub(crate) content_mask: Bounds<Pixels>,
        pub(crate) parent: Option<usize>,
        pub(crate) is_overlay: bool,
        pub(crate) bleed_x: f32,
        pub(crate) painted: bool,
    }

    #[derive(Default)]
    struct AuditState {
        nodes: Vec<AuditNode>,
        stack: Vec<usize>,
    }

    thread_local! {
        static AUDIT: RefCell<AuditState> = RefCell::new(AuditState::default());
    }

    pub(crate) fn clear_audit() {
        AUDIT.with_borrow_mut(|state| {
            state.nodes.clear();
            state.stack.clear();
        });
    }

    pub(crate) fn snapshot_audit() -> Vec<AuditNode> {
        AUDIT.with_borrow(|state| state.nodes.clone())
    }

    pub(in crate::ui) trait AuditExt: Element + IntoElement + Sized {
        fn audit_landmark(self, name: &'static str) -> AuditBox<Self> {
            AuditBox {
                inner: self,
                name,
                is_overlay: false,
                bleed_x: 0.0,
            }
        }
        fn audit_bleed(self, name: &'static str, bleed_x: f32) -> AuditBox<Self> {
            AuditBox {
                inner: self,
                name,
                is_overlay: false,
                bleed_x,
            }
        }
        fn audit_overlay(self, name: &'static str) -> AuditBox<Self> {
            AuditBox {
                inner: self,
                name,
                is_overlay: true,
                bleed_x: 0.0,
            }
        }
    }
    impl<T: Element + IntoElement + Sized> AuditExt for T {}

    pub(in crate::ui) struct AuditBox<E> {
        inner: E,
        name: &'static str,
        is_overlay: bool,
        bleed_x: f32,
    }

    impl<E: Element> Element for AuditBox<E> {
        type RequestLayoutState = E::RequestLayoutState;
        type PrepaintState = (E::PrepaintState, usize);

        fn id(&self) -> Option<ElementId> {
            self.inner.id()
        }

        fn source_location(&self) -> Option<&'static std::panic::Location<'static>> {
            self.inner.source_location()
        }

        fn request_layout(
            &mut self,
            id: Option<&GlobalElementId>,
            inspector_id: Option<&InspectorElementId>,
            window: &mut Window,
            cx: &mut App,
        ) -> (LayoutId, Self::RequestLayoutState) {
            self.inner.request_layout(id, inspector_id, window, cx)
        }

        fn prepaint(
            &mut self,
            id: Option<&GlobalElementId>,
            inspector_id: Option<&InspectorElementId>,
            bounds: Bounds<Pixels>,
            request_layout: &mut Self::RequestLayoutState,
            window: &mut Window,
            cx: &mut App,
        ) -> Self::PrepaintState {
            let content_mask = window.content_mask().bounds;
            let idx = AUDIT.with_borrow_mut(|state| {
                let parent = state.stack.last().copied();
                let idx = state.nodes.len();
                state.nodes.push(AuditNode {
                    name: self.name,
                    bounds,
                    content_mask,
                    parent,
                    is_overlay: self.is_overlay,
                    bleed_x: self.bleed_x,
                    painted: false,
                });
                state.stack.push(idx);
                idx
            });
            let inner_state =
                self.inner
                    .prepaint(id, inspector_id, bounds, request_layout, window, cx);
            AUDIT.with_borrow_mut(|state| {
                state.stack.pop();
            });
            (inner_state, idx)
        }

        fn paint(
            &mut self,
            id: Option<&GlobalElementId>,
            inspector_id: Option<&InspectorElementId>,
            bounds: Bounds<Pixels>,
            request_layout: &mut Self::RequestLayoutState,
            prepaint: &mut Self::PrepaintState,
            window: &mut Window,
            cx: &mut App,
        ) {
            let idx = prepaint.1;
            if !self.is_overlay {
                AUDIT.with_borrow_mut(|state| {
                    if let Some(node) = state.nodes.get_mut(idx) {
                        node.painted = true;
                    }
                });
            }
            self.inner.paint(
                id,
                inspector_id,
                bounds,
                request_layout,
                &mut prepaint.0,
                window,
                cx,
            );
        }
    }

    struct VisibleProbe {
        target: &'static str,
    }

    impl Element for VisibleProbe {
        type RequestLayoutState = ();
        type PrepaintState = Option<usize>;

        fn id(&self) -> Option<ElementId> {
            None
        }

        fn source_location(&self) -> Option<&'static std::panic::Location<'static>> {
            None
        }

        fn request_layout(
            &mut self,
            _id: Option<&GlobalElementId>,
            _inspector_id: Option<&InspectorElementId>,
            window: &mut Window,
            cx: &mut App,
        ) -> (LayoutId, Self::RequestLayoutState) {
            let style = gpui::Style {
                position: gpui::Position::Absolute,
                size: size(px(0.).into(), px(0.).into()),
                ..Default::default()
            };
            (window.request_layout(style, [], cx), ())
        }

        fn prepaint(
            &mut self,
            _id: Option<&GlobalElementId>,
            _inspector_id: Option<&InspectorElementId>,
            _bounds: Bounds<Pixels>,
            _request_layout: &mut Self::RequestLayoutState,
            _window: &mut Window,
            _cx: &mut App,
        ) -> Self::PrepaintState {
            AUDIT.with_borrow(|state| {
                state
                    .stack
                    .iter()
                    .rev()
                    .copied()
                    .find(|&idx| state.nodes.get(idx).is_some_and(|n| n.name == self.target))
            })
        }

        fn paint(
            &mut self,
            _id: Option<&GlobalElementId>,
            _inspector_id: Option<&InspectorElementId>,
            _bounds: Bounds<Pixels>,
            _request_layout: &mut Self::RequestLayoutState,
            prepaint: &mut Self::PrepaintState,
            _window: &mut Window,
            _cx: &mut App,
        ) {
            if let Some(idx) = *prepaint {
                AUDIT.with_borrow_mut(|state| {
                    if let Some(node) = state.nodes.get_mut(idx) {
                        node.painted = true;
                    }
                });
            }
        }
    }

    pub(in crate::ui) fn audit_visible_probe(name: &'static str) -> impl IntoElement {
        VisibleProbe { target: name }
    }

    pub(super) fn is_non_empty(b: Bounds<Pixels>) -> bool {
        b.size.width > px(0.5) && b.size.height > px(0.5)
    }

    fn vertically_visible(node: &AuditNode) -> bool {
        node.bounds.bottom() > node.content_mask.top()
            && node.bounds.top() < node.content_mask.bottom()
    }

    fn is_container(name: &str) -> bool {
        matches!(
            name,
            "summary-card"
                | "summary-point"
                | "notice-bar"
                | "c-full-banner"
                | "review-actions"
                | "chat-controls"
                | "vault-header"
                | "comments-card"
                | "inbox-banner"
                | "inbox-stats"
                | "figure-placeholder"
                | "details-panel"
                | "search-box"
                | "composer-card"
                | "reader-rail"
        )
    }

    fn is_interactive_control(name: &str) -> bool {
        matches!(
            name,
            "dismiss"
                | "renew"
                | "show-original"
                | "copy-vault"
                | "open-vault"
                | "unseen"
                | "chat-rights"
                | "chat-scope"
                | "summary-toggle"
        )
    }

    fn ancestor_named<'a>(
        nodes: &'a [AuditNode],
        idx: usize,
        name: &str,
    ) -> Option<(usize, &'a AuditNode)> {
        let mut cur = nodes[idx].parent;
        while let Some(p) = cur {
            let node = &nodes[p];
            if node.name == name {
                return Some((p, node));
            }
            cur = node.parent;
        }
        None
    }

    pub(crate) fn assert_layout_clean(viewport: Size<Pixels>) -> Result<()> {
        let nodes = snapshot_audit();
        let eps = px(1.0);
        let mut errors = Vec::new();

        let toolbar_bottom = nodes
            .iter()
            .find(|n| n.name == "app-toolbar" && is_non_empty(n.bounds))
            .map(|n| n.bounds.bottom());

        for (i, node) in nodes.iter().enumerate() {
            if !is_non_empty(node.bounds) {
                if is_interactive_control(node.name)
                    || matches!(
                        node.name,
                        "summary-point-text" | "search-topic-pill" | "details-tag-pill"
                    )
                {
                    errors.push(format!(
                        "collapsed node: {} size=({:.1}x{:.1})",
                        node.name,
                        f32::from(node.bounds.size.width),
                        f32::from(node.bounds.size.height)
                    ));
                }
                continue;
            }
            let b = node.bounds;

            if matches!(node.name, "search-topic-pill" | "details-tag-pill")
                && b.size.width < px(20.0)
            {
                errors.push(format!(
                    "pill crushed: {} width={:.1}",
                    node.name,
                    f32::from(b.size.width)
                ));
            }

            // 1. Viewport horizontal containment.
            if b.left() < -eps || b.right() > viewport.width + eps {
                errors.push(format!(
                    "viewport overflow: {} bounds=({:.1}..{:.1}, {:.1}..{:.1}) viewport_w={:.1}",
                    node.name,
                    f32::from(b.left()),
                    f32::from(b.right()),
                    f32::from(b.top()),
                    f32::from(b.bottom()),
                    f32::from(viewport.width)
                ));
            }

            // 2. Parent-child horizontal containment inside audited containers.
            if let Some(p_idx) = node.parent {
                let parent = &nodes[p_idx];
                if !node.is_overlay && is_container(parent.name) && is_non_empty(parent.bounds) {
                    let bleed = px(node.bleed_x);
                    if b.left() < parent.bounds.left() - bleed - eps
                        || b.right() > parent.bounds.right() + bleed + eps
                    {
                        errors.push(format!(
                            "parent overflow: {} ({:.1}..{:.1}) exceeds {} ({:.1}..{:.1})",
                            node.name,
                            f32::from(b.left()),
                            f32::from(b.right()),
                            parent.name,
                            f32::from(parent.bounds.left()),
                            f32::from(parent.bounds.right()),
                        ));
                    }
                }
            }

            // Also verify direct bullet text never exceeds enclosing summary-card.
            if node.name == "summary-point-text"
                && let Some((_, card)) = ancestor_named(&nodes, i, "summary-card")
                && b.right() > card.bounds.right() + eps
            {
                errors.push(format!(
                    "summary text overflow: {:.1} > card right {:.1}",
                    f32::from(b.right()),
                    f32::from(card.bounds.right())
                ));
            }

            // 3. Key interactive controls must not be horizontally clipped.
            if is_interactive_control(node.name) && vertically_visible(node) {
                let clipped = b.intersect(&node.content_mask);
                if clipped.size.width + px(2.0) < b.size.width {
                    errors.push(format!(
                        "clipped control: {} width={:.1} visible={:.1} mask=({:.1}..{:.1})",
                        node.name,
                        f32::from(b.size.width),
                        f32::from(clipped.size.width),
                        f32::from(node.content_mask.left()),
                        f32::from(node.content_mask.right()),
                    ));
                }
            }

            // 4. Open chat-menu must stay within viewport and below the app toolbar.
            if node.name == "chat-menu" {
                if b.top() < -eps || b.bottom() > viewport.height + eps {
                    errors.push(format!(
                        "chat-menu vertical overflow: {:.1}..{:.1} viewport_h={:.1}",
                        f32::from(b.top()),
                        f32::from(b.bottom()),
                        f32::from(viewport.height)
                    ));
                }
                if let Some(tb) = toolbar_bottom
                    && b.top() < tb - eps
                {
                    errors.push(format!(
                        "chat-menu overlaps toolbar: menu_top={:.1} < toolbar_bottom={:.1}",
                        f32::from(b.top()),
                        f32::from(tb)
                    ));
                }
            }
        }

        // 5. Reader rail must not collide with reader cards, bullets, paragraphs, or hover toolbar.
        if let Some(rail) = nodes
            .iter()
            .find(|n| n.name == "reader-rail" && is_non_empty(n.bounds))
        {
            for node in &nodes {
                if !is_non_empty(node.bounds) {
                    continue;
                }
                if matches!(
                    node.name,
                    "summary-card"
                        | "summary-point"
                        | "summary-point-text"
                        | "paragraph-body"
                        | "comments-card"
                        | "figure-placeholder"
                        | "paragraph-toolbar"
                ) {
                    let overlap_y = node.bounds.bottom() > rail.bounds.top()
                        && node.bounds.top() < rail.bounds.bottom();
                    if overlap_y && node.bounds.right() > rail.bounds.left() - px(4.0) {
                        errors.push(format!(
                            "rail clearance violation: {} right={:.1} rail left={:.1}",
                            node.name,
                            f32::from(node.bounds.right()),
                            f32::from(rail.bounds.left()),
                        ));
                    }
                }
            }
        }

        // 6. Visible paragraph hover toolbars must not overlap own body/meta or previous body.
        let para_boxes: Vec<(usize, &AuditNode)> = nodes
            .iter()
            .enumerate()
            .filter(|(_, n)| n.name == "paragraph-box" && is_non_empty(n.bounds))
            .collect();
        for (pos, &(box_idx, _)) in para_boxes.iter().enumerate() {
            let Some(tb) = nodes.iter().find(|n| {
                n.name == "paragraph-toolbar" && n.parent == Some(box_idx) && is_non_empty(n.bounds)
            }) else {
                continue;
            };
            for sibling in nodes.iter().filter(|n| n.parent == Some(box_idx)) {
                if matches!(sibling.name, "paragraph-body" | "paragraph-meta")
                    && is_non_empty(sibling.bounds)
                    && tb.bounds.intersects(&sibling.bounds)
                {
                    errors.push(format!(
                        "hover toolbar overlaps {}: tb=({:.1}..{:.1},{:.1}..{:.1}) target=({:.1}..{:.1},{:.1}..{:.1})",
                        sibling.name,
                        f32::from(tb.bounds.left()),
                        f32::from(tb.bounds.right()),
                        f32::from(tb.bounds.top()),
                        f32::from(tb.bounds.bottom()),
                        f32::from(sibling.bounds.left()),
                        f32::from(sibling.bounds.right()),
                        f32::from(sibling.bounds.top()),
                        f32::from(sibling.bounds.bottom()),
                    ));
                }
            }
            if pos > 0 {
                let prev_box_idx = para_boxes[pos - 1].0;
                for prev in nodes
                    .iter()
                    .filter(|n| n.parent == Some(prev_box_idx) && n.name == "paragraph-body")
                {
                    if is_non_empty(prev.bounds) && tb.bounds.intersects(&prev.bounds) {
                        errors.push(format!(
                            "hover toolbar overlaps previous paragraph-body: tb_top={:.1} prev_bottom={:.1}",
                            f32::from(tb.bounds.top()),
                            f32::from(prev.bounds.bottom()),
                        ));
                    }
                }
            }
        }

        if errors.is_empty() {
            Ok(())
        } else {
            bail!(
                "layout audit failed ({} violation(s)):\n- {}",
                errors.len(),
                errors.join("\n- ")
            )
        }
    }
}

pub(super) use imp::AuditExt;
#[cfg(feature = "ui-test")]
pub(super) use imp::audit_visible_probe;
#[cfg(feature = "ui-test")]
#[allow(unused_imports)]
pub(crate) use imp::{assert_layout_clean, clear_audit, snapshot_audit};

#[cfg(all(test, feature = "ui-test"))]
mod tests {
    use super::imp::{AuditNode, is_non_empty};
    use super::*;
    use crate::desk::*;
    use crate::protocol::*;
    use crate::ui::Ink;
    use gpui::*;
    use gpui_platform_apple::AppleTextSystem;
    use std::sync::Arc;

    fn sample_nav(ai_ready: bool) -> Nav {
        let mut source_meta = std::collections::HashMap::new();
        source_meta.insert(
            "preprint".into(),
            SourceMeta {
                fg_light: "#2C4A6B".into(),
                bg_light: "#EEF3F8".into(),
                fg_dark: "#9EC1E6".into(),
                bg_dark: "#1E2B3A".into(),
                icon_key: "preprint".into(),
            },
        );
        Nav {
            active_tasks_count: 0,
            pending_actions_count: 0,
            total: 4,
            unread: 4,
            pinned: 0,
            notebook_count: 1,
            topics: vec![Link {
                id: "t1".into(),
                title: "超长无空格专题名称测试用于验证搜索框标签截断不会挤爆输入框边界".into(),
                count: 2,
            }],
            chats: vec![],
            sources: vec![
                Link {
                    id: "youtube".into(),
                    title: "YouTube".into(),
                    count: 1,
                },
                Link {
                    id: "x".into(),
                    title: "X".into(),
                    count: 1,
                },
                Link {
                    id: "github".into(),
                    title: "GitHub".into(),
                    count: 1,
                },
                Link {
                    id: "preprint".into(),
                    title: "Preprint".into(),
                    count: 1,
                },
            ],
            source_meta,
            features: Features {
                vault_enabled: false,
                vault_workbench_prefix: None,
                external_url_prefixes: vec!["https://preprints.example.org/".into()],
                asr_platforms: vec![Link {
                    id: "youtube".into(),
                    title: "YouTube".into(),
                    count: 0,
                }],
                embed_rules: vec![],
                library_root: "/Users/example/Documents/Siftark Library".into(),
                sample: false,
                vault_label: String::new(),
                ..Default::default()
            },
            model: "deepseek-flash".into(),
            ai_ready,
            theme: ColorScheme::Light,
            connections: Some(Connections {
                default: "deepseek-flash".into(),
                answer_limit: 8192,
                revision: "r1".into(),
                cloud: true,
                web: true,
                notes: true,
                calc: true,
                providers: vec![Supplier {
                    id: "p1".into(),
                    name: "DeepSeek".into(),
                    url: "https://api.deepseek.com".into(),
                    enabled: true,
                    has_key: true,
                    recipient: "api.deepseek.com".into(),
                    original: true,
                    allow_local_http: false,
                    models: vec![AiModel {
                        id: "deepseek-flash".into(),
                        name: "deepseek-flash".into(),
                        model: "deepseek-flash".into(),
                        enabled: true,
                        context: 64000,
                        output: 8192,
                        wire: "openai".into(),
                        levels: vec!["none".into(), "high".into()],
                        tools: true,
                    }],
                }],
            }),
            imports: ImportFormats::default(),
            ..Default::default()
        }
    }

    fn adversarial_article() -> Article {
        let long_cjk = "视频围绕技术社区热议的一个架构主题展开：有人分享本地优先知识库的设计取舍，随即引发关于离线可读性、版本绑定与媒体准入边界的讨论，并且给出了五条需要完整换行而绝不能溢出右侧工具栏的长句说明";
        let long_url = "https://example.com/very/long/unbroken/path/segment/with/many/characters/that/must/wrap/cleanly/inside/the/summary/card/and/never/collide/with/rail";
        let long_id = "super_long_unbroken_snake_case_identifier_for_layout_stress_testing_inside_gpui_taffy_flex_rows_0123456789";
        let target = Target {
            id: "r1".into(),
            capture: Some("c1".into()),
            doc: Some("d1".into()),
        };
        Article {
            transcription: None,
            video_metadata: None,
            needs_reparse: false,
            stage_progress: None,
            id: "r1".into(),
            capture: Some("c1".into()),
            title: "技术社区热议：本地优先桌面知识库如何兼顾阅读体验与 AI 可核查引用".into(),
            platform: "YouTube".into(),
            source_kind: "x".into(),
            source_label: "X".into(),
            content_archetype: "rich_article".into(),
            embedded_media: vec![
                EmbeddedMediaRef {
                    kind: "embedded_media".into(),
                    platform: "youtube".into(),
                    native_ref: "yt_audit_1".into(),
                    label: "内嵌视频引用".into(),
                    note: "文章内嵌视频引用，原站未开放直链。可点击链接或本地导入视频单独入库。".into(),
                    resource_id: Some("r_vid_1".into()),
                    has_capture: false,
                },
                EmbeddedMediaRef {
                    kind: "embedded_media".into(),
                    platform: "preprint".into(),
                    native_ref: "pre_audit_2".into(),
                    label: "插件扩展媒体".into(),
                    note: "已独立收录，点击查看".into(),
                    resource_id: Some("r_vid_2".into()),
                    has_capture: true,
                },
            ],
            repairable_images: 3,
            playback: Some(Playback {
                provider: "youtube".into(),
                video_id: "dQw4w9WgXcQ".into(),
                part: None,
                watch_url: "https://www.youtube.com/watch?v=dQw4w9WgXcQ".into(),
                supports_time: true,
                poster: None,
                embed_url: None,
                time_param: None,
            }),
            repo_profile: Some(RepoProfile {
                full_name: "owner/super-long-repository-name-for-audit".into(),
                description: format!("GitHub 仓库简介：{long_cjk}"),
                language: Some("Rust".into()),
                license: Some("MIT".into()),
                default_branch: Some("main".into()),
                stars: Some(12345),
                forks: Some(678),
                open_issues: Some(9),
                topics: vec!["gpui".into(), "macos".into(), "very-long-topic-tag-name-check".into()],
                captured_at: Some("2026-12-29T00:00:00Z".into()),
                source: Some("github_api".into()),
            }),
            avatar: None,
            author_name: Some("非常长的测试作者名称用于验证头部和评论卡片不会横向溢出到工具栏".into()),
            author_handle: Some("very_long_handle_for_overflow_testing_0123456789".into()),
            reply_count: 2,
            post_author: None,
            url: long_url.into(),
            status: "ready".into(),
            label: "已保存".into(),
            message: String::new(),
            action: String::new(),
            pinned: false,
            read: false,
            readable: true,
            overview: format!("概览：{long_cjk}"),
            points: vec![
                PointText {
                    text: format!("1. {long_cjk}"),
                    target: Some(target.clone()),
                },
                PointText {
                    text: format!("2. {long_url}"),
                    target: Some(target.clone()),
                },
                PointText {
                    text: format!("3. {long_id}"),
                    target: None,
                },
                PointText {
                    text: format!("4. 视频引述多国见闻佐证在巴黎东京美国的不同场景下如何提升安全意识与应急反应避免财产损失{long_cjk}"),
                    target: Some(target.clone()),
                },
                PointText {
                    text: "5. 另一位博主讲述叙事差异与事实核查的重要性要求把每条要点都完整保留在灰底卡片之内绝不碰触右侧工具栏".into(),
                    target: Some(target),
                },
            ],
            summary: vec![SummaryLine {
                heading: false,
                text: format!("摘要正文 {long_cjk}"),
                refs: vec![],
            }],
            summary_clipped: false,
            docs: vec![
                Block {
                    id: "d0".into(),
                    kind: "heading".into(),
                    text: "第一节：无空格长标题测试与悬浮工具栏垂直间距检查".into(),
                    pos: Some(0),
                    ms: None,
                    end_ms: None,
                    time_precision: None,
                    translated: None,
                    before: vec![],
                    after: vec![],
                    parts: vec![],
                    translated_parts: vec![],
                    x_role: Some("main".into()),
                    x_post: Some("p0".into()),
                },
                Block {
                    id: "d1".into(),
                    kind: "paragraph".into(),
                    text: format!("正常正文段落：{long_cjk}"),
                    pos: Some(1),
                    ms: None,
                    end_ms: None,
                    time_precision: None,
                    translated: None,
                    before: vec![],
                    after: vec![],
                    parts: vec![],
                    translated_parts: vec![],
                    x_role: Some("main".into()),
                    x_post: Some("p0".into()),
                },
                Block {
                    id: "d2".into(),
                    kind: "paragraph".into(),
                    text: "带时间戳与书签标记的段落，悬浮工具栏不得覆盖左上角时间文字。".into(),
                    pos: Some(2),
                    ms: Some(15_000),
                    end_ms: Some(20_000),
                    time_precision: Some("exact".into()),
                    translated: None,
                    before: vec![],
                    after: vec![],
                    parts: vec![],
                    translated_parts: vec![],
                    x_role: Some("main".into()),
                    x_post: Some("p0".into()),
                },
                Block {
                    id: "d3".into(),
                    kind: "paragraph".into(),
                    text: "引用帖第一段：验证引用卡片内悬浮工具栏不会顶到卡片标题。".into(),
                    pos: Some(3),
                    ms: None,
                    end_ms: None,
                    time_precision: None,
                    translated: None,
                    before: vec![],
                    after: vec![],
                    parts: vec![],
                    translated_parts: vec![],
                    x_role: Some("quote".into()),
                    x_post: Some("q1".into()),
                },
                Block {
                    id: "d4".into(),
                    kind: "paragraph".into(),
                    text: "引用帖第二段：验证引用卡片相邻段落的悬浮工具栏不会压住上一段末行。".into(),
                    pos: Some(4),
                    ms: None,
                    end_ms: None,
                    time_precision: None,
                    translated: None,
                    before: vec![],
                    after: vec![],
                    parts: vec![],
                    translated_parts: vec![],
                    x_role: Some("quote".into()),
                    x_post: Some("q1".into()),
                },
                Block {
                    id: "d5".into(),
                    kind: "paragraph".into(),
                    text: "作者回复第一段：验证回复线程卡片内间距。".into(),
                    pos: Some(5),
                    ms: None,
                    end_ms: None,
                    time_precision: None,
                    translated: None,
                    before: vec![],
                    after: vec![],
                    parts: vec![],
                    translated_parts: vec![],
                    x_role: Some("reply".into()),
                    x_post: Some("rp1".into()),
                },
                Block {
                    id: "d6".into(),
                    kind: "paragraph".into(),
                    text: "作者回复第二段：验证连续回复之间悬浮工具栏不遮挡上一段。".into(),
                    pos: Some(6),
                    ms: None,
                    end_ms: None,
                    time_precision: None,
                    translated: None,
                    before: vec![],
                    after: vec![],
                    parts: vec![],
                    translated_parts: vec![],
                    x_role: Some("reply".into()),
                    x_post: Some("rp2".into()),
                },
            ],
            comments: vec![CommentItem {
                id: "cm1".into(),
                handle: "extraordinarily_long_comment_author_handle_for_overflow_check".into(),
                author_name: "非常非常非常长的评论者昵称测试行内自动截断不冲出卡片".into(),
                url: "https://x.com/example/status/1".into(),
                text: "评论正文也应完整换行显示。".into(),
            }],
            next: None,
            bookmark: Some("d2".into()),
            focus: None,
            total: Some(7),
            images: vec![Figure {
                path: None,
                caption: "缺失图片占位".into(),
                status: Some("这张配图因为原站防盗链暂时没能下载到本地，点击右上角打开原文可查看完整内容。".into()),
            }],
            unplaced: vec![],
            notes: vec![],
            topics: vec![],
            tags: vec![
                "这是一个特别特别长的标签名用于测试右侧详情面板标签胶囊是否会溢出边界".into(),
            ],
            versions: vec![Version {
                id: "c1".into(),
                date: "2026-12-28T12:00:00Z".into(),
            }],
            version_note: None,
            translation: None,
            threads: vec![],
            chat: None,
        }
    }

    fn sample_shelf() -> Listing<Entry> {
        Listing {
            actions: vec![],
            counts: ActivityCounts::default(),
            items: vec![
                Entry {
                    id: "r1".into(),
                    capture: Some("c1".into()),
                    title: "本地优先桌面知识库如何兼顾阅读体验与引用核查".into(),
                    headline: "本地优先桌面知识库如何兼顾阅读体验与引用核查".into(),
                    host: "youtube.com".into(),
                    source_kind: "youtube".into(),
                    source_label: "YouTube".into(),
                    content_archetype: "online_video_doc".into(),
                    author: Some("Systems Notes".into()),
                    handle: None,
                    avatar: None,
                    thumbnail: None,
                    thumbnail_contain: false,
                    media_count: 0,
                    reply_count: 0,
                    x_bookmark: false,
                    date: "2026-10-07".into(),
                    kind: "video".into(),
                    excerpt: "演示视频来源徽章与分栏卡片布局。".into(),
                    read: false,
                    pinned: false,
                    summary: true,
                    status: String::new(),
                    status_label: String::new(),
                    progress: None,
                },
                Entry {
                    id: "r2".into(),
                    capture: Some("c2".into()),
                    title: "GitHub 开源仓库卡片样式与长标签溢出检查".into(),
                    headline: "GitHub 开源仓库卡片样式与长标签溢出检查".into(),
                    host: "github.com".into(),
                    source_kind: "github".into(),
                    source_label: "GitHub".into(),
                    content_archetype: "repo_profile".into(),
                    author: Some("siftark".into()),
                    handle: None,
                    avatar: None,
                    thumbnail: None,
                    thumbnail_contain: false,
                    media_count: 4,
                    reply_count: 0,
                    x_bookmark: false,
                    date: "2026-12-28".into(),
                    kind: "article".into(),
                    excerpt: "覆盖 GitHub 品牌徽章在窄栏与深浅色模式下的渲染。".into(),
                    read: false,
                    pinned: false,
                    summary: false,
                    status: String::new(),
                    status_label: String::new(),
                    progress: None,
                },
                Entry {
                    id: "r3".into(),
                    capture: Some("c3".into()),
                    title: "动态插件来源徽章与回退图标渲染测试".into(),
                    headline: "动态插件来源徽章与回退图标渲染测试".into(),
                    host: "preprints.example.org".into(),
                    source_kind: "preprint".into(),
                    source_label: "Preprint".into(),
                    content_archetype: "rich_article".into(),
                    author: Some("Ada Lovelace".into()),
                    handle: None,
                    avatar: None,
                    thumbnail: None,
                    thumbnail_contain: false,
                    media_count: 0,
                    reply_count: 0,
                    x_bookmark: false,
                    date: "2026-12-28".into(),
                    kind: "article".into(),
                    excerpt: "验证 Nav.source_meta 动态配色与无内置 SVG 时的安全回退。".into(),
                    read: false,
                    pinned: false,
                    summary: false,
                    status: String::new(),
                    status_label: String::new(),
                    progress: None,
                },
                Entry {
                    id: "r4".into(),
                    capture: Some("c4".into()),
                    title: "本地图片素材卡片渲染测试".into(),
                    headline: "本地图片素材卡片渲染测试".into(),
                    host: "local".into(),
                    source_kind: "image".into(),
                    source_label: "本地图片".into(),
                    content_archetype: "image".into(),
                    author: None,
                    handle: None,
                    avatar: None,
                    thumbnail: None,
                    thumbnail_contain: false,
                    media_count: 0,
                    reply_count: 0,
                    x_bookmark: false,
                    date: "2026-12-28".into(),
                    kind: "image".into(),
                    excerpt: "本地图片导入后的来源徽章检查。".into(),
                    read: false,
                    pinned: false,
                    summary: false,
                    status: String::new(),
                    status_label: String::new(),
                    progress: None,
                },
            ],
            total: 4,
            page: 1,
            pages: 1,
        }
    }

    fn assert_landmarks(nodes: &[AuditNode], required: &[&str], label: &str) {
        for name in required {
            assert!(
                nodes
                    .iter()
                    .any(|n| n.name == *name && is_non_empty(n.bounds)),
                "{label}: missing expected landmark `{name}`"
            );
        }
    }

    fn run_matrix_at(
        w: f32,
        h: f32,
        dark: bool,
        setup: impl FnOnce(&mut Desk, &mut Context<Desk>) + 'static,
        required: &[&str],
        hover_paragraphs: bool,
    ) {
        let mut app = HeadlessAppContext::new(Arc::new(AppleTextSystem::new()));
        app.update(crate::initialize);
        let theme = if dark {
            ColorScheme::Dark
        } else {
            ColorScheme::Light
        };
        let desk_slot: std::rc::Rc<std::cell::RefCell<Option<Entity<Desk>>>> =
            std::rc::Rc::default();
        let desk_capture = desk_slot.clone();
        let win = app
            .open_window(size(px(w), px(h)), move |window, cx| {
                let desk = cx.new(|cx| {
                    let mut d = Desk::new_detached(window, cx);
                    d.connected = true;
                    d.sample = true;
                    d.nav = sample_nav(true);
                    d.nav.theme = theme;
                    d.notice = Some(
                        "这是一条特别长的全局提示信息包含非常长的本地路径 /Users/example/Library/Application Support/Siftark/objects/0123456789/very/long/error/message".into(),
                    );
                    setup(&mut d, cx);
                    d
                });
                *desk_capture.borrow_mut() = Some(desk.clone());
                let root = cx.new(|cx| gpui_component::Root::new(desk.clone(), window, cx));
                let _ = &Ink::new(dark);
                root
            })
            .expect("open headless window");
        let desk = desk_slot.borrow_mut().take().expect("desk entity captured");

        let initial_nodes = app
            .update_window(win.into(), |_, window, cx| {
                gpui_component::Theme::change(
                    if dark {
                        gpui_component::ThemeMode::Dark
                    } else {
                        gpui_component::ThemeMode::Light
                    },
                    Some(window),
                    cx,
                );
                clear_audit();
                window.refresh();
                window.draw(cx).clear(cx);
                let nodes = snapshot_audit();
                assert_landmarks(&nodes, required, &format!("window {w}x{h} dark={dark}"));
                assert_layout_clean(window.viewport_size())
                    .unwrap_or_else(|e| panic!("window {w}x{h} dark={dark}: {e}"));
                nodes
            })
            .expect("draw and audit");

        if hover_paragraphs {
            let bullet_texts: Vec<&AuditNode> = initial_nodes
                .iter()
                .filter(|n| n.name == "summary-point-text")
                .collect();
            assert_eq!(
                bullet_texts.len(),
                5,
                "window {w}x{h} dark={dark}: expected 5 summary-point-text nodes"
            );
            assert!(
                bullet_texts[0].bounds.size.height >= px(40.0),
                "window {w}x{h} dark={dark}: expected bullet 0 to wrap multi-line, got h={:.1}",
                f32::from(bullet_texts[0].bounds.size.height)
            );
            let para_count = initial_nodes
                .iter()
                .filter(|n| n.name == "paragraph-box")
                .count();
            assert!(para_count > 0, "expected paragraph-box landmarks");
            for idx in 0..para_count {
                app.update_window(win.into(), |_, window, cx| {
                    let handle = {
                        let d = desk.read(cx);
                        if w >= 980. {
                            d.detail_scroll.clone()
                        } else {
                            d.scroll.clone()
                        }
                    };
                    let mut target = snapshot_audit()
                        .into_iter()
                        .filter(|n| n.name == "paragraph-box")
                        .nth(idx)
                        .expect("paragraph-box present");
                    let b = target.bounds;
                    let mask = target.content_mask;
                    if b.top() < mask.top() + px(24.) || b.bottom() > mask.bottom() - px(16.) {
                        let cur_y = handle.offset().y;
                        let shift = b.top() - mask.top() - px(60.);
                        handle.set_offset(point(px(0.), (cur_y - shift).min(px(0.))));
                        clear_audit();
                        window.refresh();
                        window.draw(cx).clear(cx);
                        target = snapshot_audit()
                            .into_iter()
                            .filter(|n| n.name == "paragraph-box")
                            .nth(idx)
                            .expect("paragraph-box after scroll");
                    }
                    let center = target.bounds.center();
                    assert!(
                        center.y >= target.content_mask.top()
                            && center.y <= target.content_mask.bottom(),
                        "window {w}x{h} dark={dark} para[{idx}]: center y={:.1} outside mask ({:.1}..{:.1})",
                        f32::from(center.y),
                        f32::from(target.content_mask.top()),
                        f32::from(target.content_mask.bottom())
                    );
                    window.dispatch_event(
                        PlatformInput::MouseMove(MouseMoveEvent {
                            position: center,
                            pressed_button: None,
                            modifiers: Modifiers::default(),
                        }),
                        cx,
                    );
                    clear_audit();
                    window.refresh();
                    window.draw(cx).clear(cx);
                    let nodes = snapshot_audit();
                    let box_idx = nodes
                        .iter()
                        .enumerate()
                        .filter(|(_, n)| n.name == "paragraph-box")
                        .nth(idx)
                        .map(|(i, _)| i)
                        .expect("target paragraph-box after hover");
                    let tb_idx = nodes
                        .iter()
                        .enumerate()
                        .find(|(_, n)| {
                            n.name == "paragraph-toolbar"
                                && n.parent == Some(box_idx)
                                && n.painted
                        })
                        .map(|(i, _)| i)
                        .unwrap_or_else(|| {
                            panic!(
                                "window {w}x{h} dark={dark} para[{idx}]: target toolbar did not become visible"
                            )
                        });
                    let action_btn = nodes
                        .iter()
                        .find(|n| {
                            n.name == "paragraph-toolbar-action"
                                && n.parent == Some(tb_idx)
                                && is_non_empty(n.bounds)
                        })
                        .expect("target toolbar action button")
                        .bounds
                        .center();
                    assert_layout_clean(window.viewport_size()).unwrap_or_else(|e| {
                        panic!("window {w}x{h} dark={dark} hover para[{idx}]: {e}")
                    });

                    // Move pointer from body onto the exact toolbar button center and assert
                    // the SAME paragraph-box keeps its toolbar visible (contiguous hitbox).
                    window.dispatch_event(
                        PlatformInput::MouseMove(MouseMoveEvent {
                            position: action_btn,
                            pressed_button: None,
                            modifiers: Modifiers::default(),
                        }),
                        cx,
                    );
                    clear_audit();
                    window.refresh();
                    window.draw(cx).clear(cx);
                    let nodes_after = snapshot_audit();
                    let box_idx_after = nodes_after
                        .iter()
                        .enumerate()
                        .filter(|(_, n)| n.name == "paragraph-box")
                        .nth(idx)
                        .map(|(i, _)| i)
                        .expect("target paragraph-box after moving to button");
                    assert!(
                        nodes_after.iter().any(|n| {
                            n.name == "paragraph-toolbar"
                                && n.parent == Some(box_idx_after)
                                && n.painted
                        }),
                        "window {w}x{h} dark={dark} para[{idx}]: toolbar disappeared when hovering action button at ({:.1}, {:.1})",
                        f32::from(action_btn.x),
                        f32::from(action_btn.y)
                    );
                    assert_layout_clean(window.viewport_size()).unwrap_or_else(|e| {
                        panic!("window {w}x{h} dark={dark} button hover para[{idx}]: {e}")
                    });
                })
                .expect("hover draw and audit");
            }
        }
    }

    #[::core::prelude::v1::test]
    fn layout_audit_reader_and_hover_matrix() {
        for &(w, h) in &[
            (810., 590.),
            (980., 680.),
            (1140., 800.),
            (1190., 800.),
            (1440., 900.),
        ] {
            for dark in [false, true] {
                run_matrix_at(
                    w,
                    h,
                    dark,
                    move |d, _| {
                        if w >= 980. {
                            d.route = Route::Shelf(Filter::All, None, 1);
                            d.page = Page::Shelf(sample_shelf());
                            d.split_article = SplitDetail::Ready(Box::new(adversarial_article()));
                            d.split_tab = SplitTab::Reader;
                        } else {
                            d.route = Route::Read(Target::latest("r1"), None);
                            d.page = Page::Article(Box::new(adversarial_article()));
                        }
                    },
                    &[
                        "summary-card",
                        "summary-point-text",
                        "reader-rail",
                        "paragraph-box",
                        "comments-card",
                        "figure-placeholder",
                        "embedded-media-card",
                        "notice-bar",
                        "dismiss",
                    ],
                    true,
                );
            }
        }
    }

    #[::core::prelude::v1::test]
    fn layout_audit_companion_vault_review_inbox_and_panels() {
        // Beside companion with c.full banner (read-only when conversation is full).
        for &(w, h) in &[(810., 590.), (1190., 800.)] {
            run_matrix_at(
                w,
                h,
                false,
                move |d, _| {
                    d.sample = false;
                    let mut article = adversarial_article();
                    article.chat = Some(Chat {
                        scope_detail: "本篇收藏".into(),
                        history_vault: None,
                        history_notes: None,
                        selection: None,
                        recipient: Some("api.deepseek.com".into()),
                        id: "s1".into(),
                        label: "伴读".into(),
                        title: "伴读测试".into(),
                        messages: vec![],
                        events: vec![],
                        full: true,
                        active: Some(Run {
                            run_id: "run1".into(),
                            state: "failed".into(),
                            label: "非常长的错误状态提示信息用来验证伴读栏不会横向冲出边界".into(),
                            detail: None,
                            can_stop: false,
                            recovery: None,
                        }),
                    });
                    d.route = Route::Beside(
                        Target {
                            id: "r1".into(),
                            capture: Some("c1".into()),
                            doc: None,
                        },
                        None,
                        Some("s1".into()),
                    );
                    d.page = Page::Article(Box::new(article));
                },
                &["c-full-banner", "renew"],
                false,
            );
        }

        // Beside companion writable composer with all 4 rights on and open menus.
        for menu in [
            None,
            Some(AiMenu::Models),
            Some(AiMenu::Rights),
            Some(AiMenu::Confirm),
        ] {
            let required: &[&str] = if menu.is_some() {
                &["chat-controls", "chat-rights", "chat-menu"]
            } else {
                &["chat-controls", "chat-rights"]
            };
            for &(w, h) in &[(810., 590.), (1190., 800.)] {
                run_matrix_at(
                    w,
                    h,
                    false,
                    move |d, _| {
                        d.sample = false;
                        let mut article = adversarial_article();
                        article.chat = Some(Chat {
                            scope_detail: "本篇收藏".into(),
                            history_vault: None,
                            history_notes: None,
                            selection: None,
                            recipient: Some("api.deepseek.com".into()),
                            id: "s1".into(),
                            label: "伴读".into(),
                            title: "伴读测试".into(),
                            messages: vec![],
                            events: vec![],
                            full: false,
                            active: None,
                        });
                        d.route = Route::Beside(
                            Target {
                                id: "r1".into(),
                                capture: Some("c1".into()),
                                doc: None,
                            },
                            None,
                            Some("s1".into()),
                        );
                        d.page = Page::Article(Box::new(article));
                        d.web = true;
                        d.ai.calc = true;
                        d.ai.notes = true;
                        d.ai.x_vault = true;
                        d.ai.menu = menu;
                    },
                    required,
                    false,
                );
            }
        }

        // Vault inline split with long heading + two real storyboard cards stacked vertically.
        let vault_nodes = {
            let mut app = HeadlessAppContext::new(Arc::new(AppleTextSystem::new()));
            app.update(crate::initialize);
            let win = app
                .open_window(size(px(980.), px(680.)), move |window, cx| {
                    let desk = cx.new(|cx| {
                        let mut d = Desk::new_detached(window, cx);
                        d.connected = true;
                        d.sample = true;
                        d.nav = sample_nav(true);
                        d.nav.features.vault_enabled = true;
                        d.route = Route::Shelf(Filter::All, None, 1);
                        d.page = Page::Shelf(sample_shelf());
                        d.split_article = SplitDetail::Ready(Box::new(adversarial_article()));
                        d.split_tab = SplitTab::Vault("storyboard".into());
                        d.split_vault = SplitVault::Ready(VaultPage {
                            heading: "这是一个超长的深度资料标题用于测试按钮不会被挤出视口右侧"
                                .into(),
                            detail: "说明文字".into(),
                            copy: Some("{}".into()),
                            workbench: Some("https://example.com".into()),
                            next: None,
                            items: vec![
                                VaultRow {
                                    title: "关键帧 01：三栏结构比例".into(),
                                    detail: "左侧导航、卡片流与阅读栏保持清晰层级。".into(),
                                    figure: Some(Figure {
                                        path: None,
                                        caption: "帧 01".into(),
                                        status: Some("合成预览占位".into()),
                                    }),
                                    target: None,
                                    link: None,
                                    kind: "frame".into(),
                                    meta: Some("00:08".into()),
                                    tags: vec![],
                                },
                                VaultRow {
                                    title: "关键帧 02：右侧深度资料卡片".into(),
                                    detail: "在 980px 最窄分栏宽度下应自动改为单列堆叠。".into(),
                                    figure: Some(Figure {
                                        path: None,
                                        caption: "帧 02".into(),
                                        status: Some("合成预览占位".into()),
                                    }),
                                    target: None,
                                    link: None,
                                    kind: "frame".into(),
                                    meta: Some("00:42".into()),
                                    tags: vec![],
                                },
                            ],
                        });
                        d
                    });
                    cx.new(|cx| gpui_component::Root::new(desk, window, cx))
                })
                .expect("open vault window");
            app.update_window(win.into(), |_, window, cx| {
                clear_audit();
                window.refresh();
                window.draw(cx).clear(cx);
                let nodes = snapshot_audit();
                assert_landmarks(
                    &nodes,
                    &["vault-header", "copy-vault", "open-vault", "vault-card"],
                    "vault inline 980x680",
                );
                assert_layout_clean(window.viewport_size()).expect("vault inline 980x680 layout");
                nodes
            })
            .expect("vault draw")
        };
        let cards: Vec<&AuditNode> = vault_nodes
            .iter()
            .filter(|n| n.name == "vault-card" && is_non_empty(n.bounds))
            .collect();
        assert_eq!(cards.len(), 2, "expected 2 synthetic storyboard cards");
        assert!(
            cards[1].bounds.top() >= cards[0].bounds.bottom() - px(1.0),
            "expected single-column stacked storyboard cards at 980px inline split"
        );

        // Review action bar at compact 810x590 with hint present.
        run_matrix_at(
            810.,
            590.,
            false,
            |d, _| {
                d.route = Route::Review("n1".into());
                d.page = Page::Review(Box::new(Review {
                    card: Clipping {
                        id: "n1".into(),
                        captured: "c1".into(),
                        title: "长标题回顾测试".into(),
                        host: "example.com".into(),
                        body: "我的笔记".into(),
                        quote: Some("这是一段待核对的原文内容。".into()),
                        date: "2026-12-28".into(),
                        position: Some(3),
                        clipped: false,
                        next_id: None,
                        sequence: 1,
                        target: Target {
                            id: "r1".into(),
                            capture: Some("c1".into()),
                            doc: Some("d1".into()),
                        },
                    },
                    hint: Some("这是译文提示内容。".into()),
                    total: 3,
                }));
            },
            &["review-actions", "show-original"],
            false,
        );

        // Inbox confirm remove + stats bar at compact 810x590.
        run_matrix_at(
            810.,
            590.,
            false,
            |d, _| {
                d.route = Route::Inbox(Some("https://example.com/feed.xml".into()));
                d.collect.confirm_remove = true;
                d.page = Page::Inbox(SourceList {
                    sources: vec![FeedSource {
                        url: "https://example.com/feed.xml".into(),
                        title: "测试订阅源".into(),
                    }],
                    path: None,
                });
                d.collect.remember(FeedIndex {
                    source: FeedSource {
                        url: "https://example.com/feed.xml".into(),
                        title: "测试订阅源".into(),
                    },
                    fetched: "2026-12-28 14:00".into(),
                    skipped: 0,
                    items: vec![],
                });
            },
            &["inbox-banner", "inbox-stats", "unseen"],
            false,
        );

        // Details side panel (285px) with long tag pill + Search box with long topic pill.
        run_matrix_at(
            810.,
            590.,
            false,
            |d, _| {
                d.route = Route::Search(
                    "关键词".into(),
                    Some("t1".into()),
                    None,
                    SearchMode::Keyword,
                );
                d.page = Page::Article(Box::new(adversarial_article()));
                d.panel = Some(Panel::Details);
            },
            &[
                "details-panel",
                "details-tag-pill",
                "search-box",
                "search-topic-pill",
            ],
            false,
        );

        // 0.12.0: Empty-body Bilibili video reader with native local transcription action card,
        // chat ActionCard + candidate disambiguation chips, and Settings Transcription tab.
        run_matrix_at(
            900.,
            680.,
            false,
            |d, _| {
                let mut article = adversarial_article();
                article.docs.clear();
                article.readable = false;
                article.action = "approve".into();
                article.status = "waiting".into();
                article.transcription = Some(TranscriptionSummary {
                    state: "awaiting_authorization".into(),
                    reason: "目前只保存了基本信息，未取得可用平台字幕。".into(),
                    can_request_local: true,
                    can_start_local: false,
                    chunk_done: 0,
                    chunk_total: 0,
                    local_ready: true,
                    provider_status: "configured_local".into(),
                    action: Some(ActionCard {
                        action_id: "a1".into(),
                        action_kind: "video.transcription.request".into(),
                        resource_id: "r1".into(),
                        capture_id: "c1".into(),
                        title: "系统设计解析：离线索引与本地推理".into(),
                        caller: "agent".into(),
                        state: "pending_confirmation".into(),
                        summary_text: "将获取视频音频并在本机转写服务处理。".into(),
                        error_category: None,
                        stage: String::new(),
                        segment: None,
                        total_segments: None,
                        local_ready: true,
                    }),
                });
                d.route = Route::Read(Target::latest("r1"), None);
                d.page = Page::Article(Box::new(article));
            },
            &[],
            false,
        );

        run_matrix_at(
            900.,
            680.,
            false,
            |d, _| {
                d.route = Route::Chat("s1".into());
                d.page = Page::Chat(Chat {
                    id: "s1".into(),
                    scope_detail: "全部收藏".into(),
                    history_vault: None,
                    history_notes: None,
                    selection: None,
                    recipient: None,
                    label: "全部收藏".into(),
                    title: "这个视频还没有转写吧？".into(),
                    full: false,
                    active: None,
                    events: vec![],
                    messages: vec![Message {
                        model_name: None,
                        role: "assistant".into(),
                        text: "**还没有转写。**".into(),
                        sources: vec![],
                        actions: vec![ActionCard {
                            action_id: "a2".into(),
                            action_kind: "video.transcription.request".into(),
                            resource_id: "r1".into(),
                            capture_id: "c1".into(),
                            title: "测试视频".into(),
                            caller: "agent".into(),
                            state: "pending_confirmation".into(),
                            summary_text: "获取视频音频并在本机转写。".into(),
                            error_category: None,
                            stage: String::new(),
                            segment: None,
                            total_segments: None,
                            local_ready: true,
                        }],
                        candidates: vec![ActionCandidate {
                            resource_id: "r2".into(),
                            capture_id: Some("c2".into()),
                            title: "候选视频标题".into(),
                            platform: "youtube".into(),
                            native_id: "dQw4w9WgXcQ".into(),
                            captured_at: String::new(),
                        }],
                    }],
                });
            },
            &[],
            false,
        );

        run_matrix_at(
            900.,
            680.,
            false,
            |d, _| {
                d.sample = false;
                d.route = Route::Settings(30);
                d.ai.tab = AiTab::Transcription;
                d.tx_settings = Some(TranscriptionSettings {
                    endpoint: "http://127.0.0.1:8000/v1/audio/transcriptions".into(),
                    endpoint_mode: "local".into(),
                    enabled: false,
                    platforms: vec![],
                    allow_audio_fetch: false,
                    include_imports: false,
                    keep_audio: false,
                    max_duration_minutes: Some(30),
                    consent_revision: 0,
                    endpoint_drifted: false,
                    permissions_default_asr: false,
                });
                d.page = Page::Settings(Usage {
                    config: None,
                    currency: "CNY".into(),
                    timezone: "Asia/Shanghai".into(),
                    default_timezone: "Asia/Shanghai".into(),
                    prices: vec![],
                    trend: vec![],
                    summary: Counts {
                        requests: 0,
                        tokens: None,
                        token_requests: 0,
                        cost_requests: 0,
                        cost: None,
                        cache_rate: None,
                        model: None,
                        provider: None,
                        success_rate: None,
                    },
                    days: 30,
                    models: vec![],
                });
            },
            &[],
            false,
        );

        // Onboarding General/MCP tab + multi-browser client selector layout check.
        run_matrix_at(
            900.,
            680.,
            false,
            |d, _| {
                d.sample = false;
                d.route = Route::Settings(30);
                d.ai.tab = AiTab::General;
                d.embedding_status = Some(EmbeddingStatus {
                    installed: false,
                    model: "Qwen3-Embedding-0.6B".into(),
                    revision: "af95f2c4".into(),
                    path: "/Users/example/Library/Application Support/Siftark/models".into(),
                    size_mb: 0.0,
                    approx_size_label: "~1.2 GB".into(),
                    mode: "fts_only".into(),
                    message: "当前使用关键词检索 (FTS5)，可按需下载离线语义模型。".into(),
                    job: EmbeddingJob::default(),
                });
                d.page = Page::Settings(Usage {
                    config: None,
                    currency: "USD".into(),
                    timezone: "Asia/Shanghai".into(),
                    default_timezone: "Asia/Shanghai".into(),
                    prices: vec![],
                    trend: vec![],
                    summary: Counts {
                        requests: 0,
                        tokens: None,
                        token_requests: 0,
                        cost_requests: 0,
                        cost: None,
                        cache_rate: None,
                        model: None,
                        provider: None,
                        success_rate: None,
                    },
                    days: 30,
                    models: vec![],
                });
            },
            &[],
            false,
        );

        run_matrix_at(
            900.,
            680.,
            true,
            |d, _| {
                d.sample = false;
                d.show_connection = true;
                d.route = Route::Browser("all", 1, Some("arc".into()));
                d.page = Page::Browser(BrowserInbox {
                    client: "arc".into(),
                    clients: vec![
                        BrowserOption {
                            id: "chrome".into(),
                            name: "Chrome".into(),
                        },
                        BrowserOption {
                            id: "arc".into(),
                            name: "Arc".into(),
                        },
                        BrowserOption {
                            id: "brave".into(),
                            name: "Brave".into(),
                        },
                        BrowserOption {
                            id: "edge".into(),
                            name: "Edge".into(),
                        },
                    ],
                    state: "available".into(),
                    bookmark_setup: None,
                    extension: None,
                    counts: BrowserCounts {
                        all: 0,
                        bookmarks: 0,
                        waiting: 0,
                    },
                    list: Listing {
                        items: vec![],
                        total: 0,
                        page: 1,
                        pages: 1,
                        actions: vec![],
                        counts: ActivityCounts::default(),
                    },
                });
            },
            &[],
            false,
        );
    }

    #[::core::prelude::v1::test]
    fn r6_b04_split_unreadable_video_binds_draft_scope() {
        let mut app = HeadlessAppContext::new(Arc::new(AppleTextSystem::new()));
        app.update(crate::initialize);
        let desk_slot: std::rc::Rc<std::cell::RefCell<Option<Entity<Desk>>>> =
            std::rc::Rc::default();
        let desk_capture = desk_slot.clone();
        let win = app
            .open_window(size(px(1200.), px(780.)), move |window, cx| {
                let desk = cx.new(|cx| {
                    let mut d = Desk::new_detached(window, cx);
                    d.connected = true;
                    d.sample = true;
                    d.nav = sample_nav(true);
                    d.route = Route::home();
                    d.page = Page::Shelf(sample_shelf());
                    d.split_article = SplitDetail::Ready(Box::new(adversarial_article()));
                    d
                });
                *desk_capture.borrow_mut() = Some(desk.clone());
                cx.new(|cx| gpui_component::Root::new(desk.clone(), window, cx))
            })
            .expect("open headless window");
        let desk = desk_slot.borrow_mut().take().expect("desk entity captured");
        app.update_window(win.into(), |_, window, cx| {
            desk.update(cx, |d, cx| {
                d.verify_r6_b04_draft_scope("r1", window, cx);
                // R7-S01: unreadable video toggled to list scope keeps scope toggle visible.
                assert!(crate::ui::chat::show_split_scope_toggle(
                    true, false, false, true, true, false
                ));
                d.sample = false;
                let mut unreadable = adversarial_article();
                unreadable.readable = false;
                unreadable.capture = Some("c1".into());
                d.split_article = SplitDetail::Ready(Box::new(unreadable));
                d.ask_list_scope = true;
            });
            clear_audit();
            window.refresh();
            window.draw(cx).clear(cx);
            assert_layout_clean(window.viewport_size())
                .expect("unreadable video with list-scope toggle layout clean");
        })
        .expect("run r6-b04 draft scope regression");
    }
}
