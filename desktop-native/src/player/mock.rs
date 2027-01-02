use crate::protocol::EmbedRule;
use gpui::{AnyElement, App, IntoElement, Styled, Window, div};

#[derive(Default)]
pub(super) struct MockPlayer {
    pub(super) loaded_url: Option<String>,
    pub(super) loaded_nonce: u64,
    pub(super) visible: bool,
    pub(super) overlay_hidden: bool,
    #[allow(dead_code)]
    pub(super) embed_rules: Vec<EmbedRule>,
    #[allow(dead_code)]
    pub(super) destroyed_count: usize,
    #[allow(dead_code)]
    pub(super) load_count: usize,
    #[allow(dead_code)]
    pub(super) seek_count: usize,
    #[allow(dead_code)]
    pub(super) last_seek_secs: Option<u32>,
}

impl MockPlayer {
    pub(super) fn set_embed_rules(&mut self, rules: &[EmbedRule]) {
        self.embed_rules = rules.to_vec();
    }

    pub(super) fn render_slot(
        &mut self,
        _window: &mut Window,
        _cx: &mut App,
        url: &str,
        seek_nonce: u64,
        seek_secs: Option<u32>,
    ) -> AnyElement {
        let already_loaded = self.loaded_url.is_some();
        if self.loaded_url.as_deref() != Some(url) || self.loaded_nonce != seek_nonce {
            if already_loaded && let Some(secs) = seek_secs {
                self.seek_count += 1;
                self.last_seek_secs = Some(secs);
            } else {
                self.load_count += 1;
                self.last_seek_secs = None;
            }
            self.loaded_url = Some(url.to_owned());
            self.loaded_nonce = seek_nonce;
        }
        self.visible = !self.overlay_hidden;
        div().size_full().into_any_element()
    }

    pub(super) fn set_overlay_hidden(&mut self, hidden: bool) {
        self.overlay_hidden = hidden;
        if hidden {
            self.visible = false;
        }
    }

    pub(super) fn destroy(&mut self) {
        if self.loaded_url.is_some() || self.visible {
            self.destroyed_count += 1;
        }
        self.loaded_url = None;
        self.loaded_nonce = 0;
        self.visible = false;
    }
}

impl Drop for MockPlayer {
    fn drop(&mut self) {
        self.destroy();
    }
}
