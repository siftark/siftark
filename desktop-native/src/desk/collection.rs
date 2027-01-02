//! Explicit feed requests and a single-flight queue. Only the selected rows can
//! become captures. A failed or interrupted request is never reissued on its own.
use super::*;
use crate::i18n::UiLocale;
use std::collections::VecDeque;

#[derive(Clone, PartialEq)]
pub enum Job {
    Batch(usize),
    Feed(String, usize),
}

#[derive(Clone)]
pub enum Collect {
    Plan,
    Edit,
    Fresh,
    Toggle(usize),
    Select(bool),
    Run,
    Stop,
    Preview,
    View(String),
    Refresh,
    Follow(bool),
    Remove(bool),
    ShowFile,
    Mark(String, usize),
    SyncGroup(bool),
    StopGroup,
    DigestPage(usize),
    Filter(bool),
}

#[derive(Clone)]
pub(super) enum Delivery {
    Plan,
    Fetch(String, u64),
    Group(String, u64),
    Follow,
    Link(Job),
}

pub struct Collection {
    pub lines: Entity<TextareaState>,
    pub source: Entity<InputState>,
    pub confirm_remove: bool,
    pub rows: Vec<LinkRow>,
    pub unseen_only: bool,
    pub updates: super::updates::Updates,
    feeds: VecDeque<FeedIndex>,
    queue: VecDeque<usize>,
    pausing: bool,
}

impl Collection {
    pub fn new(lines: Entity<TextareaState>, source: Entity<InputState>) -> Self {
        Self {
            lines,
            source,
            confirm_remove: false,
            rows: vec![],
            unseen_only: false,
            updates: Default::default(),
            feeds: VecDeque::new(),
            queue: VecDeque::new(),
            pausing: false,
        }
    }

    pub fn feed(&self, url: &str) -> Option<&FeedIndex> {
        self.feeds.iter().find(|index| index.source.url == url)
    }
    pub fn selected(&self) -> usize {
        self.rows.iter().filter(|row| row.selected).count()
    }
    pub fn remaining(&self) -> usize {
        self.queue.len()
    }

    fn item(&mut self, job: &Job) -> Option<&mut LinkRow> {
        match job {
            Job::Batch(i) => self.rows.get_mut(*i),
            Job::Feed(url, i) => self
                .feeds
                .iter_mut()
                .find(|f| f.source.url == *url)?
                .items
                .get_mut(*i),
        }
    }
    pub(crate) fn remember(&mut self, feed: FeedIndex) {
        self.updates.errors.remove(&feed.source.url);
        self.feeds.retain(|f| f.source.url != feed.source.url);
        self.feeds.push_front(feed);
        // These are previews, not saved articles. Bound their lifetime to this window.
        self.feeds.truncate(super::updates::GROUP);
    }
}

impl Desk {
    pub(super) fn delivery(&self) -> Option<&Delivery> {
        self.pending.values().find_map(|p| match p {
            Pending::Deliver(action) => Some(action),
            _ => None,
        })
    }
    pub fn collecting(&self) -> bool {
        self.delivery().is_some()
    }
    pub fn running_job(&self) -> Option<&Job> {
        if let Some(Delivery::Link(job)) = self.delivery() {
            Some(job)
        } else {
            None
        }
    }
    pub fn reading_index(&self) -> Option<&str> {
        if let Some(Delivery::Fetch(url, _) | Delivery::Group(url, _)) = self.delivery() {
            Some(url)
        } else {
            None
        }
    }

    pub(super) fn stage_batch(
        &mut self,
        text: String,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        if self.collecting() || !self.collect.lines.read(cx).value().trim().is_empty() {
            self.notice = Some(
                self.t(
                    "上一批链接还在“批量收藏”中。当前输入已保留。",
                    "A previous batch of links is still open in Batch Collect. Your input was preserved.",
                )
                .into(),
            );
            return;
        }
        self.collect
            .lines
            .update(cx, |i, cx| i.set_value(text, window, cx));
        self.composer
            .update(cx, |i, cx| i.set_value("", window, cx));
        self.go(Route::Batch, window, cx);
        self.collect_action(Collect::Plan, window, cx);
    }

    pub(super) fn import_list(&mut self, path: PathBuf) {
        if !self.collecting() && !self.sample {
            self.request(
                "import_feeds",
                json!({"file":path}),
                Pending::Deliver(Delivery::Follow),
            );
        }
    }

    fn start_job(&mut self, job: Job) {
        let Some(row) = self.collect.item(&job) else {
            return;
        };
        if !row.available(self.sample) {
            return;
        }
        row.selected = false;
        row.result = None;
        let args = json!({"url":row.url});
        if self.request("collect_link", args, Pending::Deliver(Delivery::Link(job))) == 0 {
            self.collect.queue.clear();
        }
    }

    pub(super) fn collect_action(
        &mut self,
        action: Collect,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        if matches!(action, Collect::StopGroup) && self.updating_group() {
            self.collect.updates.pending.clear();
            self.collect.updates.stopping = true;
            self.notice = Some(
                self.t(
                    "读完当前来源后停止。",
                    "Will stop after finishing the current feed.",
                )
                .into(),
            );
            return;
        }
        if matches!(action, Collect::Stop) {
            self.collect.queue.clear();
            self.collect.pausing = true;
            self.notice = Some(
                self.t(
                    "当前这条处理完就暂停，其余勾选保留。",
                    "Will pause after the current link finishes; remaining selections stay checked.",
                )
                .into(),
            );
            return;
        }
        if self.collecting() {
            return;
        }
        self.notice = None;
        self.translation_notice_active = false;
        match action {
            Collect::Plan => {
                let text = self.collect.lines.read(cx).value();
                if self.route == Route::Batch && self.collect.rows.is_empty() {
                    self.request(
                        "plan_links",
                        json!({"text":text.as_str()}),
                        Pending::Deliver(Delivery::Plan),
                    );
                }
            }
            Collect::Edit | Collect::Fresh => {
                if matches!(action, Collect::Fresh) {
                    self.collect
                        .lines
                        .update(cx, |i, cx| i.set_value("", window, cx));
                }
                self.collect.rows.clear();
                self.collect.lines.update(cx, |i, cx| i.focus(window, cx));
                self.scroll = ScrollHandle::new();
            }
            Collect::Toggle(i) => {
                if let Some(row) = self.collect.rows.get_mut(i)
                    && row.available(self.sample)
                {
                    row.selected = !row.selected
                }
            }
            Collect::Select(value) => {
                for row in &mut self.collect.rows {
                    row.selected = value && row.available(self.sample)
                }
            }
            Collect::Run => {
                if self.busy() || self.route != Route::Batch {
                    return;
                }
                self.collect.pausing = false;
                self.collect.queue = self
                    .collect
                    .rows
                    .iter()
                    .enumerate()
                    .filter_map(|(i, r)| r.selected.then_some(i))
                    .collect();
                if let Some(first) = self.collect.queue.pop_front() {
                    self.start_job(Job::Batch(first));
                }
            }
            Collect::Preview | Collect::Refresh | Collect::View(_) => {
                let url = match action {
                    Collect::View(url) => {
                        if self.collect.feed(&url).is_some() {
                            self.go(Route::Inbox(Some(url)), window, cx);
                            return;
                        }
                        url
                    }
                    Collect::Refresh => {
                        let Route::Inbox(Some(url)) = &self.route else {
                            return;
                        };
                        url.clone()
                    }
                    _ => self.collect.source.read(cx).value().trim().to_owned(),
                };
                if url.is_empty() {
                    self.notice = Some(
                        self.t(
                            "先粘贴 RSS 或 Atom 订阅地址。",
                            "Paste an RSS or Atom feed URL first.",
                        )
                        .into(),
                    );
                    return;
                }
                self.request(
                    "preview_feed",
                    json!({"url":url}),
                    Pending::Deliver(Delivery::Fetch(url, self.epoch)),
                );
            }
            Collect::Remove(visible) => self.collect.confirm_remove = visible,
            Collect::Follow(follow) => {
                if !follow && !self.collect.confirm_remove {
                    return;
                }
                let Route::Inbox(Some(url)) = &self.route else {
                    return;
                };
                let Page::Inbox(list) = &self.page else {
                    return;
                };
                let entry = self
                    .collect
                    .feed(url)
                    .map(|f| &f.source)
                    .or_else(|| list.sources.iter().find(|s| s.url == *url));
                let Some(entry) = entry else { return };
                let args = json!({"title":entry.title,"url":url,"follow":follow});
                self.collect.confirm_remove = false;
                self.request("follow_feed", args, Pending::Deliver(Delivery::Follow));
            }
            Collect::ShowFile => {
                if let Page::Inbox(list) = &self.page
                    && let Some(file) = &list.path
                {
                    cx.reveal_path(std::path::Path::new(file));
                }
            }
            Collect::Mark(url, i) => {
                if matches!(self.route, Route::Inbox(Some(_)) | Route::Updates(_)) && !self.busy() {
                    self.start_job(Job::Feed(url, i));
                }
            }
            Collect::SyncGroup(retry) => self.update_group(retry),
            Collect::DigestPage(page) => {
                self.collect.updates.page = page;
                self.scroll = ScrollHandle::new();
            }
            Collect::Filter(value) => {
                self.collect.unseen_only = value;
                self.collect.updates.page = 0;
                self.scroll = ScrollHandle::new();
            }
            Collect::Stop | Collect::StopGroup => unreachable!(),
        }
    }

    pub(super) fn delivered(
        &mut self,
        delivery: Delivery,
        reply: Reply,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        if let Delivery::Group(url, epoch) = delivery {
            self.receive_feed(url, epoch, reply);
            return;
        }
        if let Delivery::Link(job) = delivery {
            self.complete_job(job, reply);
            return;
        }
        if let Some(error) = reply.error {
            self.notice = Some(error);
            return;
        }
        let data = reply.data.unwrap_or_default();
        self.notice = Some(
            self.t(
                "本机数据与客户端版本不一致。",
                "Local service data format does not match this client version.",
            )
            .into(),
        );
        match delivery {
            Delivery::Plan => {
                if let Ok(mut plan) = serde_json::from_value::<LinkPlan>(data) {
                    for row in &mut plan.items {
                        row.selected = row.available(self.sample)
                    }
                    self.collect.rows = plan.items;
                    if self.route == Route::Batch {
                        self.focus.focus(window, cx);
                        self.scroll = ScrollHandle::new();
                    }
                    self.notice = None;
                }
            }
            Delivery::Fetch(url, epoch) => {
                if let Ok(index) = serde_json::from_value::<FeedIndex>(data)
                    && index.source.url == url
                {
                    self.collect.remember(index);
                    if self.collect.source.read(cx).value().trim() == url {
                        self.collect
                            .source
                            .update(cx, |field, cx| field.set_value("", window, cx));
                    }
                    self.notice = None;
                    if self.epoch == epoch {
                        self.collect.unseen_only = false;
                        self.go(Route::Inbox(Some(url)), window, cx);
                    }
                }
            }
            Delivery::Follow => {
                let message = data["message"].as_str().map(str::to_owned);
                if let Ok(list) = serde_json::from_value::<SourceList>(data) {
                    self.invalidate_caches();
                    if matches!(self.route, Route::Inbox(_) | Route::Updates(_)) {
                        self.current = 0;
                        self.page = Page::Inbox(list);
                    }
                    self.notice = message;
                }
            }
            Delivery::Link(_) | Delivery::Group(..) => unreachable!(),
        }
    }

    fn complete_job(&mut self, job: Job, reply: Reply) {
        let locale = self.locale;
        let Some(row) = self.collect.item(&job) else {
            return;
        };
        let receipt = reply
            .data
            .and_then(|data| serde_json::from_value::<ClipReceipt>(data).ok());
        if let Some(receipt) = receipt {
            let status = match receipt.state.as_str() {
                "duplicate" | "completed" => Check::Saved,
                _ => Check::Attention,
            };
            let identity = row.identity.clone();
            for item in self
                .collect
                .rows
                .iter_mut()
                .chain(self.collect.feeds.iter_mut().flat_map(|f| &mut f.items))
            {
                if item.identity == identity && item.status != Check::Duplicate {
                    item.id = Some(receipt.id.clone());
                    item.status = status;
                    item.result = Some(receipt.message.clone());
                    item.selected = false;
                }
            }
            self.invalidate_caches();
            self.refresh_nav();
        } else {
            row.result = Some(reply.error.unwrap_or_else(|| {
                crate::i18n::t(
                    locale,
                    "状态未知，请先检查收藏。",
                    "Status unknown. Please check your library first.",
                )
                .into()
            }));
        }
        if let Job::Feed(url, i) = &job
            && (matches!(&self.route,Route::Inbox(Some(active)) if active==url)
                || matches!(self.route, Route::Updates(_)))
            && self.collect.unseen_only
            && let Some(item) = self.collect.feed(url).and_then(|index| index.items.get(*i))
            && item.id.is_some()
        {
            self.notice = item.result.clone();
        }
        if matches!(job, Job::Batch(_)) {
            if let Some(next) = self.collect.queue.pop_front() {
                self.start_job(Job::Batch(next));
            } else if self.collect.pausing {
                self.collect.pausing = false;
                let remaining = self.collect.selected();
                self.notice = Some(match self.locale {
                    UiLocale::ZhCn => format!("已暂停，还有 {remaining} 条待收藏。"),
                    UiLocale::EnUs => format!("Paused. {remaining} selected links remaining."),
                });
            } else if self.route != Route::Batch {
                self.notice = Some(
                    self.t(
                        "本批处理结束，可在批量收藏中查看逐条结果。",
                        "Batch finished. Open Batch Collect to review per-link results.",
                    )
                    .into(),
                )
            }
        }
    }
}
