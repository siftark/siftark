//! Keep today's visible order fixed while the reader moves through it.
//! An ordinary next/previous click never changes the read state.
use super::*;

pub struct FirstPassage {
    pub id: String,
    pub title: String,
    pub target: Target,
}

pub struct ReadingSet {
    pub home: Route,
    pub items: Vec<(Target, String)>,
}

impl ReadingPick {
    pub fn start(&self) -> Target {
        let mut target = self.target.clone();
        if self.position.is_none() {
            target.doc = None;
        }
        target
    }
}

impl ReadingSet {
    pub fn position(&self, article: &Article) -> Option<usize> {
        self.items
            .iter()
            .position(|(t, _)| t.id == article.id && t.capture == article.capture)
    }

    pub fn route(&self, step: usize) -> Route {
        self.items
            .get(step)
            .map(|(t, _)| Route::Read(t.clone(), None))
            .unwrap_or_else(|| self.home.clone())
    }
}

impl Desk {
    pub(super) fn choose_passage(
        &mut self,
        note: Option<String>,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        let Some(note) = note else {
            self.first_passage = None;
            return;
        };
        let Page::Notebook(list) = &self.page else {
            return;
        };
        let Some(entry) = list
            .items
            .iter()
            .find(|n| n.id == note && n.quote.is_some())
        else {
            return;
        };
        if let Some(left) = &self.first_passage {
            if left.id == note {
                self.first_passage = None;
            } else if left.target == entry.target {
                self.notice = Some(
                    self.t(
                        "两条笔记指向同一段原文，请再选另一段。",
                        "Both notes point to the same passage. Pick a different one.",
                    )
                    .into(),
                );
            } else {
                let route = Route::Compare(left.id.clone(), note);
                self.first_passage = None;
                self.go(route, window, cx);
            }
        } else {
            self.first_passage = Some(FirstPassage {
                id: note,
                title: entry.title.clone(),
                target: entry.target.clone(),
            });
        }
    }

    pub(super) fn start_reading(
        &mut self,
        target: Target,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        let Page::Today(day) = &self.page else { return };
        let items = day
            .resume
            .iter()
            .chain(day.picks.iter())
            .take(4)
            .map(|pick| (pick.start(), pick.title.clone()))
            .collect();
        self.reading = Some(ReadingSet {
            home: self.route.clone(),
            items,
        });
        self.go(Route::Read(target, None), window, cx);
    }

    pub(super) fn read_through(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        if self.busy() {
            return;
        }
        let (Some(sequence), Page::Article(article)) = (&self.reading, &self.page) else {
            return;
        };
        let Some(index) = sequence.position(article) else {
            return;
        };
        if article.next.is_some() || !article.readable {
            return;
        }
        let next = sequence.route(index + 1);
        if article.read {
            self.go(next, window, cx);
        } else {
            self.request(
                "mark",
                json!({"rid":article.id,"field":"read","enabled":true}),
                Pending::ReadThrough(self.epoch, next),
            );
        }
    }

    pub(super) fn save_reflection(&mut self, cx: &Context<Self>) {
        let Page::Review(review) = &self.page else {
            return;
        };
        let text = self.response.read(cx).value();
        if text.trim().is_empty() {
            self.notice = Some(
                self.t(
                    "先写下你的理解，再保存为原段批注。",
                    "Write your reflection before saving it as a passage note.",
                )
                .into(),
            );
        } else if text.trim().chars().count() > 8000 {
            self.notice = Some(
                self.t(
                    "单条批注最多 8,000 字。",
                    "A single note cannot exceed 8,000 characters.",
                )
                .into(),
            );
        } else if !self.busy() {
            self.request(
                "save_reflection",
                json!({"note":review.card.id,"text":text.trim()}),
                Pending::Change("save_reflection", self.epoch, OptimisticRollback::None),
            );
        }
    }
}
