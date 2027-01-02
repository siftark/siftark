use crate::protocol::EmbedRule;
use gpui::{AnyElement, App, IntoElement, NativeView, Styled, Window, div, rgb};
use std::ffi::{CString, c_char, c_void};
use std::ptr::NonNull;

unsafe extern "C" {
    fn clip_player_create() -> *mut c_void;
    fn clip_player_ns_view(handle: *mut c_void) -> *mut c_void;
    fn clip_player_set_embed_rules(
        handle: *mut c_void,
        hosts: *const *const c_char,
        paths: *const *const c_char,
        count: usize,
    );
    fn clip_player_load(handle: *mut c_void, url_utf8: *const c_char);
    fn clip_player_seek_or_load(
        handle: *mut c_void,
        seconds: f64,
        fallback_url_utf8: *const c_char,
    );
    fn clip_player_set_suspended(handle: *mut c_void, suspended: bool);
    fn clip_player_destroy(handle: *mut c_void);
}

pub(super) struct NativePlayer {
    handle: *mut c_void,
    native_view: Option<NativeView>,
    loaded_key: Option<(String, u64)>,
    embed_rules: Vec<EmbedRule>,
    overlay_hidden: bool,
}

impl Default for NativePlayer {
    fn default() -> Self {
        Self {
            handle: std::ptr::null_mut(),
            native_view: None,
            loaded_key: None,
            embed_rules: Vec::new(),
            overlay_hidden: false,
        }
    }
}

impl NativePlayer {
    fn push_rules_to_native(&self) {
        if self.handle.is_null() {
            return;
        }
        let mut c_hosts = Vec::with_capacity(self.embed_rules.len());
        let mut c_paths = Vec::with_capacity(self.embed_rules.len());
        for rule in &self.embed_rules {
            if let (Ok(h), Ok(p)) = (
                CString::new(rule.host.to_ascii_lowercase()),
                CString::new(rule.path.as_str()),
            ) {
                c_hosts.push(h);
                c_paths.push(p);
            }
        }
        let host_ptrs: Vec<*const c_char> = c_hosts.iter().map(|s| s.as_ptr()).collect();
        let path_ptrs: Vec<*const c_char> = c_paths.iter().map(|s| s.as_ptr()).collect();
        unsafe {
            clip_player_set_embed_rules(
                self.handle,
                host_ptrs.as_ptr(),
                path_ptrs.as_ptr(),
                host_ptrs.len(),
            );
        }
    }

    pub(super) fn set_embed_rules(&mut self, rules: &[EmbedRule]) {
        self.embed_rules = rules.to_vec();
        self.push_rules_to_native();
    }

    fn ensure_view(&mut self, window: &mut Window, cx: &mut App) -> Option<NativeView> {
        if let Some(view) = &self.native_view {
            return Some(view.clone());
        }
        let ptr = unsafe { clip_player_create() };
        if ptr.is_null() {
            return None;
        }
        let Some(ns_view) = NonNull::new(unsafe { clip_player_ns_view(ptr) }) else {
            unsafe {
                clip_player_destroy(ptr);
            }
            return None;
        };
        match unsafe { NativeView::new(ns_view, window, cx) } {
            Ok(nv) => {
                nv.set_background(rgb(0x0b0d11), cx);
                // Reserve every global app shortcut so focusing WKWebView never swallows them.
                nv.reserve_action::<crate::Quit>();
                nv.reserve_action::<crate::CloseOrQuit>();
                nv.reserve_action::<crate::FindClips>();
                nv.reserve_action::<crate::ChatHistory>();
                nv.reserve_action::<crate::AddClip>();
                nv.reserve_action::<crate::Back>();
                nv.reserve_action::<crate::Forward>();
                nv.reserve_action::<crate::Refresh>();
                nv.reserve_action::<crate::Escape>();
                nv.reserve_action::<crate::Library>();
                nv.reserve_action::<crate::Today>();
                nv.reserve_action::<crate::Notebook>();
                nv.reserve_action::<crate::FeedInbox>();
                nv.reserve_action::<crate::BrowserClips>();
                nv.reserve_action::<crate::OpenActivity>();
                nv.reserve_action::<crate::OpenSettings>();
                nv.reserve_action::<crate::AddBatch>();
                nv.reserve_action::<crate::ToggleSidebar>();
                nv.reserve_action::<crate::NewChat>();
                self.handle = ptr;
                self.push_rules_to_native();
                self.native_view = Some(nv.clone());
                Some(nv)
            }
            Err(_) => {
                unsafe {
                    clip_player_destroy(ptr);
                }
                None
            }
        }
    }

    pub(super) fn render_slot(
        &mut self,
        window: &mut Window,
        cx: &mut App,
        url: &str,
        seek_nonce: u64,
        seek_secs: Option<u32>,
    ) -> AnyElement {
        if self.overlay_hidden {
            if !self.handle.is_null() {
                unsafe {
                    clip_player_set_suspended(self.handle, true);
                }
            }
            return div().size_full().into_any_element();
        }
        let Some(nv) = self.ensure_view(window, cx) else {
            return div().size_full().into_any_element();
        };
        unsafe {
            clip_player_set_suspended(self.handle, false);
        }
        let already_loaded = self.loaded_key.is_some();
        let needs_action = self
            .loaded_key
            .as_ref()
            .is_none_or(|(loaded_url, loaded_nonce)| {
                loaded_url != url || *loaded_nonce != seek_nonce
            });
        if needs_action && let Ok(c_url) = CString::new(url) {
            if already_loaded && let Some(secs) = seek_secs {
                unsafe {
                    clip_player_seek_or_load(self.handle, secs as f64, c_url.as_ptr());
                }
            } else {
                unsafe {
                    clip_player_load(self.handle, c_url.as_ptr());
                }
            }
            self.loaded_key = Some((url.to_owned(), seek_nonce));
        }
        nv.into_element().into_any_element()
    }

    pub(super) fn set_overlay_hidden(&mut self, hidden: bool) {
        self.overlay_hidden = hidden;
        if !self.handle.is_null() {
            unsafe {
                clip_player_set_suspended(self.handle, hidden);
            }
        }
    }

    pub(super) fn destroy(&mut self) {
        // Drop GPUI's NativeView first so Attachment::drop restores firstResponder
        // and detaches from GPUI's container before Objective-C teardown.
        self.native_view = None;
        self.loaded_key = None;
        if !self.handle.is_null() {
            let ptr = self.handle;
            self.handle = std::ptr::null_mut();
            unsafe {
                clip_player_destroy(ptr);
            }
        }
    }
}

impl Drop for NativePlayer {
    fn drop(&mut self) {
        self.destroy();
    }
}
