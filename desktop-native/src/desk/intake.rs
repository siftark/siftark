use super::*;
use crate::i18n::UiLocale;
use std::path::Path;

fn single_link(text: &str) -> bool {
    let text = text.trim();
    let Some((scheme, rest)) = text.split_once("://") else {
        return false;
    };
    (scheme.eq_ignore_ascii_case("https") || scheme.eq_ignore_ascii_case("http"))
        && !rest.is_empty()
        && !rest.chars().any(char::is_whitespace)
}

fn matches_suffix(path: &Path, suffixes: &[String]) -> bool {
    path.extension()
        .and_then(|s| s.to_str())
        .is_some_and(|suffix| {
            suffixes
                .iter()
                .any(|known| known.trim_start_matches('.').eq_ignore_ascii_case(suffix))
        })
}

impl Desk {
    pub fn multiple_links(text: &str) -> Option<String> {
        let mut links = text.split_whitespace();
        let first = links.next()?;
        let second = links.next()?;
        if !single_link(first) || !single_link(second) || !links.all(single_link) {
            return None;
        }
        Some(text.split_whitespace().collect::<Vec<_>>().join("\n"))
    }

    pub fn composer_link(&self, cx: &App) -> bool {
        single_link(&self.composer.read(cx).value())
    }

    fn unsaved_clip(&self, cx: &App) -> bool {
        self.file.is_some()
            || !self.address.read(cx).value().trim().is_empty()
            || !self.purpose.read(cx).value().trim().is_empty()
    }

    pub(super) fn stage_link(
        &mut self,
        url: String,
        pick: bool,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        if self.busy() || self.unsaved_clip(cx) {
            self.notice = Some(
                self.t(
                    "已有未保存的收藏，请先处理后再导入。",
                    "Finish or clear the unsaved clip before importing another.",
                )
                .into(),
            );
            return;
        }
        if !pick {
            self.composer
                .update(cx, |field, cx| field.set_value("", window, cx));
        }
        self.go(Route::Capture, window, cx);
        self.address
            .update(cx, |field, cx| field.set_value(url, window, cx));
        if pick {
            self.pick_file(cx);
        } else {
            self.purpose.update(cx, |field, cx| field.focus(window, cx));
        }
    }

    pub fn is_image(&self, path: &Path) -> bool {
        matches_suffix(path, &self.nav.imports.image)
    }

    fn accept_file(&mut self, path: PathBuf) -> bool {
        let formats = &self.nav.imports;
        if !self.is_image(&path)
            && !matches_suffix(&path, &formats.file)
            && !matches_suffix(&path, &formats.video)
        {
            self.notice = Some(
                self.t(
                    "暂不支持此格式。请选择 Markdown、HTML、图片或音视频文件。",
                    "Unsupported file format. Choose Markdown, HTML, image, or audio/video files.",
                )
                .into(),
            );
            return false;
        }
        self.file = Some(path);
        self.notice = None;
        true
    }

    pub fn drop_files(
        &mut self,
        paths: &ExternalPaths,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        if self.preview.is_some() {
            return;
        }
        if self.busy() || self.collecting() {
            self.notice = Some(
                self.t(
                    "正在保存，请稍后再拖入文件。",
                    "Saving in progress. Drop files again once it finishes.",
                )
                .into(),
            );
        } else if paths.paths().is_empty() {
            return;
        } else if paths.paths().len() == 1
            && !self.sample
            && paths.paths()[0]
                .extension()
                .is_some_and(|s| s.eq_ignore_ascii_case("opml"))
        {
            self.go(Route::Inbox(None), window, cx);
            self.import_list(paths.paths()[0].clone());
        } else if self.file.is_some() || (self.route != Route::Capture && self.unsaved_clip(cx)) {
            self.notice = Some(
                self.t(
                    "已有未保存的收藏，请先处理，或在新建收藏中更换文件。",
                    "An unsaved clip is already staged. Save it first or replace the file in New Clip.",
                )
                .into(),
            );
        } else {
            let formats = &self.nav.imports;
            let supported: Vec<PathBuf> = paths
                .paths()
                .iter()
                .filter(|p| {
                    matches_suffix(p, &formats.image)
                        || matches_suffix(p, &formats.file)
                        || matches_suffix(p, &formats.video)
                })
                .cloned()
                .collect();
            if supported.is_empty() {
                self.notice = Some(
                    self.t(
                        "暂不支持此格式。请选择 Markdown、HTML、图片或音视频文件。",
                        "Unsupported file format. Choose Markdown, HTML, image, or audio/video files.",
                    )
                    .into(),
                );
            } else {
                let mut iter = supported.into_iter();
                if let Some(first) = iter.next() {
                    self.drop_queue.extend(iter);
                    let remaining = self.drop_queue.len();
                    if self.accept_file(first) {
                        if self.route != Route::Capture {
                            self.go(Route::Capture, window, cx);
                        }
                        if remaining > 0 {
                            self.notice = Some(match self.locale {
                                UiLocale::ZhCn => {
                                    format!("已载入第 1 个文件，队列中另有 {remaining} 个待保存。")
                                }
                                UiLocale::EnUs => {
                                    format!("Loaded file 1; {remaining} more queued to save.")
                                }
                            });
                        }
                    }
                }
            }
        }
        cx.notify();
    }

    pub(super) fn pick_file(&mut self, cx: &mut Context<Self>) {
        let prompt = self.t("选择文件", "Choose File");
        let result = cx.prompt_for_paths(PathPromptOptions {
            files: true,
            directories: false,
            multiple: false,
            prompt: Some(prompt.into()),
        });
        let epoch = self.epoch;
        cx.spawn(async move |this, cx| {
            let choice = result.await;
            let _ = this.update(cx, |s, cx| {
                if s.epoch != epoch || s.busy() {
                    return;
                }
                match choice {
                    Ok(Ok(Some(mut paths))) => {
                        if let Some(path) = paths.pop() {
                            if matches!(s.route, Route::Inbox(_) | Route::Updates(_)) {
                                s.import_list(path);
                            } else {
                                s.accept_file(path);
                            }
                        }
                    }
                    Ok(Ok(None)) => {}
                    _ => {
                        s.notice = Some(
                            s.t(
                                "文件选择器暂时不可用。",
                                "File picker is temporarily unavailable.",
                            )
                            .into(),
                        )
                    }
                }
                cx.notify();
            });
        })
        .detach();
    }

    pub(super) fn save_clip(&mut self, cx: &Context<Self>) {
        if self.busy() || self.running_job().is_some() {
            return;
        }
        let url = self.address.read(cx).value().trim().to_owned();
        let note = self.purpose.read(cx).value().trim().to_owned();
        if Self::multiple_links(&url).is_some() {
            self.notice = Some(
                self.t(
                    "识别到多条链接，请切换到批量收藏。",
                    "Multiple links detected. Switch to Batch Collect instead.",
                )
                .into(),
            );
            return;
        }
        if url.is_empty() && self.file.is_none() {
            self.notice = Some(
                self.t(
                    "先粘贴链接或选择文件。",
                    "Paste a link or choose a file first.",
                )
                .into(),
            );
            return;
        }
        self.notice = None;
        self.translation_notice_active = false;
        self.request(
            "capture",
            json!({"url":url,"note":note,"file":self.file,"intent":self.intent}),
            Pending::Capture(self.epoch),
        );
    }
}

#[cfg(test)]
mod tests {
    use super::{Desk, single_link};
    #[test]
    fn multi_link_detection_leaves_natural_language_for_chat() {
        assert_eq!(
            Desk::multiple_links("https://one.example \n http://two.example").as_deref(),
            Some("https://one.example\nhttp://two.example")
        );
        for q in [
            "https://one.example",
            "https://one.example https://two.example 有什么区别？",
            "看看 http://one.example",
        ] {
            assert!(Desk::multiple_links(q).is_none());
        }
    }
    #[test]
    fn only_a_bare_link_goes_to_the_save_form() {
        assert!(single_link("  https://example.net/path?q=收藏#here  "));
        assert!(single_link("HTTP://example.com/"));
        for q in [
            "file:///tmp/example",
            "https://",
            "https://a.test/ 和其他文章有什么共同点？",
            "总结 https://example.net",
            "文字",
        ] {
            assert!(!single_link(q));
        }
    }
}
