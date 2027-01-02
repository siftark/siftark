//! Bounded O(1) LRU image cache for the native desktop window.
//!
//! Prevents decoded RGBA bitmaps from growing without bound as users scroll
//! through image-heavy shelves, threads, and article galleries while keeping
//! per-frame `touch` and eviction strictly O(1).

use gpui::{
    App, AppContext, Entity, ImageCache, ImageCacheError, ImageCacheItem, RenderImage, Resource,
    Window, hash,
};
use std::{collections::HashMap, sync::Arc};

pub const DEFAULT_MAX_ENTRIES: usize = 128;
pub const DEFAULT_MAX_BYTES: usize = 64 * 1024 * 1024;

#[derive(Debug)]
struct LruNode {
    key: u64,
    bytes: usize,
    prev: Option<usize>,
    next: Option<usize>,
}

/// Arena-backed intrusive doubly-linked list + HashMap for O(1) touch, insert,
/// incremental byte accounting, and eviction with zero `unsafe`.
#[derive(Debug)]
struct LruBookkeeping {
    max_entries: usize,
    max_bytes: usize,
    index: HashMap<u64, usize>,
    nodes: Vec<Option<LruNode>>,
    free_slots: Vec<usize>,
    head: Option<usize>, // LRU (oldest)
    tail: Option<usize>, // MRU (newest)
    total_bytes: usize,
}

impl LruBookkeeping {
    fn new(max_entries: usize, max_bytes: usize) -> Self {
        Self {
            max_entries,
            max_bytes,
            index: HashMap::new(),
            nodes: Vec::new(),
            free_slots: Vec::new(),
            head: None,
            tail: None,
            total_bytes: 0,
        }
    }

    fn bytes_of(&self, key: u64) -> Option<usize> {
        let &slot = self.index.get(&key)?;
        self.nodes[slot].as_ref().map(|n| n.bytes)
    }

    fn unlink(&mut self, slot: usize) {
        let (prev, next) = match self.nodes[slot].as_mut() {
            Some(node) => {
                let links = (node.prev, node.next);
                node.prev = None;
                node.next = None;
                links
            }
            None => return,
        };
        if let Some(p) = prev {
            if let Some(pnode) = self.nodes[p].as_mut() {
                pnode.next = next;
            }
        } else {
            self.head = next;
        }
        if let Some(n) = next {
            if let Some(nnode) = self.nodes[n].as_mut() {
                nnode.prev = prev;
            }
        } else {
            self.tail = prev;
        }
    }

    fn push_tail(&mut self, slot: usize) {
        let prev_tail = self.tail;
        if let Some(node) = self.nodes[slot].as_mut() {
            node.prev = prev_tail;
            node.next = None;
        }
        if let Some(t) = prev_tail {
            if let Some(tnode) = self.nodes[t].as_mut() {
                tnode.next = Some(slot);
            }
        } else {
            self.head = Some(slot);
        }
        self.tail = Some(slot);
    }

    fn move_to_tail(&mut self, slot: usize) {
        if self.tail == Some(slot) {
            return;
        }
        self.unlink(slot);
        self.push_tail(slot);
    }

    fn touch(&mut self, key: u64) {
        if let Some(&slot) = self.index.get(&key) {
            self.move_to_tail(slot);
        }
    }

    fn insert(&mut self, key: u64, bytes: usize) -> Vec<u64> {
        if let Some(&slot) = self.index.get(&key) {
            if let Some(node) = self.nodes[slot].as_mut() {
                let old_bytes = node.bytes;
                node.bytes = bytes;
                self.total_bytes = self
                    .total_bytes
                    .saturating_sub(old_bytes)
                    .saturating_add(bytes);
            }
            self.move_to_tail(slot);
        } else {
            let node = LruNode {
                key,
                bytes,
                prev: None,
                next: None,
            };
            let slot = if let Some(free) = self.free_slots.pop() {
                self.nodes[free] = Some(node);
                free
            } else {
                let idx = self.nodes.len();
                self.nodes.push(Some(node));
                idx
            };
            self.index.insert(key, slot);
            self.push_tail(slot);
            self.total_bytes = self.total_bytes.saturating_add(bytes);
        }
        self.evict_overflow(key)
    }

    fn record_size(&mut self, key: u64, bytes: usize) -> Vec<u64> {
        let Some(&slot) = self.index.get(&key) else {
            return Vec::new();
        };
        if let Some(node) = self.nodes[slot].as_mut() {
            let old_bytes = node.bytes;
            node.bytes = bytes;
            self.total_bytes = self
                .total_bytes
                .saturating_sub(old_bytes)
                .saturating_add(bytes);
        }
        self.evict_overflow(key)
    }

    fn clear(&mut self) {
        self.index.clear();
        self.nodes.clear();
        self.free_slots.clear();
        self.head = None;
        self.tail = None;
        self.total_bytes = 0;
    }

    fn evict_overflow(&mut self, protected: u64) -> Vec<u64> {
        let mut evicted = Vec::new();
        while self.index.len() > self.max_entries || self.total_bytes > self.max_bytes {
            let mut cursor = self.head;
            let victim_slot = loop {
                let Some(slot) = cursor else {
                    break None;
                };
                match self.nodes[slot].as_ref() {
                    Some(node) if node.key != protected => break Some(slot),
                    Some(node) => cursor = node.next,
                    None => break None,
                }
            };
            let Some(slot) = victim_slot else {
                break;
            };
            self.unlink(slot);
            if let Some(node) = self.nodes[slot].take() {
                self.index.remove(&node.key);
                self.total_bytes = self.total_bytes.saturating_sub(node.bytes);
                self.free_slots.push(slot);
                evicted.push(node.key);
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

    fn assert_list_invariants(lru: &LruBookkeeping) {
        let mut forward = Vec::new();
        let mut cur = lru.head;
        let mut prev = None;
        let mut sum = 0usize;
        while let Some(slot) = cur {
            let node = lru.nodes[slot].as_ref().expect("live node");
            assert_eq!(node.prev, prev);
            assert_eq!(lru.index.get(&node.key), Some(&slot));
            forward.push(node.key);
            sum = sum.saturating_add(node.bytes);
            prev = Some(slot);
            cur = node.next;
        }
        assert_eq!(prev, lru.tail);
        assert_eq!(forward.len(), lru.index.len());
        assert_eq!(sum, lru.total_bytes);
    }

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
        assert_list_invariants(&lru);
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
        assert_list_invariants(&lru);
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
        assert_list_invariants(&lru);
    }

    #[test]
    fn o1_arena_reuses_slots_and_preserves_invariants_under_churn() {
        let mut lru = LruBookkeeping::new(64, 4096);
        for i in 0u64..2000 {
            let size = ((i % 7) as usize + 1) * 32;
            let _ = lru.insert(i, size);
            if i > 10 {
                lru.touch(i - 5);
                lru.touch(i);
            }
            if i % 13 == 0 {
                let _ = lru.insert(i, size / 2);
            }
            if i % 250 == 0 {
                assert_list_invariants(&lru);
            }
        }
        assert_list_invariants(&lru);
        assert!(lru.index.len() <= 64);
        assert!(lru.total_bytes <= 4096);
        // Arena must reuse freed slots rather than growing linearly with total inserts.
        assert!(lru.nodes.len() <= 66, "nodes grew to {}", lru.nodes.len());
    }
}
