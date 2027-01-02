//! GPUI views only. All state transitions and requests live in Desk.
mod batch;
mod browser;
mod chat;
mod chat_options;
mod chrome;
mod companion;
mod inbox;
mod intake;
mod layout_audit;
mod library;
mod models;
mod notebook;
mod panels;
mod pictures;
mod reader;
mod reading_set;
mod settings;
mod study;
mod updates;
mod vault;
pub(crate) use study::prepare_cover;

use crate::{desk::*, i18n::UiLocale, protocol::*};
use gpui::{prelude::*, *};
use gpui_component::{
    ActiveTheme,
    input::{Input, Textarea},
    tooltip::Tooltip,
};
use layout_audit::AuditExt;
#[cfg(feature = "ui-test")]
use layout_audit::audit_visible_probe;
#[cfg(feature = "ui-test")]
pub(crate) use layout_audit::{assert_layout_clean, clear_audit, snapshot_audit};
use serde_json::json;
use std::{
    cell::RefCell,
    collections::{HashMap, hash_map::DefaultHasher},
    hash::{Hash, Hasher},
    ops::Range,
    path::Path,
    sync::Arc,
};

/// Semantic colours for both appearances. Only selection, references and state use colour.
#[derive(Clone, Copy)]
struct Ink {
    dark: bool,
    paper: u32,
    side: u32,
    stream: u32,
    media_bg: u32,
    soft: u32,
    hover: u32,
    line: u32,
    text: u32,
    ink: u32,
    muted: u32,
    hint: u32,
    primary: u32,
    on_primary: u32,
    accent: u32,
    wash: u32,
    amber: u32,
    quote: u32,
    good: u32,
    error: u32,
}

impl Ink {
    fn new(dark: bool) -> Self {
        if dark {
            Self {
                dark,
                paper: 0x1d1d20,
                side: 0x171719,
                stream: 0x131417,
                media_bg: 0x222328,
                soft: 0x27272b,
                hover: 0x303036,
                line: 0x38383e,
                text: 0xf3f3f5,
                ink: 0xd9dadf,
                muted: 0xa7a8b0,
                hint: 0x90919b,
                primary: 0xe8e9ec,
                on_primary: 0x1c1c20,
                accent: 0x9db5ff,
                wash: 0x28334e,
                amber: 0xe5b762,
                quote: 0x393123,
                good: 0x76c5a5,
                error: 0xf39a86,
            }
        } else {
            Self {
                dark,
                paper: 0xffffff,
                side: 0xf5f5f6,
                stream: 0xf2f3f6,
                media_bg: 0xf0f1f4,
                soft: 0xf6f6f8,
                hover: 0xebebee,
                line: 0xe6e6ea,
                text: 0x202125,
                ink: 0x42444a,
                muted: 0x676973,
                hint: 0x6e707a,
                primary: 0x26272a,
                on_primary: 0xffffff,
                accent: 0x4068c4,
                wash: 0xedf2fc,
                amber: 0x905815,
                quote: 0xfff5dc,
                good: 0x28745e,
                error: 0xb34534,
            }
        }
    }
}
fn row() -> Div {
    div().flex().items_center().min_w_0()
}
fn col() -> Div {
    div().flex().flex_col().min_w_0()
}
fn fill() -> Div {
    div().flex_1().min_w_0()
}
fn type_size(size: f32, color: u32) -> Div {
    div()
        .min_w_0()
        .text_size(px(size))
        .line_height(px((size * 1.5).round()))
        .text_color(rgb(color))
}
fn title(size: f32, color: u32) -> Div {
    type_size(size, color).font_weight(FontWeight::SEMIBOLD)
}
fn glyph(name: &str, size: f32, color: u32) -> Svg {
    svg()
        .path(format!("icons/{name}.svg"))
        .size(px(size))
        .text_color(rgb(color))
        .flex_shrink_0()
}
fn parse_hex_rgb(raw: &str) -> Option<u32> {
    let hex = raw.trim().strip_prefix('#').unwrap_or(raw.trim());
    if hex.len() != 6 || !hex.bytes().all(|b| b.is_ascii_hexdigit()) {
        return None;
    }
    u32::from_str_radix(hex, 16).ok()
}

fn builtin_palette(source: &str, dark: bool) -> (u32, u32) {
    match (source, dark) {
        ("x", false) => (0x18191d, 0xededf0),
        ("x", true) => (0xf3f3f5, 0x2a2b31),
        ("github", false) => (0x24292f, 0xedeff2),
        ("github", true) => (0xe2e4ea, 0x2a2c33),
        ("youtube", false) => (0xc21e2f, 0xfdecee),
        ("youtube", true) => (0xf87171, 0x382024),
        ("image", false) => (0x4f46e5, 0xeeeffe),
        ("image", true) => (0xa5b4fc, 0x252640),
        (_, false) => (0x676973, 0xf6f6f8),
        (_, true) => (0xa7a8b0, 0x27272b),
    }
}

fn monogram(label: &str) -> String {
    let trimmed = label.trim().trim_start_matches('@');
    trimmed
        .chars()
        .next()
        .map(|c| c.to_uppercase().collect::<String>())
        .unwrap_or_else(|| "?".into())
}

/// Visual-width-aware truncation: ASCII chars count as 0.5 CJK units (1 half-unit)
/// and wider Unicode/CJK chars count as 1.0 CJK unit (2 half-units), preventing
/// English titles and excerpts from being cut in half.
fn truncate_cjk(raw: &str, max_units: usize) -> String {
    let flat = raw.replace('\n', " ");
    let budget = max_units.saturating_mul(2);
    let char_weight = |c: char| -> usize { if c.is_ascii() { 1 } else { 2 } };
    let total_weight: usize = flat.chars().map(char_weight).sum();
    if total_weight <= budget {
        return flat;
    }
    let target = budget.saturating_sub(2);
    let mut used = 0usize;
    let mut out = String::with_capacity(flat.len().min(budget + 4));
    for c in flat.chars() {
        let w = char_weight(c);
        if used + w > target {
            break;
        }
        out.push(c);
        used += w;
    }
    let trimmed = out.trim_end();
    let mut result = trimmed.to_owned();
    result.push('…');
    result
}

const MAX_INLINE_MD_CACHE: usize = 512;

#[derive(Clone)]
struct ParsedInlineMd {
    text: SharedString,
    styles: Arc<[(Range<usize>, HighlightStyle)]>,
    links: Arc<[(Range<usize>, SharedString)]>,
}

struct InlineMdCacheEntry {
    raw: Arc<str>,
    dark: bool,
    last_used: u64,
    parsed: ParsedInlineMd,
}

#[derive(Default)]
struct InlineMdCache {
    tick: u64,
    count: usize,
    buckets: HashMap<u64, Vec<InlineMdCacheEntry>>,
}

impl InlineMdCache {
    fn hash_key(raw: &str, dark: bool) -> u64 {
        let mut hasher = DefaultHasher::new();
        dark.hash(&mut hasher);
        raw.hash(&mut hasher);
        hasher.finish()
    }

    fn get(&mut self, raw: &str, dark: bool) -> Option<ParsedInlineMd> {
        let hash = Self::hash_key(raw, dark);
        let bucket = self.buckets.get_mut(&hash)?;
        for entry in bucket.iter_mut() {
            if entry.dark == dark && entry.raw.as_ref() == raw {
                self.tick = self.tick.wrapping_add(1);
                entry.last_used = self.tick;
                return Some(entry.parsed.clone());
            }
        }
        None
    }

    fn insert(&mut self, raw: &str, dark: bool, parsed: ParsedInlineMd) {
        if self.count >= MAX_INLINE_MD_CACHE {
            self.evict_oldest_half();
        }
        let hash = Self::hash_key(raw, dark);
        self.tick = self.tick.wrapping_add(1);
        let tick = self.tick;
        let bucket = self.buckets.entry(hash).or_default();
        if let Some(existing) = bucket
            .iter_mut()
            .find(|e| e.dark == dark && e.raw.as_ref() == raw)
        {
            existing.last_used = tick;
            existing.parsed = parsed;
            return;
        }
        bucket.push(InlineMdCacheEntry {
            raw: Arc::from(raw),
            dark,
            last_used: tick,
            parsed,
        });
        self.count += 1;
    }

    fn evict_oldest_half(&mut self) {
        let mut ticks: Vec<u64> = self
            .buckets
            .values()
            .flat_map(|b| b.iter().map(|e| e.last_used))
            .collect();
        if ticks.is_empty() {
            self.count = 0;
            return;
        }
        let mid = ticks.len() / 2;
        ticks.select_nth_unstable(mid);
        let cutoff = ticks[mid];
        let mut kept = 0usize;
        self.buckets.retain(|_, bucket| {
            bucket.retain(|e| e.last_used > cutoff);
            kept += bucket.len();
            !bucket.is_empty()
        });
        self.count = kept;
    }
}

thread_local! {
    static INLINE_MD_CACHE: RefCell<InlineMdCache> = RefCell::new(InlineMdCache::default());
}

fn is_safe_markdown_url(url: &str) -> bool {
    url.starts_with("https://") || url.starts_with("http://")
}

fn find_markdown_link_url_end(after_open_paren: &str) -> Option<usize> {
    let mut depth = 0usize;
    for (idx, ch) in after_open_paren.char_indices() {
        match ch {
            '(' => depth += 1,
            ')' => {
                if depth == 0 {
                    return Some(idx);
                }
                depth -= 1;
            }
            '\n' => return None,
            _ => {}
        }
    }
    None
}

fn parse_inline_md_uncached(raw: &str, p: Ink) -> ParsedInlineMd {
    let mut out = String::with_capacity(raw.len());
    let mut spans = Vec::new();
    let mut links = Vec::new();
    let mut rest = raw;
    while !rest.is_empty() {
        if let Some(after_tick) = rest.strip_prefix('`')
            && let Some(end) = after_tick.find('`')
            && end > 0
        {
            let start = out.len();
            out.push_str(&after_tick[..end]);
            spans.push((
                start..out.len(),
                HighlightStyle {
                    background_color: Some(rgb(p.soft).into()),
                    color: Some(rgb(p.ink).into()),
                    ..Default::default()
                },
            ));
            rest = &after_tick[end + 1..];
            continue;
        }
        if let Some(after_bold) = rest.strip_prefix("**")
            && let Some(end) = after_bold.find("**")
            && end > 0
        {
            let start = out.len();
            out.push_str(&after_bold[..end]);
            spans.push((
                start..out.len(),
                HighlightStyle {
                    font_weight: Some(FontWeight::SEMIBOLD),
                    ..Default::default()
                },
            ));
            rest = &after_bold[end + 2..];
            continue;
        }
        if let Some(after_bracket) = rest.strip_prefix('[')
            && !after_bracket.starts_with("来源")
            && !after_bracket.starts_with("Source ")
            && !after_bracket.starts_with("source ")
            && let Some(close_b) = after_bracket.find("](")
            && let Some(close_p) = find_markdown_link_url_end(&after_bracket[close_b + 2..])
        {
            let label = &after_bracket[..close_b];
            let url = after_bracket[close_b + 2..close_b + 2 + close_p].trim();
            if !label.is_empty() {
                let start = out.len();
                out.push_str(label);
                let end = out.len();
                let clickable = is_safe_markdown_url(url);
                spans.push((
                    start..end,
                    HighlightStyle {
                        color: Some(rgb(p.accent).into()),
                        underline: clickable.then(|| UnderlineStyle {
                            thickness: px(1.),
                            color: Some(rgb(p.accent).into()),
                            wavy: false,
                        }),
                        ..Default::default()
                    },
                ));
                if clickable {
                    links.push((start..end, SharedString::from(url.to_owned())));
                }
                rest = &after_bracket[close_b + 2 + close_p + 1..];
                continue;
            }
        }
        if let Some(after_em) = rest.strip_prefix('*')
            && !after_em.starts_with(' ')
            && let Some(end) = after_em.find('*')
            && end > 0
            && !after_em[..end].ends_with(' ')
        {
            let start = out.len();
            out.push_str(&after_em[..end]);
            spans.push((
                start..out.len(),
                HighlightStyle {
                    font_style: Some(FontStyle::Italic),
                    ..Default::default()
                },
            ));
            rest = &after_em[end + 1..];
            continue;
        }
        if let Some(ch) = rest.chars().next() {
            out.push(ch);
            rest = &rest[ch.len_utf8()..];
        } else {
            break;
        }
    }
    ParsedInlineMd {
        text: SharedString::from(out),
        styles: Arc::from(spans),
        links: Arc::from(links),
    }
}

/// Cached lightweight inline Markdown parser for `**bold**`, `*italic*`, `` `code` ``,
/// and `[text](url)` with bounded thread-local LRU caching so 120fps `render()` frames
/// skip re-parsing unchanged paragraphs.
fn parse_inline_md_cached(raw: &str, p: Ink) -> ParsedInlineMd {
    if let Some(hit) = INLINE_MD_CACHE.with(|cache| cache.borrow_mut().get(raw, p.dark)) {
        return hit;
    }
    let parsed = parse_inline_md_uncached(raw, p);
    INLINE_MD_CACHE.with(|cache| cache.borrow_mut().insert(raw, p.dark, parsed.clone()));
    parsed
}

/// Lightweight inline Markdown parser returning owned text/styles (backed by `parse_inline_md_cached`).
fn parse_inline_md(raw: &str, p: Ink) -> (String, Vec<(Range<usize>, HighlightStyle)>) {
    let parsed = parse_inline_md_cached(raw, p);
    (parsed.text.to_string(), parsed.styles.to_vec())
}
fn press(id: impl Into<ElementId>, a: Act, cx: &Context<Desk>) -> Stateful<Div> {
    let id = id.into();
    let button = div();
    #[cfg(feature = "ui-test")]
    let button = crate::ui_test::register(button, id.clone());
    button
        .id(id)
        .min_w_0()
        .cursor_pointer()
        .on_click(cx.listener(move |s, _: &ClickEvent, w, cx| {
            cx.stop_propagation();
            s.act(a.clone(), w, cx);
        }))
}

struct Ui<'a, 'b> {
    d: &'a Desk,
    p: Ink,
    cx: &'a Context<'b, Desk>,
    compact: bool,
    split_mode: bool,
    side_w: f32,
    stream_w: f32,
    reader_pane_w: f32,
}
impl Ui<'_, '_> {
    #[allow(dead_code)]
    #[inline(always)]
    pub(super) const fn t(&self, zh: &'static str, en: &'static str) -> &'static str {
        self.d.t(zh, en)
    }
    pub(super) fn vault_label(&self) -> &str {
        let raw = self.d.nav.features.vault_label.trim();
        if raw.is_empty() {
            self.t("归档资料", "Archive")
        } else {
            raw
        }
    }
    pub(super) fn source_icon_key(&self, source: &str) -> String {
        if let Some(meta) = self.d.nav.source_meta.get(source)
            && crate::assets::is_safe_icon_key(&meta.icon_key)
        {
            return meta.icon_key.clone();
        }
        match source {
            "x" | "github" | "youtube" | "image" => source.to_owned(),
            _ => "web".to_owned(),
        }
    }

    pub(super) fn source_palette(&self, source: &str) -> (u32, u32) {
        if let Some(meta) = self.d.nav.source_meta.get(source) {
            let (fg_raw, bg_raw) = if self.p.dark {
                (&meta.fg_dark, &meta.bg_dark)
            } else {
                (&meta.fg_light, &meta.bg_light)
            };
            if let (Some(fg), Some(bg)) = (parse_hex_rgb(fg_raw), parse_hex_rgb(bg_raw)) {
                return (fg, bg);
            }
        }
        builtin_palette(source, self.p.dark)
    }

    pub(super) fn brand_glyph(&self, source: &str, size: f32, color: u32) -> Svg {
        svg()
            .path(format!("brand/{}.svg", self.source_icon_key(source)))
            .size(px(size))
            .text_color(rgb(color))
            .flex_shrink_0()
    }

    fn source_chip(&self, source_kind: &str, label: &str) -> Div {
        let (fg, bg) = self.source_palette(source_kind);
        let hide_label = source_kind == "x" && label == "X";
        row()
            .gap(px(4.))
            .px(px(if hide_label { 5.5 } else { 6. }))
            .py(px(if hide_label { 3. } else { 1.5 }))
            .rounded(px(6.))
            .bg(rgb(bg))
            .flex_shrink_0()
            .child(self.brand_glyph(source_kind, 11., fg))
            .when(!hide_label, |r| {
                r.child(
                    div()
                        .text_size(px(11.))
                        .line_height(px(14.))
                        .font_weight(FontWeight::MEDIUM)
                        .text_color(rgb(fg))
                        .max_w(px(116.))
                        .truncate()
                        .child(label.to_owned()),
                )
            })
    }
    fn avatar_badge(
        &self,
        avatar: Option<&str>,
        author: Option<&str>,
        source_kind: &str,
        size: f32,
    ) -> Div {
        self.avatar_badge_arc(avatar.and_then(intern_arc_path), author, source_kind, size)
    }
    fn avatar_badge_arc(
        &self,
        avatar: Option<Arc<Path>>,
        author: Option<&str>,
        source_kind: &str,
        size: f32,
    ) -> Div {
        let p = self.p;
        let (fg, bg) = self.source_palette(source_kind);
        let fallback_label = author.unwrap_or(source_kind);
        let mono_text = monogram(fallback_label);
        if let Some(path) = avatar {
            let fg_fb = fg;
            let bg_fb = bg;
            let mono_fb = mono_text.clone();
            return div()
                .size(px(size))
                .rounded_full()
                .overflow_hidden()
                .flex_shrink_0()
                .bg(rgb(bg))
                .border_1()
                .border_color(rgb(p.line))
                .child(
                    img(path)
                        .size(px(size))
                        .rounded_full()
                        .object_fit(ObjectFit::Cover)
                        .with_fallback(move || {
                            row()
                                .size(px(size))
                                .rounded_full()
                                .justify_center()
                                .bg(rgb(bg_fb))
                                .child(
                                    div()
                                        .text_size(px((size * 0.44).round()))
                                        .font_weight(FontWeight::SEMIBOLD)
                                        .text_color(rgb(fg_fb))
                                        .child(mono_fb.clone()),
                                )
                                .into_any_element()
                        }),
                );
        }
        let is_registered_brand = matches!(source_kind, "image" | "github" | "youtube")
            || self.d.nav.source_meta.contains_key(source_kind);
        if source_kind == "x" || (author.is_some() && !is_registered_brand) {
            return row()
                .size(px(size))
                .rounded_full()
                .justify_center()
                .flex_shrink_0()
                .bg(rgb(bg))
                .border_1()
                .border_color(rgb(p.line))
                .child(
                    div()
                        .text_size(px((size * 0.44).round()))
                        .font_weight(FontWeight::SEMIBOLD)
                        .text_color(rgb(fg))
                        .child(mono_text),
                );
        }
        row()
            .size(px(size))
            .rounded(px((size * 0.28).round().max(6.)))
            .justify_center()
            .flex_shrink_0()
            .bg(rgb(bg))
            .child(self.brand_glyph(source_kind, (size * 0.56).round(), fg))
    }
    fn split_detail_body(&self) -> Div {
        let p = self.p;
        match &self.d.split_article {
            SplitDetail::Idle => self.column().child(self.empty(
                "book-open",
                self.t("选择一篇收藏开始阅读", "Select a clip to start reading"),
                self.t(
                    "在中间卡片流点击任意内容，这里会就地展开正文与深度资料。",
                    "Click any card in the list to read its full text and archive details here.",
                ),
            )),
            SplitDetail::Loading => self
                .column()
                .child(type_size(14., p.muted).child(self.t("正在加载正文…", "Loading article…"))),
            SplitDetail::Error(msg) => self
                .column()
                .items_center()
                .child(self.empty(
                    "circle-alert",
                    self.t("这篇没能展开", "Couldn't open this clip"),
                    msg,
                ))
                .when(self.d.split_selected.is_some(), |e| {
                    e.child(self.button(
                        "retry-split",
                        self.t("重新读取", "Retry"),
                        Act::Reload,
                        false,
                    ))
                }),
            SplitDetail::Ready(article) => {
                let is_bookmark = !self.d.sample
                    && self.d.nav.features.vault_enabled
                    && article
                        .tags
                        .iter()
                        .any(|t| t == "X 书签" || t == "X Bookmarks");
                match &self.d.split_tab {
                    SplitTab::Reader => self.reader(article),
                    SplitTab::Vault(kind) if self.d.nav.features.vault_enabled => col()
                        .w_full()
                        .max_w(px(860.))
                        .px(px(30.))
                        .pt(px(22.))
                        .pb(px(30.))
                        .flex_shrink_0()
                        .when(is_bookmark, |e| {
                            e.child(row().mb(px(16.)).child(self.split_tab_bar(article, true)))
                        })
                        .child(match &self.d.split_vault {
                            SplitVault::Idle | SplitVault::Loading => {
                                let label = self.vault_label();
                                type_size(14., p.muted).child(match self.d.locale {
                                    UiLocale::ZhCn => format!("正在读取 {label}…"),
                                    UiLocale::EnUs => format!("Loading {label}…"),
                                })
                            }
                            SplitVault::Error(msg) => self.empty(
                                "circle-alert",
                                self.t("深度资料暂不可用", "Archive details unavailable"),
                                msg,
                            ),
                            SplitVault::Ready(vault) => {
                                self.vault_content(vault, Some(&article.target(None)), kind, true)
                            }
                        }),
                    SplitTab::Vault(_) => self.reader(article),
                }
            }
        }
    }
    fn split_tab_bar(&self, a: &Article, in_vault: bool) -> Div {
        let p = self.p;
        let vault_kind = match &self.d.split_tab {
            SplitTab::Vault(k) => k.clone(),
            SplitTab::Reader => "thread".into(),
        };
        let vault_tab_text = if a.reply_count > 0 {
            match self.d.locale {
                UiLocale::ZhCn => format!("深度资料 · {}", a.reply_count),
                UiLocale::EnUs => format!("Archive · {}", a.reply_count),
            }
        } else {
            self.t("深度资料", "Archive").to_owned()
        };
        row()
            .p(px(3.))
            .gap(px(2.))
            .rounded(px(9.))
            .bg(rgb(p.soft))
            .border_1()
            .border_color(rgb(p.line))
            .flex_shrink_0()
            .child(
                press("split-tab-reader", Act::SplitTab(SplitTab::Reader), self.cx)
                    .h(px(27.))
                    .px(px(11.))
                    .flex()
                    .items_center()
                    .gap(px(5.))
                    .rounded(px(7.))
                    .text_size(px(12.5))
                    .text_color(rgb(if !in_vault { p.text } else { p.muted }))
                    .when(!in_vault, |e| {
                        e.bg(rgb(if p.dark { p.hover } else { p.paper }))
                            .shadow_sm()
                            .font_weight(FontWeight::MEDIUM)
                    })
                    .when(in_vault, |e| e.hover(move |s| s.text_color(rgb(p.text))))
                    .child(self.t("正文精读", "Reader")),
            )
            .child(
                press(
                    "split-tab-vault",
                    Act::SplitTab(SplitTab::Vault(vault_kind)),
                    self.cx,
                )
                .h(px(27.))
                .px(px(11.))
                .flex()
                .items_center()
                .gap(px(5.))
                .rounded(px(7.))
                .text_size(px(12.5))
                .text_color(rgb(if in_vault { p.text } else { p.muted }))
                .when(in_vault, |e| {
                    e.bg(rgb(if p.dark { p.hover } else { p.paper }))
                        .shadow_sm()
                        .font_weight(FontWeight::MEDIUM)
                })
                .when(!in_vault, |e| e.hover(move |s| s.text_color(rgb(p.text))))
                .child(self.brand_glyph("x", 11., if in_vault { p.text } else { p.muted }))
                .child(vault_tab_text),
            )
    }
    fn icon(
        &self,
        id: impl Into<ElementId>,
        name: &str,
        label: &'static str,
        act: Act,
    ) -> Stateful<Div> {
        let p = self.p;
        press(id, act, self.cx)
            .size(px(29.))
            .rounded(px(7.))
            .flex()
            .items_center()
            .justify_center()
            .flex_shrink_0()
            .hover(move |s| s.bg(rgb(p.hover)))
            .tooltip(move |w, cx| Tooltip::new(label).build(w, cx))
            .child(glyph(name, 16., p.ink))
    }
    fn small_icon(
        &self,
        id: impl Into<ElementId>,
        name: &str,
        label: &'static str,
        act: Act,
    ) -> Stateful<Div> {
        let p = self.p;
        press(id, act, self.cx)
            .size(px(22.))
            .rounded(px(6.))
            .flex()
            .items_center()
            .justify_center()
            .flex_shrink_0()
            .hover(move |s| s.bg(rgb(p.hover)))
            .tooltip(move |w, cx| Tooltip::new(label).build(w, cx))
            .child(glyph(name, 13.5, p.ink))
    }
    fn button(
        &self,
        id: impl Into<ElementId>,
        label: impl Into<SharedString>,
        act: Act,
        primary: bool,
    ) -> Stateful<Div> {
        let p = self.p;
        press(id, act, self.cx)
            .flex()
            .items_center()
            .justify_center()
            .flex_shrink_0()
            .px(px(13.))
            .h(px(32.))
            .rounded(px(9.))
            .gap(px(5.))
            .text_size(px(13.))
            .font_weight(FontWeight::MEDIUM)
            .when(primary, |d| {
                d.bg(rgb(p.primary))
                    .text_color(rgb(p.on_primary))
                    .hover(|s| s.opacity(0.85))
            })
            .when(!primary, |d| {
                d.border_1()
                    .border_color(rgb(p.line))
                    .text_color(rgb(p.ink))
                    .hover(move |s| s.bg(rgb(p.soft)))
            })
            .child(label.into())
    }
    fn pill(&self, text: impl Into<SharedString>, ink: u32, bg: u32) -> Div {
        type_size(11.5, ink)
            .flex_shrink_0()
            .max_w_full()
            .truncate()
            .px(px(7.))
            .py(px(2.))
            .rounded(px(5.))
            .bg(rgb(bg))
            .child(text.into())
    }
    pub(super) fn progress_bar(&self, progress: Option<f32>, tone: u32, height: f32) -> Div {
        let p = self.p;
        let clamped = progress
            .filter(|v| v.is_finite())
            .map(|v| v.clamp(0.0, 1.0));
        let track = div()
            .w_full()
            .h(px(height))
            .rounded_full()
            .bg(rgb(if p.dark { p.hover } else { p.line }))
            .overflow_hidden();
        match clamped {
            Some(frac) => {
                let fill_w = if frac > 0.0 { frac.max(0.04) } else { 0.0 };
                track.child(
                    div()
                        .h_full()
                        .w(relative(fill_w))
                        .rounded_full()
                        .bg(rgb(tone)),
                )
            }
            None => track.child(
                div()
                    .h_full()
                    .w(relative(0.32))
                    .ml(relative(0.24))
                    .rounded_full()
                    .bg(rgb(tone))
                    .opacity(0.45),
            ),
        }
    }
    fn empty(&self, name: &str, head: &str, hint: &str) -> Div {
        let p = self.p;
        col()
            .w_full()
            .items_center()
            .text_center()
            .gap(px(9.))
            .pt(px(68.))
            .pb(px(24.))
            .child(
                row()
                    .justify_center()
                    .size(px(54.))
                    .rounded(px(17.))
                    .bg(rgb(p.soft))
                    .mb(px(6.))
                    .child(glyph(name, 26., p.muted)),
            )
            .child(title(19., p.text).child(head.to_owned()))
            .child(
                type_size(14., p.muted)
                    .max_w(px(430.))
                    .child(hint.to_owned()),
            )
    }
    fn column(&self) -> Div {
        col()
            .w_full()
            .max_w(px(818.))
            .px(px(32.))
            .pt(px(25.))
            .pb(px(26.))
            .flex_shrink_0()
    }
    fn body(&self) -> Div {
        let d = self.d;
        match &d.page {
            Page::Loading => self.column().child(type_size(14., self.p.muted).child(
                if matches!(d.route, Route::Search(_, _, _, SearchMode::Semantic)) {
                    self.t(
                        "正在用本地模型搜索相近内容…",
                        "Searching with local semantic model…",
                    )
                } else {
                    self.t("正在读取资料…", "Loading…")
                },
            )),
            Page::Error(msg) => self
                .column()
                .items_center()
                .gap(px(12.))
                .child(self.empty(
                    "circle-alert",
                    self.t("这次没能打开", "Couldn't load this view"),
                    msg,
                ))
                .when_some(d.upgrade_target.as_ref(), |e, target| {
                    let from_v = target.from_version;
                    let to_v = target.to_version;
                    let upgrade_label = if d.upgrading_vault {
                        self.t("正在备份并升级…", "Backing up & upgrading…")
                            .to_owned()
                    } else {
                        match self.d.locale {
                            UiLocale::ZhCn => format!("备份并升级 (v{from_v} → v{to_v})"),
                            UiLocale::EnUs => format!("Back Up & Upgrade (v{from_v} → v{to_v})"),
                        }
                    };
                    e.child(
                        row()
                            .flex_wrap()
                            .justify_center()
                            .gap(px(8.))
                            .child(self.button("upgrade-vault", upgrade_label, Act::UpgradeVault, true))
                            .when(d.connected, |r| {
                                r.child(self.button(
                                    "choose-other-vault",
                                    self.t("选择其他目录", "Choose Another Folder"),
                                    Act::ChooseLibraryRoot,
                                    false,
                                ))
                            }),
                    )
                })
                .when(d.connected && d.upgrade_target.is_none(), |e| {
                    e.child(self.button(
                        "retry-read",
                        self.t("重新读取", "Retry"),
                        Act::Reload,
                        false,
                    ))
                }),
            Page::Inbox(list) => self.inbox(list),
            Page::Vault(v) => self.vault(v),
            Page::Browser(inbox) => self.browser(inbox),
            Page::Today(day) => self.today(day),
            Page::Notebook(notes) => self.notebook(notes),
            Page::Compare(pair) => self.compare(pair),
            Page::Review(r) => self.review(r),
            Page::Shelf(list) => self.shelf(list),
            Page::Hits(hits) => self.hits(hits),
            Page::Article(article) => self.reader(article),
            Page::Chat(chat) => self.conversation(chat),
            Page::History(list) => self.history(list),
            Page::Activity(list) => self.activity(list),
            Page::Settings(stats) => self.settings(stats),
            Page::Static => match &d.route {
                Route::Search(..) => self.column().child(self.empty(
                    "search",
                    self.t("搜索收藏", "Search Clips"),
                    self.t(
                        "输入标题、正文关键词或笔记里的内容。选择结果可直接读到对应段落。",
                        "Search titles, body text, or notes. Select a result to jump straight to the passage.",
                    ),
                )),
                Route::NewChat | Route::Restart { .. } => self.start_chat(),
                Route::Capture => self.capture(),
                Route::Batch => self.batch(),
                _ => div(),
            },
        }
    }
}

impl Render for Desk {
    fn render(&mut self, window: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let p = Ink::new(cx.theme().is_dark());
        let viewport_w = window.viewport_size().width;
        let beside = matches!(self.route, Route::Beside(..));
        let is_shelf = matches!(self.route, Route::Shelf(..));
        let split_mode = is_shelf && viewport_w >= px(980.);
        // Keep draft scope honest when widening from narrow list mode to 3-pane split:
        // do not silently relabel a topic/library draft as a single-article prompt.
        if split_mode
            && !self.split_viewport
            && !self.article_draft_locked()
            && matches!(self.split_article, SplitDetail::Ready(_))
        {
            self.ask_list_scope = true;
        }
        self.split_viewport = split_mode;
        let active_reader = match &self.page {
            Page::Article(a) => Some(a.as_ref()),
            Page::Shelf(_) if split_mode && matches!(self.split_tab, SplitTab::Reader) => {
                match &self.split_article {
                    SplitDetail::Ready(a) => Some(a.as_ref()),
                    _ => None,
                }
            }
            _ => None,
        };
        {
            let mut player = self.player.borrow_mut();
            if let Some(a) = active_reader {
                if a.playback.is_none() || !player.is_active_for(&a.id, a.capture.as_deref()) {
                    player.stop();
                }
            } else if player.is_active() {
                player.stop();
            }
            player.sync_overlay_hidden(self.player_overlay_blocked());
        }
        panels::sync_armed_delete_for_panel(self.panel);
        let show_stream = split_mode && self.panel.is_none();
        let side = self.sidebar
            && if beside {
                viewport_w >= px(1120.)
            } else {
                self.panel.is_none() || viewport_w >= px(1050.)
            };
        let side_w = if split_mode && viewport_w < px(1140.) {
            200.
        } else {
            204.
        };
        let stream_w = if viewport_w < px(1140.) { 328. } else { 384. };
        let right_pane_w = if self.panel.is_some() {
            300.
        } else if beside {
            if viewport_w < px(1000.) { 292. } else { 360. }
        } else {
            0.
        };
        let reader_pane_w = (f32::from(viewport_w)
            - if side { side_w } else { 0. }
            - if show_stream { stream_w } else { 0. }
            - right_pane_w)
            .max(320.);
        let ui = Ui {
            d: self,
            p,
            cx,
            compact: viewport_w < px(if side { 986. } else { 764. }),
            split_mode,
            side_w,
            stream_w,
            reader_pane_w,
        };
        let can_ask = matches!(
            self.ask_scope(),
            Some(AskScope::Library | AskScope::Topic(_))
        ) || matches!(self.ask_scope(), Some(AskScope::Capture { .. }) if self.active_article().is_some_and(Article::has_companion_access))
            || matches!(self.ask_scope(), Some(AskScope::Session(_)) if self.current_chat().is_none_or(|c| !c.full || c.active.as_ref().is_some_and(Run::busy)))
            || (matches!(self.page, Page::Shelf(_)) && self.article_draft_locked());
        let notice_bar = self.notice.as_ref().map(|msg| {
            row()
                .gap(px(9.))
                .px(px(24.))
                .py(px(6.))
                .bg(rgb(p.soft))
                .child(glyph(
                    if self.connected {
                        "info"
                    } else {
                        "circle-alert"
                    },
                    16.,
                    p.muted,
                ))
                .child(type_size(13., p.ink).flex_1().min_w_0().child(msg.clone()))
                .child(
                    ui.icon("dismiss", "x", ui.t("关闭提示", "Dismiss"), Act::Dismiss)
                        .audit_landmark("dismiss"),
                )
                .audit_landmark("notice-bar")
        });
        let main_area = if split_mode {
            let list_data = match &self.page {
                Page::Shelf(l) => Some(l),
                _ => None,
            };
            row()
                .flex_1()
                .min_h_0()
                .w_full()
                .items_stretch()
                .when(show_stream, |el| {
                    el.child(
                        col()
                            .w(px(stream_w))
                            .h_full()
                            .flex_shrink_0()
                            .bg(rgb(p.stream))
                            .border_r_1()
                            .border_color(rgb(p.line))
                            .child(
                                col()
                                    .id("viewport")
                                    .min_h_0()
                                    .overflow_hidden()
                                    .track_scroll(&self.scroll)
                                    .overflow_y_scroll()
                                    .size_full()
                                    .child(match list_data {
                                        Some(l) => ui.shelf_stream(l),
                                        None => ui.body(),
                                    }),
                            ),
                    )
                })
                .child(
                    col()
                        .flex_1()
                        .min_w_0()
                        .h_full()
                        .bg(rgb(p.paper))
                        .child(
                            col()
                                .relative()
                                .min_h_0()
                                .flex_1()
                                .overflow_hidden()
                                .child(
                                    col()
                                        .id("detail-viewport")
                                        .min_h_0()
                                        .track_scroll(&self.detail_scroll)
                                        .overflow_y_scroll()
                                        .size_full()
                                        .items_center()
                                        .child(ui.split_detail_body()),
                                )
                                .when_some(
                                    self.active_article()
                                        .filter(|_| matches!(self.split_tab, SplitTab::Reader)),
                                    |el, a| el.child(ui.rail(a).audit_landmark("reader-rail")),
                                ),
                        )
                        .when(can_ask && !beside, |el| el.child(ui.composer())),
                )
                .into_any_element()
        } else {
            col()
                .flex_1()
                .min_h_0()
                .w_full()
                .child(
                    col()
                        .relative()
                        .min_h_0()
                        .flex_1()
                        .overflow_hidden()
                        .child(
                            col()
                                .id("viewport")
                                .track_scroll(&self.scroll)
                                .overflow_y_scroll()
                                .size_full()
                                .items_center()
                                .child(ui.body()),
                        )
                        .when_some(
                            match &self.page {
                                Page::Article(a) => Some(a),
                                _ => None,
                            },
                            |el, a| el.child(ui.rail(a).audit_landmark("reader-rail")),
                        ),
                )
                .when(can_ask && !beside, |el| el.child(ui.composer()))
                .into_any_element()
        };
        row()
            .size_full()
            .image_cache(self.image_cache.clone())
            .items_stretch()
            .bg(rgb(p.paper))
            .text_color(rgb(p.text))
            .text_size(px(14.))
            .line_height(px(21.))
            .track_focus(&self.focus)
            .on_mouse_down(
                MouseButton::Left,
                cx.listener(|_, _, _, cx| {
                    if panels::clear_armed_delete() {
                        cx.notify();
                    }
                }),
            )
            .drag_over::<ExternalPaths>(move |s, _, _, _| s.border_2().border_color(rgb(p.accent)))
            .on_drop(cx.listener(Desk::drop_files))
            .on_action(cx.listener(|s, _: &crate::ChatHistory, w, cx| {
                s.act(Act::Go(Route::History(String::new(), 1)), w, cx)
            }))
            .on_action(
                cx.listener(|s, _: &crate::Today, w, cx| s.act(Act::Go(Route::Today(0, 0)), w, cx)),
            )
            .on_action(
                cx.listener(|s, _: &crate::Notebook, w, cx| {
                    s.act(Act::Go(Route::notebook()), w, cx)
                }),
            )
            .on_action(cx.listener(|s, _: &crate::BrowserClips, w, cx| {
                s.act(Act::Go(Route::Browser("all", 1, None)), w, cx)
            }))
            .on_action(cx.listener(|s, _: &crate::FeedInbox, w, cx| {
                s.act(Act::Go(Route::Inbox(None)), w, cx)
            }))
            .on_action(
                cx.listener(|s, _: &crate::AddBatch, w, cx| s.act(Act::Go(Route::Batch), w, cx)),
            )
            .on_action(cx.listener(|s, _: &crate::FindClips, w, cx| s.act(Act::Search, w, cx)))
            .on_action(cx.listener(|s, _: &crate::OpenActivity, w, cx| {
                s.act(Act::Go(Route::Activity(1)), w, cx)
            }))
            .on_action(cx.listener(|s, _: &crate::OpenSettings, w, cx| {
                s.act(Act::OpenSettings(AiTab::Models), w, cx)
            }))
            .on_action(
                cx.listener(|s, _: &crate::CloseOrQuit, w, cx| s.act(Act::CloseOrQuit, w, cx)),
            )
            .on_key_down(cx.listener(|s, event: &KeyDownEvent, w, cx| {
                if !s.focus.is_focused(w)
                    || event.keystroke.modifiers.platform
                    || event.keystroke.modifiers.control
                    || event.keystroke.modifiers.alt
                    || !matches!(s.page, Page::Shelf(_))
                {
                    return;
                }
                match event.keystroke.key.as_str() {
                    "j" | "down" => s.act(Act::CardStep(1), w, cx),
                    "k" | "up" => s.act(Act::CardStep(-1), w, cx),
                    "enter" => s.act(Act::OpenSelectedCard, w, cx),
                    _ => {}
                }
            }))
            .on_action(
                cx.listener(|s, _: &crate::AddClip, w, cx| s.act(Act::Go(Route::Capture), w, cx)),
            )
            .on_action(
                cx.listener(|s, _: &crate::Library, w, cx| s.act(Act::Go(Route::home()), w, cx)),
            )
            .on_action(
                cx.listener(|s, _: &crate::NewChat, w, cx| s.act(Act::Go(Route::NewChat), w, cx)),
            )
            .on_action(cx.listener(|s, _: &crate::Escape, w, cx| {
                if panels::clear_armed_delete() {
                    cx.notify();
                    return;
                }
                s.act(Act::Escape, w, cx)
            }))
            .on_action(cx.listener(|s, _: &crate::Back, w, cx| s.act(Act::Back, w, cx)))
            .on_action(cx.listener(|s, _: &crate::Forward, w, cx| s.act(Act::Forward, w, cx)))
            .on_action(cx.listener(|s, _: &crate::Refresh, w, cx| s.act(Act::Reload, w, cx)))
            .on_action(
                cx.listener(|s, _: &crate::ToggleSidebar, w, cx| s.act(Act::ToggleSide, w, cx)),
            )
            .when(side, |d| d.child(ui.sidebar()))
            .child(
                col()
                    .flex_1()
                    .h_full()
                    .overflow_hidden()
                    .child(ui.toolbar(side).audit_landmark("app-toolbar"))
                    .when(
                        matches!(
                            self.route,
                            Route::Search(..) | Route::History(..) | Route::Notebook(..)
                        ),
                        |el| el.child(ui.search_box()),
                    )
                    .when_some(notice_bar, |el, bar| el.child(bar))
                    .child(main_area),
            )
            .when(beside && self.panel.is_none(), |e| {
                e.child(ui.companion(viewport_w < px(1000.)))
            })
            .when_some(self.panel, |el, panel| el.child(ui.panel(panel)))
            .when_some(self.preview.as_ref(), |el, image| {
                el.child(ui.preview(image))
            })
    }
}

#[cfg(test)]
mod tests {
    use super::{
        Arc, INLINE_MD_CACHE, Ink, MAX_INLINE_MD_CACHE, parse_inline_md_cached, truncate_cjk,
    };

    #[::core::prelude::v1::test]
    fn truncate_cjk_weights_ascii_at_half_cjk_width() {
        let english = "Understanding Distributed Consensus Algorithms in Production Systems Today";
        // 38 CJK units = 76 ASCII half-units; a 72-char English headline must NOT be chopped in half.
        assert_eq!(truncate_cjk(english, 38), english);

        let long_en = "A".repeat(90);
        let cut = truncate_cjk(&long_en, 38);
        assert!(cut.ends_with('…'));
        assert_eq!(cut.chars().count(), 75);

        let cjk = "这是一段用于测试中文视觉宽度截断逻辑的长标题文本内容示例";
        let cut_cjk = truncate_cjk(cjk, 10);
        assert!(cut_cjk.ends_with('…'));
        assert_eq!(cut_cjk.chars().count(), 10);
    }

    #[::core::prelude::v1::test]
    fn parse_inline_md_cached_reuses_arc_extracts_links_and_preserves_citations() {
        let light = Ink::new(false);
        let dark = Ink::new(true);
        let sample = "See **bold**, *italic*, `code`, [Docs](https://example.com/a), [Bad](javascript:alert(1)), [来源 1] and [Source 2].";

        let first = parse_inline_md_cached(sample, light);
        let second = parse_inline_md_cached(sample, light);
        assert!(Arc::ptr_eq(&first.styles, &second.styles));
        assert!(Arc::ptr_eq(&first.links, &second.links));
        assert_eq!(
            first.text.as_ref(),
            "See bold, italic, code, Docs, Bad, [来源 1] and [Source 2]."
        );
        assert_eq!(first.links.len(), 1);
        assert_eq!(first.links[0].1.as_ref(), "https://example.com/a");
        assert_eq!(&first.text[first.links[0].0.clone()], "Docs");

        let dark_res = parse_inline_md_cached(sample, dark);
        assert!(!Arc::ptr_eq(&first.styles, &dark_res.styles));
        assert_eq!(dark_res.text, first.text);
    }

    #[::core::prelude::v1::test]
    fn parse_inline_md_cache_evicts_when_exceeding_capacity() {
        let p = Ink::new(false);
        for i in 0..(MAX_INLINE_MD_CACHE + 64) {
            let s = format!("Paragraph **{i}** with [link](https://example.com/{i})");
            let parsed = parse_inline_md_cached(&s, p);
            assert_eq!(parsed.links.len(), 1);
        }
        let count = INLINE_MD_CACHE.with(|c| c.borrow().count);
        assert!(count <= MAX_INLINE_MD_CACHE);
        assert!(count > 0);
    }
}
