//! Zero-allocation live bilingual (zh-CN / en-US) localization primitives for the native desktop.
use gpui::{Menu, MenuItem};
use serde::{Deserialize, Serialize};

#[derive(Clone, Copy, Debug, Default, Deserialize, Serialize, PartialEq, Eq, Hash)]
pub enum UiLocale {
    #[default]
    #[serde(rename = "zh-CN")]
    ZhCn,
    #[serde(rename = "en-US")]
    EnUs,
}

impl UiLocale {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::ZhCn => "zh-CN",
            Self::EnUs => "en-US",
        }
    }

    pub fn from_str_lossy(raw: &str) -> Self {
        let trimmed = raw.trim();
        if trimmed.is_empty() {
            return Self::ZhCn;
        }
        let cleaned = trimmed
            .split(['.', '@'])
            .next()
            .unwrap_or("")
            .replace('_', "-")
            .to_ascii_lowercase();
        if cleaned == "en" || cleaned == "english" || cleaned.starts_with("en-") {
            Self::EnUs
        } else {
            Self::ZhCn
        }
    }

    #[allow(dead_code)]
    pub const fn is_en(self) -> bool {
        matches!(self, Self::EnUs)
    }
}

#[inline(always)]
pub const fn t(locale: UiLocale, zh: &'static str, en: &'static str) -> &'static str {
    match locale {
        UiLocale::ZhCn => zh,
        UiLocale::EnUs => en,
    }
}

pub const fn window_title(locale: UiLocale) -> &'static str {
    t(locale, "纸燕", "Siftark")
}

pub fn app_menus(locale: UiLocale) -> Vec<Menu> {
    vec![
        Menu {
            disabled: false,
            name: t(locale, "纸燕", "Siftark").into(),
            items: vec![
                MenuItem::action(t(locale, "AI 与用量…", "AI & Usage…"), crate::OpenSettings),
                MenuItem::action(t(locale, "退出纸燕", "Quit Siftark"), crate::Quit),
            ],
        },
        Menu {
            disabled: false,
            name: t(locale, "资料", "Library").into(),
            items: vec![
                MenuItem::action(t(locale, "新建收藏", "New Clip"), crate::AddClip),
                MenuItem::action(t(locale, "批量收藏", "Batch Collect"), crate::AddBatch),
                MenuItem::action(t(locale, "新对话", "New Chat"), crate::NewChat),
                MenuItem::action(t(locale, "全部对话", "All Chats"), crate::ChatHistory),
                MenuItem::action(t(locale, "搜索收藏", "Search Clips"), crate::FindClips),
                MenuItem::action(t(locale, "今日选读", "Today"), crate::Today),
                MenuItem::action(t(locale, "全部收藏", "All Clips"), crate::Library),
                MenuItem::action(t(locale, "摘录本", "Notebook"), crate::Notebook),
                MenuItem::action(t(locale, "订阅收件", "Subscriptions"), crate::FeedInbox),
                MenuItem::action(
                    t(locale, "浏览器剪藏", "Browser Clips"),
                    crate::BrowserClips,
                ),
                MenuItem::action(t(locale, "整理进度", "Activity"), crate::OpenActivity),
            ],
        },
        Menu {
            disabled: false,
            name: t(locale, "显示", "View").into(),
            items: vec![
                MenuItem::action(t(locale, "后退", "Back"), crate::Back),
                MenuItem::action(t(locale, "前进", "Forward"), crate::Forward),
                MenuItem::action(
                    t(locale, "显示或隐藏侧栏", "Toggle Sidebar"),
                    crate::ToggleSidebar,
                ),
                MenuItem::action(t(locale, "刷新", "Refresh"), crate::Refresh),
            ],
        },
    ]
}

/// Legacy ZH/EN fallback matchers used only when an older bridge omits structured error flags.
pub(crate) fn matches_translation_notice_fallback(notice: &str) -> bool {
    if matches!(
        notice,
        "已安排全文翻译，可以继续阅读原文。"
            | "正在翻译，完成后会自动更新。"
            | "Full-text translation queued. You can keep reading the original."
            | "Translating in the background; this page will update automatically."
    ) {
        return true;
    }
    let lower = notice.to_ascii_lowercase();
    lower.contains("translat")
        && (lower.contains("queued")
            || lower.contains("scheduled")
            || lower.contains("update automatically"))
}

pub(crate) fn matches_fatal_boot_fallback(message: &str) -> bool {
    if message.contains("版本") || message.contains("独立") {
        return true;
    }
    let lower = message.to_ascii_lowercase();
    lower.contains("version")
        || lower.contains("empty directory")
        || lower.contains("separate directory")
}

pub(crate) fn matches_ai_unconfigured_fallback(message: &str) -> bool {
    if message.contains("尚未启用 AI") || message.contains("选择已配置的模型") {
        return true;
    }
    let lower = message.to_ascii_lowercase();
    lower.contains("ai is not enabled")
        || lower.contains("ai not enabled")
        || lower.contains("configured model")
        || lower.contains("not configured")
}

pub(crate) fn matches_sample_partial_fallback(message: &str) -> bool {
    if message.contains("未完成") || message.contains("已有其他内容") {
        return true;
    }
    let lower = message.to_ascii_lowercase();
    lower.contains("incomplete")
        || lower.contains("partial")
        || lower.contains("other content")
        || lower.contains("not empty")
}

#[cfg(test)]
mod tests {
    use super::*;

    fn has_cjk(s: &str) -> bool {
        s.chars().any(|c| {
            ('\u{4E00}'..='\u{9FFF}').contains(&c) || ('\u{3400}'..='\u{4DBF}').contains(&c)
        })
    }

    #[test]
    fn locale_parsing_serde_and_helpers() {
        assert_eq!(UiLocale::default(), UiLocale::ZhCn);
        assert_eq!(UiLocale::ZhCn.as_str(), "zh-CN");
        assert_eq!(UiLocale::EnUs.as_str(), "en-US");
        assert!(!UiLocale::ZhCn.is_en());
        assert!(UiLocale::EnUs.is_en());

        for raw in ["en", "EN", "en-US", "en_GB.UTF-8", "en-AU@euro", "english"] {
            assert_eq!(UiLocale::from_str_lossy(raw), UiLocale::EnUs, "raw={raw}");
        }
        for raw in ["", "   ", "zh", "zh-CN", "zh_Hans", "fr-FR", "invalid"] {
            assert_eq!(UiLocale::from_str_lossy(raw), UiLocale::ZhCn, "raw={raw}");
        }

        assert_eq!(serde_json::to_string(&UiLocale::ZhCn).unwrap(), "\"zh-CN\"");
        assert_eq!(serde_json::to_string(&UiLocale::EnUs).unwrap(), "\"en-US\"");
        assert_eq!(
            serde_json::from_str::<UiLocale>("\"en-US\"").unwrap(),
            UiLocale::EnUs
        );
        assert_eq!(
            serde_json::from_str::<UiLocale>("\"zh-CN\"").unwrap(),
            UiLocale::ZhCn
        );
    }

    #[test]
    fn zero_alloc_t_window_title_and_menus_have_no_en_cjk_leakage() {
        assert_eq!(t(UiLocale::ZhCn, "中文", "English"), "中文");
        assert_eq!(t(UiLocale::EnUs, "中文", "English"), "English");
        assert_eq!(window_title(UiLocale::ZhCn), "纸燕");
        assert_eq!(window_title(UiLocale::EnUs), "Siftark");

        let zh_menus = app_menus(UiLocale::ZhCn);
        let en_menus = app_menus(UiLocale::EnUs);
        assert_eq!(zh_menus.len(), en_menus.len());
        for (zh, en) in zh_menus.iter().zip(en_menus.iter()) {
            assert_eq!(zh.items.len(), en.items.len());
            assert!(
                !has_cjk(en.name.as_ref()),
                "EN menu leaked CJK: {}",
                en.name
            );
            for item in &en.items {
                if let MenuItem::Action { name, .. } = item {
                    assert!(!has_cjk(name.as_ref()), "EN item leaked CJK: {name}");
                }
            }
        }
    }

    #[test]
    fn fallback_matchers_cover_both_locales() {
        assert!(matches_fatal_boot_fallback(
            "此资料库为版本 8，客户端需要版本 9。"
        ));
        assert!(matches_fatal_boot_fallback(
            "This library is schema version 8, but version 9 is required."
        ));
        assert!(matches_ai_unconfigured_fallback("尚未启用 AI"));
        assert!(matches_ai_unconfigured_fallback(
            "AI is not enabled. Open AI & Usage."
        ));
        assert!(matches_sample_partial_fallback("示例库目录已有其他内容"));
        assert!(matches_sample_partial_fallback(
            "Sample vault directory is incomplete."
        ));
        assert!(matches_translation_notice_fallback(
            "已安排全文翻译，可以继续阅读原文。"
        ));
        assert!(matches_translation_notice_fallback(
            "Full-text translation queued. You can keep reading the original."
        ));
    }
}
