//! A single user-requested group of subscriptions. No timer or auto-fetch on navigation.
use super::*;
use std::collections::{HashSet, VecDeque};

pub(super) const GROUP: usize = 12;

#[derive(Default)]
pub struct Updates {
    pub page: usize,
    pub errors: HashMap<String, String>,
    pub pending: VecDeque<String>,
    pub total: usize,
    pub stopping: bool,
}

impl SourceList {
    pub fn groups(&self) -> usize {
        self.sources.len().div_ceil(GROUP)
    }

    pub fn group(&self, n: usize) -> &[FeedSource] {
        self.sources.chunks(GROUP).nth(n).unwrap_or_default()
    }
}

pub struct Story<'a> {
    pub source: &'a FeedSource,
    pub index: usize,
    pub item: &'a LinkRow,
}

impl Collection {
    /// Sort dated entries first. With the same article in two feeds, use the
    /// newest occurrence. Unspecified dates keep source and publication order.
    pub fn stories<'a>(&'a self, sources: &'a [FeedSource]) -> Vec<Story<'a>> {
        let mut stories = Vec::new();
        for source in sources {
            if self.updates.errors.contains_key(&source.url) {
                continue;
            }
            if let Some(feed) = self.feed(&source.url) {
                stories.extend(feed.items.iter().enumerate().map(|(index, item)| Story {
                    source,
                    index,
                    item,
                }));
            }
        }
        stories.sort_by(|left, right| right.item.date.cmp(&left.item.date));
        let mut seen = HashSet::new();
        stories.retain(|story| seen.insert(story.item.identity.as_str()));
        stories
    }
}

impl Desk {
    pub fn updating_group(&self) -> bool {
        matches!(self.delivery(), Some(Delivery::Group(..)))
    }

    pub(super) fn update_group(&mut self, retry: bool) {
        let (Route::Updates(group), Page::Inbox(list)) = (&self.route, &self.page) else {
            return;
        };
        let state = &mut self.collect.updates;
        state.pending = list
            .group(*group)
            .iter()
            .filter(|s| !retry || state.errors.contains_key(&s.url))
            .map(|s| s.url.clone())
            .collect();
        state.stopping = false;
        state.page = 0;
        state.total = state.pending.len();
        self.scroll = ScrollHandle::new();
        self.next_source();
    }

    fn next_source(&mut self) {
        let Some(url) = self.collect.updates.pending.pop_front() else {
            return;
        };
        if self.request(
            "preview_feed",
            json!({"url":url}),
            Pending::Deliver(Delivery::Group(url, self.epoch)),
        ) == 0
        {
            self.collect.updates.pending.clear();
        }
    }

    pub(super) fn receive_feed(&mut self, url: String, epoch: u64, reply: Reply) {
        let locale = self.locale;
        let index = reply
            .data
            .and_then(|v| serde_json::from_value::<FeedIndex>(v).ok());
        if let Some(feed) = index.filter(|index| index.source.url == url) {
            self.collect.remember(feed);
        } else {
            // Keep the previous preview accessible on its own page, but do not
            // mix it with this group's refreshed entries.
            self.collect.updates.errors.insert(
                url,
                reply.error.unwrap_or_else(|| {
                    crate::i18n::t(
                        locale,
                        "无法识别返回的目录。",
                        "Unrecognized feed response.",
                    )
                    .to_owned()
                }),
            );
        }
        if epoch != self.epoch {
            return;
        }
        if self.collect.updates.pending.is_empty() {
            if self.collect.updates.stopping {
                self.notice = Some(
                    self.t(
                        "已停止检查。已读取的目录仍可查看。",
                        "Stopped checking feeds. Already-fetched feeds remain available.",
                    )
                    .into(),
                );
            }
        } else {
            self.next_source();
        }
    }
}

#[cfg(test)]
mod tests {
    use crate::protocol::{FeedSource, SourceList};

    #[test]
    fn group_boundaries_never_include_other_sources() {
        let list = SourceList {
            sources: (0..25)
                .map(|n| FeedSource {
                    url: n.to_string(),
                    title: String::new(),
                })
                .collect(),
            path: None,
        };
        assert_eq!(list.groups(), 3);
        assert_eq!(list.group(0).len(), 12);
        assert_eq!(list.group(1)[0].url, "12");
        assert_eq!(list.group(2)[0].url, "24");
        assert!(list.group(3).is_empty());
    }
}
