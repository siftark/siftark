//! Bounded LRU image cache for the native desktop window.
//!
//! Prevents decoded RGBA bitmaps from growing without bound as users scroll
//! through image-heavy shelves, threads, and article galleries.

use gpui::{
    App, AppContext, Entity, ImageCache, ImageCacheError, ImageCacheItem, RenderImage, Resource,
    Window, hash,
};
use std::{
    collections::{HashMap, VecDeque},
    sync::Arc,
};

pub const DEFAULT_MAX_ENTRIES: usize = 128;
pub const DEFAULT_MAX_BYTES: usize = 64 * 1024 * 1024;

#[derive(Debug)]
struct LruBookkeeping {
    max_entries: usize,
    max_bytes: usize,
    entries: HashMap<u64, usize>,
    order: VecDeque<u64>,
    total_bytes: usize,
}

impl LruBookkeeping {
    fn new(max_entries: usize, max_bytes: usize) -> Self {
        Self {
            max_entries,
            max_bytes,
            entries: HashMap::new(),
            order: VecDeque::new(),
            total_bytes: 0,
        }
    }

    fn bytes_of(&self, key: u64) -> Option<usize> {
        self.entries.get(&key).copied()
    }

    fn touch(&mut self, key: u64) {
        if self.entries.contains_key(&key) {
            self.order.retain(|&k| k != key);
            self.order.push_back(key);
        }
    }

    fn insert(&mut self, key: u64, bytes: usize) -> Vec<u64> {
        self.entries.insert(key, bytes);
        self.order.retain(|&k| k != key);
        self.order.push_back(key);
        self.recompute_total();
        self.evict_overflow(key)
    }

    fn record_size(&mut self, key: u64, bytes: usize) -> Vec<u64> {
        let Some(slot) = self.entries.get_mut(&key) else {
            return Vec::new();
        };
        *slot = bytes;
        self.recompute_total();
        self.evict_overflow(key)
    }

    fn clear(&mut self) {
        self.entries.clear();
        self.order.clear();
        self.total_bytes = 0;
    }

    fn recompute_total(&mut self) {
        self.total_bytes = self
            .entries
            .values()
            .fold(0usize, |acc, &b| acc.saturating_add(b));
    }

    fn evict_overflow(&mut self, protected: u64) -> Vec<u64> {
        let mut evicted = Vec::new();
        while self.entries.len() > self.max_entries || self.total_bytes > self.max_bytes {
            let Some(pos) = self.order.iter().position(|&k| k != protected) else {
                break;
            };
            if let Some(victim) = self.order.remove(pos)
                && self.entries.remove(&victim).is_some()
            {
                self.recompute_total();
                evicted.push(victim);
            }
        }
        evicted
    }
}

fn decoded_rgba_bytes(image: &RenderImage) -> usize {
    let sz = image.size(0);
    let w = usize::try_from(sz.width.0).unwrap_or(0);
    let h = usize::try_from(sz.height.0).unwrap_or(0);
    w.saturating_mul(h).saturating_mul(4)
}

pub struct BoundedLruImageCache {
    items: HashMap<u64, ImageCacheItem>,
    lru: LruBookkeeping,
}

impl BoundedLruImageCache {
    pub fn new(cx: &mut App) -> Entity<Self> {
        Self::with_limits(DEFAULT_MAX_ENTRIES, DEFAULT_MAX_BYTES, cx)
    }

    pub fn with_limits(max_entries: usize, max_bytes: usize, cx: &mut App) -> Entity<Self> {
        let entity = cx.new(|_cx| Self {
            items: HashMap::new(),
            lru: LruBookkeeping::new(max_entries, max_bytes),
        });
        cx.observe_release(&entity, |cache, cx| {
            cache.lru.clear();
            for (_, item) in std::mem::take(&mut cache.items) {
                if let Some(Ok(image)) = item.get() {
                    cx.drop_image(image, None);
                }
            }
        })
        .detach();
        entity
    }

    fn drop_evicted(&mut self, evicted: Vec<u64>, window: &mut Window, cx: &mut App) {
        for victim in evicted {
            if let Some(item) = self.items.remove(&victim)
                && let Some(Ok(image)) = item.get()
            {
                cx.drop_image(image, Some(window));
            }
        }
    }

    pub fn load(
        &mut self,
        source: &Resource,
        window: &mut Window,
        cx: &mut App,
    ) -> Option<Result<Arc<RenderImage>, ImageCacheError>> {
        let key = hash(source);
        if self.items.contains_key(&key) {
            self.lru.touch(key);
            let result = self.items.get(&key).and_then(|item| item.use_image(window));
            if let Some(Ok(ref image)) = result
                && self.lru.bytes_of(key) == Some(0)
            {
                let bytes = decoded_rgba_bytes(image);
                if bytes > 0 {
                    let evicted = self.lru.record_size(key, bytes);
                    self.drop_evicted(evicted, window, cx);
                }
            }
            return result;
        }
        let item = ImageCacheItem::new(source, cx);
        let result = item.use_image(window);
        let bytes = match &result {
            Some(Ok(image)) => decoded_rgba_bytes(image),
            _ => 0,
        };
        self.items.insert(key, item);
        let evicted = self.lru.insert(key, bytes);
        self.drop_evicted(evicted, window, cx);
        result
    }
}

impl ImageCache for BoundedLruImageCache {
    fn load(
        &mut self,
        resource: &Resource,
        window: &mut Window,
        cx: &mut App,
    ) -> Option<Result<Arc<RenderImage>, ImageCacheError>> {
        BoundedLruImageCache::load(self, resource, window, cx)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn evicts_least_recently_used_when_entry_cap_exceeded() {
        let mut lru = LruBookkeeping::new(3, 1024);
        assert!(lru.insert(1, 10).is_empty());
        assert!(lru.insert(2, 10).is_empty());
        assert!(lru.insert(3, 10).is_empty());
        lru.touch(1);
        let evicted = lru.insert(4, 10);
        assert_eq!(evicted, vec![2]);
        assert_eq!(lru.bytes_of(2), None);
        assert_eq!(lru.bytes_of(1), Some(10));
        assert_eq!(lru.bytes_of(3), Some(10));
        assert_eq!(lru.bytes_of(4), Some(10));
        assert_eq!(lru.total_bytes, 30);
    }

    #[test]
    fn evicts_in_lru_order_when_byte_budget_exceeded() {
        let mut lru = LruBookkeeping::new(10, 100);
        assert!(lru.insert(1, 40).is_empty());
        assert!(lru.insert(2, 40).is_empty());
        lru.touch(1);
        let evicted = lru.insert(3, 35);
        // Key 2 is oldest (40 bytes) -> removing it leaves 75 <= 100 bytes.
        assert_eq!(evicted, vec![2]);
        assert_eq!(lru.total_bytes, 75);

        // Recording a larger size for an existing pending entry triggers eviction of oldest.
        assert!(lru.insert(4, 0).is_empty());
        let evicted = lru.record_size(4, 60);
        // Total before eviction = 40 + 35 + 60 = 135; key 1 is oldest -> 95 <= 100.
        assert_eq!(evicted, vec![1]);
        assert_eq!(lru.bytes_of(1), None);
        assert_eq!(lru.bytes_of(3), Some(35));
        assert_eq!(lru.bytes_of(4), Some(60));
        assert_eq!(lru.total_bytes, 95);
    }

    #[test]
    fn oversized_single_entry_evicts_others_without_self_evicting() {
        let mut lru = LruBookkeeping::new(4, 100);
        assert!(lru.insert(1, 30).is_empty());
        assert!(lru.insert(2, 30).is_empty());
        let evicted = lru.insert(3, 150);
        assert_eq!(evicted, vec![1, 2]);
        assert_eq!(lru.bytes_of(3), Some(150));
        assert_eq!(lru.total_bytes, 150);
    }
}
