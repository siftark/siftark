use crate::protocol::{EmbedRule, Playback};
use gpui::{AnyElement, App, IntoElement, RenderOnce, Styled, Window, div};
use std::cell::RefCell;
use std::rc::Rc;

#[cfg(all(target_os = "macos", feature = "desktop", not(feature = "ui-test")))]
mod macos;
#[cfg(not(all(target_os = "macos", feature = "desktop", not(feature = "ui-test"))))]
mod mock;

#[cfg(all(target_os = "macos", feature = "desktop", not(feature = "ui-test")))]
type Backend = macos::NativePlayer;
#[cfg(not(all(target_os = "macos", feature = "desktop", not(feature = "ui-test"))))]
type Backend = mock::MockPlayer;

const YT_EMBED_PREFIX: &str = "https://www.youtube-nocookie.com/embed/";

fn is_valid_youtube_id(video_id: &str) -> bool {
    video_id.len() == 11
        && video_id
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_')
}

fn is_valid_query_param(name: &str) -> bool {
    (1..=32).contains(&name.len()) && name.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_')
}

pub fn is_valid_embed_rule(rule: &EmbedRule) -> bool {
    let host = rule.host.as_str();
    if host.is_empty()
        || host.len() > 253
        || !host.contains('.')
        || host.contains("..")
        || host.starts_with('.')
        || host.ends_with('.')
        || host.starts_with('-')
        || host.ends_with('-')
        || host.parse::<std::net::IpAddr>().is_ok()
        || host.eq_ignore_ascii_case("localhost")
        || host.to_ascii_lowercase().ends_with(".localhost")
        || host.to_ascii_lowercase().ends_with(".local")
        || !host.bytes().all(|b| {
            b.is_ascii_lowercase()
                || b.is_ascii_uppercase()
                || b.is_ascii_digit()
                || b == b'.'
                || b == b'-'
        })
    {
        return false;
    }
    let path = rule.path.as_str();
    !path.is_empty()
        && path.len() <= 256
        && path.starts_with('/')
        && !path.contains("..")
        && !path
            .bytes()
            .any(|b| b <= 0x20 || b >= 0x7f || b == b'\\' || b == b'@' || b == b'?' || b == b'#')
}

pub fn build_embed_url(
    pb: &Playback,
    start_secs: Option<u32>,
    rules: &[EmbedRule],
) -> Option<String> {
    let url = if pb.provider == "youtube" && is_valid_youtube_id(&pb.video_id) {
        let mut u = format!(
            "{YT_EMBED_PREFIX}{}?rel=0&modestbranding=1&autoplay=1&enablejsapi=1",
            pb.video_id
        );
        if let Some(secs) = start_secs.filter(|&s| s > 0) {
            u.push_str(&format!("&start={secs}"));
        }
        u
    } else {
        let base = pb.embed_url.as_deref()?;
        if !rules
            .iter()
            .any(|r| r.provider == pb.provider && is_valid_embed_rule(r))
        {
            return None;
        }
        let mut u = base.to_owned();
        if let Some(secs) = start_secs.filter(|&s| s > 0) {
            let param = pb.time_param.as_deref().unwrap_or("t");
            if !is_valid_query_param(param) {
                return None;
            }
            let (main, frag) = match u.split_once('#') {
                Some((m, f)) => (m, Some(f)),
                None => (u.as_str(), None),
            };
            let sep = if main.contains('?') { '&' } else { '?' };
            u = match frag {
                Some(f) => format!("{main}{sep}{param}={secs}#{f}"),
                None => format!("{main}{sep}{param}={secs}"),
            };
        }
        u
    };
    is_allowed_embed_navigation(&url, rules).then_some(url)
}

pub fn is_allowed_embed_navigation(url: &str, rules: &[EmbedRule]) -> bool {
    if url == "about:blank" {
        return true;
    }
    if url
        .chars()
        .any(|c| c.is_whitespace() || c.is_control() || c == '@' || c == '\\')
    {
        return false;
    }
    let Some(rest) = url.strip_prefix("https://") else {
        return false;
    };
    let head = rest.split(['?', '#']).next().unwrap_or("");
    let Some((authority, path_rest)) = head.split_once('/') else {
        return false;
    };
    let path = format!("/{path_rest}");
    if path.contains("..") {
        return false;
    }
    let host = if let Some((h, port)) = authority.split_once(':') {
        if port != "443" {
            return false;
        }
        h
    } else {
        authority
    };
    if host.is_empty() || host.contains(':') {
        return false;
    }
    if host.eq_ignore_ascii_case("www.youtube-nocookie.com") {
        return path
            .strip_prefix("/embed/")
            .is_some_and(is_valid_youtube_id);
    }
    rules
        .iter()
        .any(|r| is_valid_embed_rule(r) && r.host.eq_ignore_ascii_case(host) && r.path == path)
}

#[derive(Clone, Debug, PartialEq, Eq)]
struct ActivePlayer {
    article_id: String,
    capture_id: Option<String>,
    embed_url: String,
    start_secs: Option<u32>,
    seek_nonce: u64,
    overlay_hidden: bool,
}

#[derive(Default)]
pub struct PlayerController {
    active: Option<ActivePlayer>,
    embed_rules: Vec<EmbedRule>,
    backend: Backend,
}

impl PlayerController {
    pub fn set_embed_rules(&mut self, rules: Vec<EmbedRule>) {
        let valid: Vec<EmbedRule> = rules
            .into_iter()
            .filter(is_valid_embed_rule)
            .take(64)
            .collect();
        self.embed_rules = valid;
        self.backend.set_embed_rules(&self.embed_rules);
        if let Some(active) = &self.active
            && !is_allowed_embed_navigation(&active.embed_url, &self.embed_rules)
        {
            self.stop();
        }
    }

    pub fn is_active(&self) -> bool {
        self.active.is_some()
    }

    pub fn is_active_for(&self, article_id: &str, capture_id: Option<&str>) -> bool {
        self.active
            .as_ref()
            .is_some_and(|a| a.article_id == article_id && a.capture_id.as_deref() == capture_id)
    }

    pub fn active_start_secs(&self) -> Option<u32> {
        self.active.as_ref().and_then(|a| a.start_secs)
    }

    pub fn start(
        &mut self,
        article_id: String,
        capture_id: Option<String>,
        pb: &Playback,
        start_secs: Option<u32>,
        sample: bool,
    ) -> bool {
        if sample {
            return false;
        }
        let Some(embed_url) = build_embed_url(pb, start_secs, &self.embed_rules) else {
            return false;
        };
        let same_target = self.active.as_ref().is_some_and(|a| {
            a.article_id == article_id && a.capture_id.as_deref() == capture_id.as_deref()
        });
        if same_target {
            if let Some(active) = self.active.as_mut() {
                if start_secs.is_some() {
                    active.seek_nonce = active.seek_nonce.wrapping_add(1);
                    active.embed_url = embed_url;
                    active.start_secs = start_secs;
                } else if active.embed_url != embed_url {
                    active.embed_url = embed_url;
                    active.start_secs = start_secs;
                }
            }
            return true;
        }
        self.backend.destroy();
        self.active = Some(ActivePlayer {
            article_id,
            capture_id,
            embed_url,
            start_secs,
            seek_nonce: 0,
            overlay_hidden: false,
        });
        true
    }

    pub fn stop(&mut self) {
        self.active = None;
        self.backend.destroy();
    }

    pub fn sync_overlay_hidden(&mut self, hidden: bool) {
        if let Some(active) = self.active.as_mut() {
            active.overlay_hidden = hidden;
        }
        self.backend.set_overlay_hidden(hidden);
    }

    pub fn render_slot(&mut self, window: &mut Window, cx: &mut App) -> AnyElement {
        let Some((embed_url, seek_nonce, seek_secs)) = self.active.as_ref().map(|a| {
            let in_place = if a.seek_nonce > 0 { a.start_secs } else { None };
            (a.embed_url.clone(), a.seek_nonce, in_place)
        }) else {
            return div().size_full().into_any_element();
        };
        if !is_allowed_embed_navigation(&embed_url, &self.embed_rules) {
            self.stop();
            return div().size_full().into_any_element();
        }
        self.backend
            .render_slot(window, cx, &embed_url, seek_nonce, seek_secs)
    }
}

#[derive(IntoElement)]
pub struct PlayerSlot {
    controller: Rc<RefCell<PlayerController>>,
}

impl PlayerSlot {
    pub fn new(controller: Rc<RefCell<PlayerController>>) -> Self {
        Self { controller }
    }
}

impl RenderOnce for PlayerSlot {
    fn render(self, window: &mut Window, cx: &mut App) -> impl IntoElement {
        self.controller.borrow_mut().render_slot(window, cx)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn yt_pb(id: &str) -> Playback {
        Playback {
            provider: "youtube".into(),
            video_id: id.into(),
            part: None,
            watch_url: format!("https://www.youtube.com/watch?v={id}"),
            supports_time: true,
            poster: None,
            embed_url: None,
            time_param: None,
        }
    }

    fn plugin_pb(embed_url: &str) -> Playback {
        Playback {
            provider: "video_plugin".into(),
            video_id: "VID12345".into(),
            part: Some(2),
            watch_url: "https://videos.example.org/watch/VID12345".into(),
            supports_time: true,
            poster: None,
            embed_url: Some(embed_url.into()),
            time_param: Some("t".into()),
        }
    }

    fn plugin_rule() -> EmbedRule {
        EmbedRule {
            provider: "video_plugin".into(),
            host: "player.example.org".into(),
            path: "/embed.html".into(),
        }
    }

    #[test]
    fn builds_builtin_youtube_and_dynamic_plugin_embed_urls() {
        assert_eq!(
            build_embed_url(&yt_pb("dQw4w9WgXcQ"), Some(42), &[]).as_deref(),
            Some(
                "https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ?rel=0&modestbranding=1&autoplay=1&enablejsapi=1&start=42"
            )
        );

        let pb = plugin_pb("https://player.example.org/embed.html?id=VID12345&p=2");
        // Without plugin rule registered, OSS denies non-YouTube embeds.
        assert_eq!(build_embed_url(&pb, Some(95), &[]), None);
        // With plugin rule registered, trusted (host, path) succeeds.
        assert_eq!(
            build_embed_url(&pb, Some(95), &[plugin_rule()]).as_deref(),
            Some("https://player.example.org/embed.html?id=VID12345&p=2&t=95")
        );
    }

    #[test]
    fn rejects_invalid_ids_rules_and_navigation() {
        assert_eq!(build_embed_url(&yt_pb("short"), None, &[]), None);
        assert_eq!(build_embed_url(&yt_pb("dQw4w9WgXc!"), None, &[]), None);

        let rules = vec![plugin_rule()];
        assert!(is_allowed_embed_navigation("about:blank", &[]));
        assert!(is_allowed_embed_navigation(
            "https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ?autoplay=1",
            &[]
        ));
        assert!(is_allowed_embed_navigation(
            "https://player.example.org/embed.html?id=1",
            &rules
        ));
        assert!(is_allowed_embed_navigation(
            "https://player.example.org:443/embed.html?id=1",
            &rules
        ));
        assert!(!is_allowed_embed_navigation(
            "https://player.example.org/embed.html?id=1",
            &[]
        ));
        assert!(!is_allowed_embed_navigation(
            "http://player.example.org/embed.html?id=1",
            &rules
        ));
        assert!(!is_allowed_embed_navigation(
            "https://player.example.org:8443/embed.html?id=1",
            &rules
        ));
        assert!(!is_allowed_embed_navigation(
            "https://user:pw@player.example.org/embed.html",
            &rules
        ));
        assert!(!is_allowed_embed_navigation(
            "https://player.example.org/other",
            &rules
        ));
        assert!(!is_allowed_embed_navigation(
            "https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ/extra",
            &rules
        ));
        assert!(!is_allowed_embed_navigation(
            "https://evil.example/embed.html",
            &rules
        ));
        assert!(!is_allowed_embed_navigation("file:///etc/passwd", &rules));

        assert!(!is_valid_embed_rule(&EmbedRule {
            provider: "bad".into(),
            host: "localhost".into(),
            path: "/embed".into(),
        }));
        assert!(!is_valid_embed_rule(&EmbedRule {
            provider: "bad".into(),
            host: "player.example.org".into(),
            path: "/../etc/passwd".into(),
        }));
    }

    #[test]
    fn controller_blocks_sample_mode_and_tracks_lifecycle() {
        let mut ctrl = PlayerController::default();
        ctrl.set_embed_rules(vec![plugin_rule()]);
        let pb = plugin_pb("https://player.example.org/embed.html?id=VID12345");

        assert!(!ctrl.start("r1".into(), Some("c1".into()), &pb, None, true));
        assert!(!ctrl.is_active());

        assert!(ctrl.start("r1".into(), Some("c1".into()), &pb, Some(30), false));
        assert!(ctrl.is_active_for("r1", Some("c1")));
        assert!(!ctrl.is_active_for("r1", Some("c2")));
        assert_eq!(ctrl.active_start_secs(), Some(30));

        // Same article seek updates nonce even when clicking the identical timestamp twice
        assert!(ctrl.start("r1".into(), Some("c1".into()), &pb, Some(60), false));
        assert_eq!(ctrl.active_start_secs(), Some(60));
        let nonce_first = ctrl.active.as_ref().map(|a| a.seek_nonce);
        assert!(ctrl.start("r1".into(), Some("c1".into()), &pb, Some(60), false));
        assert_ne!(ctrl.active.as_ref().map(|a| a.seek_nonce), nonce_first);

        ctrl.sync_overlay_hidden(true);
        assert!(ctrl.active.as_ref().is_some_and(|a| a.overlay_hidden));
        ctrl.sync_overlay_hidden(false);
        assert!(ctrl.active.as_ref().is_some_and(|a| !a.overlay_hidden));

        // Switching article clears previous target cleanly
        let yt = yt_pb("dQw4w9WgXcQ");
        assert!(ctrl.start("r2".into(), None, &yt, None, false));
        assert!(ctrl.is_active_for("r2", None));
        assert!(!ctrl.is_active_for("r1", Some("c1")));

        ctrl.stop();
        assert!(!ctrl.is_active());
    }
}

#[cfg(all(test, feature = "ui-test"))]
mod ui_tests {
    use super::*;
    use crate::desk::Desk;
    use gpui::{AppContext, Entity, EntityInputHandler, Focusable, HeadlessAppContext, px, size};
    use std::sync::Arc;

    #[test]
    fn composer_keeps_focus_and_accepts_text_across_player_lifecycle() {
        let mut app =
            HeadlessAppContext::new(Arc::new(gpui_platform_apple::AppleTextSystem::new()));
        app.update(crate::initialize);
        let desk_slot: Rc<RefCell<Option<Entity<Desk>>>> = Rc::default();
        let desk_capture = desk_slot.clone();
        let win = app
            .open_window(size(px(1190.), px(800.)), move |window, cx| {
                let desk = cx.new(|cx| Desk::new_detached(window, cx));
                *desk_capture.borrow_mut() = Some(desk.clone());
                cx.new(|cx| gpui_component::Root::new(desk, window, cx))
            })
            .expect("open headless window");
        let desk = desk_slot.borrow().clone().expect("desk");
        let pb = Playback {
            provider: "youtube".into(),
            video_id: "dQw4w9WgXcQ".into(),
            part: None,
            watch_url: "https://www.youtube.com/watch?v=dQw4w9WgXcQ".into(),
            supports_time: true,
            poster: None,
            embed_url: None,
            time_param: None,
        };

        // Start inline player, render active + overlay-hidden + restored slots.
        app.update_window(win.into(), |_, window, cx| {
            let player = desk.read(cx).player.clone();
            assert!(player.borrow_mut().start(
                "r1".into(),
                Some("c1".into()),
                &pb,
                Some(15),
                false
            ));
            player.borrow_mut().sync_overlay_hidden(false);
            let _ = PlayerSlot::new(player.clone()).render(window, cx);
            assert!(player.borrow().backend.visible);
            assert_eq!(player.borrow().backend.load_count, 1);
            assert_eq!(player.borrow().backend.seek_count, 0);

            // Seeking on the same already-loaded video uses in-place seek without full reload.
            assert!(player.borrow_mut().start(
                "r1".into(),
                Some("c1".into()),
                &pb,
                Some(95),
                false
            ));
            let _ = PlayerSlot::new(player.clone()).render(window, cx);
            assert_eq!(player.borrow().backend.load_count, 1);
            assert_eq!(player.borrow().backend.seek_count, 1);
            assert_eq!(player.borrow().backend.last_seek_secs, Some(95));

            player.borrow_mut().sync_overlay_hidden(true);
            let _ = PlayerSlot::new(player.clone()).render(window, cx);
            assert!(!player.borrow().backend.visible);

            player.borrow_mut().sync_overlay_hidden(false);
            let _ = PlayerSlot::new(player.clone()).render(window, cx);
            assert!(player.borrow().backend.visible);

            player.borrow_mut().stop();
            assert!(!player.borrow().is_active());
            assert_eq!(player.borrow().backend.destroyed_count, 1);

            let composer = desk.read(cx).composer.clone();
            composer.update(cx, |input, cx| input.focus(window, cx));
            assert!(composer.read(cx).focus_handle(cx).is_focused(window));
            composer.update(cx, |input, cx| {
                EntityInputHandler::replace_text_in_range(input, None, "abc", window, cx);
            });
            assert!(composer.read(cx).focus_handle(cx).is_focused(window));
            assert_eq!(composer.read(cx).value().as_str(), "abc");
        })
        .expect("update window");
    }
}
