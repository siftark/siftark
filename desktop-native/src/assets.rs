//! Wraps upstream UI assets with embedded monochrome brand icons and safe
//! runtime lookup for optional plugin icons under `<Bundle>/Resources/plugins/icons/`.
//!
//! Directory resolution and plugin SVG bytes are memoized in process-wide caches
//! so render-loop `AssetSource::load` calls perform zero filesystem syscalls.
use gpui::{AssetSource, Result, SharedString};
use std::{
    borrow::Cow,
    collections::HashMap,
    env, fs,
    path::{Path, PathBuf},
    sync::{OnceLock, RwLock},
};

pub struct AppAssets;

const MAX_PLUGIN_ICON_BYTES: u64 = 128 * 1024;
const MAX_CACHED_PLUGIN_ICONS: usize = 128;
const WEB_ICON_BYTES: &[u8] = include_bytes!("../art/brand/web.svg");

const BRAND_ICONS: &[(&str, &[u8])] = &[
    ("brand/x.svg", include_bytes!("../art/brand/x.svg")),
    (
        "brand/github.svg",
        include_bytes!("../art/brand/github.svg"),
    ),
    (
        "brand/youtube.svg",
        include_bytes!("../art/brand/youtube.svg"),
    ),
    ("brand/image.svg", include_bytes!("../art/brand/image.svg")),
    ("brand/web.svg", WEB_ICON_BYTES),
];

type PluginIconCache = RwLock<HashMap<String, Option<&'static [u8]>>>;

static PLUGIN_ICONS_DIR: OnceLock<Option<PathBuf>> = OnceLock::new();
static PLUGIN_ICON_CACHE: OnceLock<PluginIconCache> = OnceLock::new();

pub(crate) fn is_safe_icon_key(key: &str) -> bool {
    !key.is_empty()
        && key.len() <= 64
        && key
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
}

fn plugin_icons_dir_uncached() -> Option<PathBuf> {
    if let Some(raw) = env::var_os("SIFTARK_PLUGIN_ICONS_DIR")
        && !raw.is_empty()
    {
        return fs::canonicalize(PathBuf::from(raw)).ok();
    }
    let exe = env::current_exe().ok()?;
    let bundled = exe
        .parent()
        .and_then(|p| p.file_name())
        .is_some_and(|n| n == "MacOS");
    if !bundled {
        return None;
    }
    let dir = exe
        .ancestors()
        .nth(2)
        .map(|contents| contents.join("Resources/plugins/icons"))?;
    fs::canonicalize(dir).ok()
}

fn cached_plugin_icons_dir() -> Option<&'static Path> {
    PLUGIN_ICONS_DIR
        .get_or_init(plugin_icons_dir_uncached)
        .as_deref()
}

fn load_plugin_icon_from_canonical_root(canonical_root: &Path, key: &str) -> Option<Vec<u8>> {
    if !is_safe_icon_key(key) {
        return None;
    }
    let candidate = canonical_root.join(format!("{key}.svg"));
    let meta = fs::symlink_metadata(&candidate).ok()?;
    if meta.file_type().is_symlink() || !meta.is_file() || meta.len() > MAX_PLUGIN_ICON_BYTES {
        return None;
    }
    let resolved = fs::canonicalize(&candidate).ok()?;
    if !resolved.starts_with(canonical_root) {
        return None;
    }
    fs::read(&resolved).ok()
}

#[cfg(test)]
fn load_plugin_icon(icons_dir: &Path, key: &str) -> Option<Vec<u8>> {
    let root = fs::canonicalize(icons_dir).ok()?;
    load_plugin_icon_from_canonical_root(&root, key)
}

#[cfg(test)]
fn resolve_brand_icon(path: &str, icons_dir: Option<&Path>) -> Option<Cow<'static, [u8]>> {
    if let Some((_, bytes)) = BRAND_ICONS.iter().find(|(name, _)| *name == path) {
        return Some(Cow::Borrowed(*bytes));
    }
    let rest = path.strip_prefix("brand/")?;
    let key = rest.strip_suffix(".svg")?;
    if let Some(dir) = icons_dir
        && let Some(bytes) = load_plugin_icon(dir, key)
    {
        return Some(Cow::Owned(bytes));
    }
    Some(Cow::Borrowed(WEB_ICON_BYTES))
}

fn load_brand_icon_cached(path: &str) -> Option<Cow<'static, [u8]>> {
    if let Some((_, bytes)) = BRAND_ICONS.iter().find(|(name, _)| *name == path) {
        return Some(Cow::Borrowed(*bytes));
    }
    let rest = path.strip_prefix("brand/")?;
    let key = rest.strip_suffix(".svg")?;
    if !is_safe_icon_key(key) {
        return Some(Cow::Borrowed(WEB_ICON_BYTES));
    }
    let cache = PLUGIN_ICON_CACHE.get_or_init(|| RwLock::new(HashMap::new()));
    if let Ok(guard) = cache.read()
        && let Some(entry) = guard.get(key)
    {
        return Some(Cow::Borrowed(entry.unwrap_or(WEB_ICON_BYTES)));
    }
    let loaded =
        cached_plugin_icons_dir().and_then(|dir| load_plugin_icon_from_canonical_root(dir, key));
    if let Ok(mut guard) = cache.write() {
        if let Some(existing) = guard.get(key) {
            return Some(Cow::Borrowed(existing.unwrap_or(WEB_ICON_BYTES)));
        }
        if guard.len() < MAX_CACHED_PLUGIN_ICONS {
            let static_bytes = loaded.map(|vec| &*Box::leak(vec.into_boxed_slice()));
            guard.insert(key.to_owned(), static_bytes);
            return Some(Cow::Borrowed(static_bytes.unwrap_or(WEB_ICON_BYTES)));
        }
    }
    Some(match loaded {
        Some(bytes) => Cow::Owned(bytes),
        None => Cow::Borrowed(WEB_ICON_BYTES),
    })
}

impl AssetSource for AppAssets {
    fn load(&self, path: &str) -> Result<Option<Cow<'static, [u8]>>> {
        if path.starts_with("brand/") {
            return Ok(load_brand_icon_cached(path));
        }
        gpui_kit_assets::AllAssets.load(path)
    }

    fn list(&self, path: &str) -> Result<Vec<SharedString>> {
        if path == "brand" || path == "brand/" {
            return Ok(BRAND_ICONS
                .iter()
                .map(|(name, _)| SharedString::from(*name))
                .collect());
        }
        let mut items = gpui_kit_assets::AllAssets.list(path)?;
        if path.is_empty() {
            items.extend(
                BRAND_ICONS
                    .iter()
                    .map(|(name, _)| SharedString::from(*name)),
            );
        }
        Ok(items)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicU64, Ordering};

    struct TempDir(PathBuf);

    impl TempDir {
        fn new(label: &str) -> Self {
            static COUNTER: AtomicU64 = AtomicU64::new(0);
            let n = COUNTER.fetch_add(1, Ordering::Relaxed);
            let path =
                env::temp_dir().join(format!("siftark-assets-{label}-{}-{n}", std::process::id()));
            let _ = fs::remove_dir_all(&path);
            fs::create_dir_all(&path).expect("mkdir");
            Self(path)
        }
    }

    impl Drop for TempDir {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }

    #[test]
    fn loads_embedded_and_safe_plugin_icons_and_falls_back_to_web() {
        let tmp = TempDir::new("icons");
        let svg = b"<svg viewBox=\"0 0 16 16\"></svg>";
        fs::write(tmp.0.join("preprint.svg"), svg).expect("write svg");

        let built_in = resolve_brand_icon("brand/github.svg", Some(&tmp.0)).expect("github");
        assert!(!built_in.is_empty());

        let plugin = resolve_brand_icon("brand/preprint.svg", Some(&tmp.0)).expect("plugin");
        assert_eq!(plugin.as_ref(), svg);

        let missing = resolve_brand_icon("brand/unknown_plugin.svg", Some(&tmp.0)).expect("web");
        assert_eq!(missing.as_ref(), WEB_ICON_BYTES);
    }

    #[test]
    fn rejects_traversal_and_symlink_escape_for_plugin_icons() {
        let tmp = TempDir::new("escape");
        let icons = tmp.0.join("icons");
        fs::create_dir_all(&icons).expect("mkdir icons");
        let secret = tmp.0.join("secret.svg");
        fs::write(&secret, b"<svg>SECRET</svg>").expect("write secret");
        #[cfg(unix)]
        std::os::unix::fs::symlink(&secret, icons.join("linked.svg")).expect("symlink");

        for bad in [
            "brand/../secret.svg",
            "brand/sub/icon.svg",
            "brand/..svg",
            "brand/.hidden.svg",
            "brand/linked.svg",
        ] {
            let bytes = resolve_brand_icon(bad, Some(&icons)).expect("fallback");
            assert_eq!(bytes.as_ref(), WEB_ICON_BYTES, "failed for {bad}");
        }
    }

    #[test]
    fn cached_loader_returns_borrowed_static_slices() {
        let github = AppAssets
            .load("brand/github.svg")
            .expect("ok")
            .expect("icon");
        assert!(matches!(github, Cow::Borrowed(_)));
        let fallback_first = AppAssets
            .load("brand/nonexistent_plugin_key.svg")
            .expect("ok")
            .expect("fallback");
        let fallback_second = AppAssets
            .load("brand/nonexistent_plugin_key.svg")
            .expect("ok")
            .expect("fallback");
        assert!(matches!(fallback_first, Cow::Borrowed(_)));
        assert!(matches!(fallback_second, Cow::Borrowed(_)));
        assert_eq!(fallback_second.as_ref(), WEB_ICON_BYTES);
    }
}
