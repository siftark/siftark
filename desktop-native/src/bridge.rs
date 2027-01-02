//! One private child per window. Pipe I/O and JSON parsing never run in the render loop.
use crate::i18n::{self, UiLocale};
use std::{
    cmp::Ordering,
    collections::{HashSet, VecDeque},
    env,
    ffi::{OsStr, OsString},
    fs,
    io::{BufRead, BufReader, Read, Write},
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    sync::{Arc, Mutex, mpsc},
    thread,
};

const DEFAULT_TOOL_DIRS: &[&str] = &["/opt/homebrew/bin", "/opt/homebrew/sbin", "/usr/local/bin"];
const SYSTEM_FALLBACK_DIRS: &[&str] = &["/usr/bin", "/bin", "/usr/sbin", "/sbin"];
const DEFAULT_LIBRARY_RELPATH: &str = "Documents/Siftark Library";
const USER_CONFIG_RELPATH: &str = "Library/Application Support/Siftark/config.json";
const MAX_REPLY_BYTES: usize = 16 * 1024 * 1024;
const MAX_STDERR_LINES: usize = 64;
const MAX_STDERR_SUMMARY_LINES: usize = 4;
const MAX_STDERR_SUMMARY_CHARS: usize = 400;

use anyhow::{Context, Result};
use async_channel::Receiver;
use serde::Deserialize;
use serde_json::{Value, json};

#[derive(Deserialize)]
pub struct Reply {
    pub id: u64,
    pub error: Option<String>,
    pub data: Option<Value>,
    #[serde(default)]
    pub code: Option<String>,
    #[serde(default)]
    pub fatal: bool,
    #[serde(default)]
    pub sample_partial: bool,
}

impl Reply {
    pub fn is_fatal(&self) -> bool {
        self.fatal
            || self.data.as_ref().is_some_and(|d| {
                d["fatal"].as_bool() == Some(true) || d["upgrade_required"].as_bool() == Some(true)
            })
    }

    pub fn error_code(&self) -> Option<&str> {
        self.code
            .as_deref()
            .or_else(|| self.data.as_ref().and_then(|d| d["code"].as_str()))
    }

    pub fn is_sample_partial(&self) -> bool {
        self.sample_partial
            || self
                .data
                .as_ref()
                .is_some_and(|d| d["sample_partial"].as_bool() == Some(true))
    }
}

pub struct Bridge {
    writer: mpsc::Sender<Value>,
    child: Arc<Mutex<Option<Child>>>,
    stderr_tail: Arc<Mutex<VecDeque<String>>>,
    locale: UiLocale,
    sequence: u64,
    #[cfg(all(test, feature = "ui-test"))]
    _test_requests: Option<mpsc::Receiver<Value>>,
}

impl Drop for Bridge {
    fn drop(&mut self) {
        if let Ok(mut slot) = self.child.lock()
            && let Some(mut child) = slot.take()
        {
            let _ = child.kill();
            let _ = child.wait();
        }
    }
}

fn push_stderr_line(tail: &Arc<Mutex<VecDeque<String>>>, line: String) {
    let trimmed = line.trim();
    if trimmed.is_empty() {
        return;
    }
    if let Ok(mut lines) = tail.lock() {
        if lines.len() >= MAX_STDERR_LINES {
            lines.pop_front();
        }
        lines.push_back(trimmed.to_owned());
    }
}

fn summarize_stderr_lines(lines: &VecDeque<String>) -> Option<String> {
    if lines.is_empty() {
        return None;
    }
    let start = lines.len().saturating_sub(MAX_STDERR_SUMMARY_LINES);
    let mut joined = lines
        .iter()
        .skip(start)
        .map(String::as_str)
        .collect::<Vec<_>>()
        .join("\n");
    if joined.chars().count() > MAX_STDERR_SUMMARY_CHARS {
        joined = joined
            .chars()
            .take(MAX_STDERR_SUMMARY_CHARS.saturating_sub(1))
            .collect();
        joined.push('…');
    }
    (!joined.is_empty()).then_some(joined)
}

impl Bridge {
    pub fn connect(locale: UiLocale) -> (Self, Receiver<Reply>) {
        Self::connect_with(sample_mode(), None, locale)
    }

    pub fn connect_with(
        sample: bool,
        root_override: Option<PathBuf>,
        locale: UiLocale,
    ) -> (Self, Receiver<Reply>) {
        let (writer, requests) = mpsc::channel();
        let (output, replies) = async_channel::bounded(16);
        let child_slot: Arc<Mutex<Option<Child>>> = Arc::new(Mutex::new(None));
        let stderr_tail: Arc<Mutex<VecDeque<String>>> = Arc::new(Mutex::new(VecDeque::new()));
        let child_for_thread = child_slot.clone();
        let stderr_for_thread = stderr_tail.clone();
        thread::spawn(move || {
            if let Err(err) = pump(
                sample,
                root_override,
                locale,
                requests,
                &output,
                child_for_thread,
                stderr_for_thread.clone(),
            ) {
                let text = err.to_string();
                push_stderr_line(&stderr_for_thread, text.clone());
                eprintln!("Local service: {text}");
            }
            // Closing the last sender wakes the reader. A lost connection never replays a write.
        });
        (
            Self {
                writer,
                child: child_slot,
                stderr_tail,
                locale,
                sequence: 0,
                #[cfg(all(test, feature = "ui-test"))]
                _test_requests: None,
            },
            replies,
        )
    }

    #[cfg(all(test, feature = "ui-test"))]
    pub(crate) fn disconnected() -> (Self, Receiver<Reply>) {
        let (writer, requests) = mpsc::channel();
        let (output, replies) = async_channel::bounded(1);
        output.close();
        (
            Self {
                writer,
                child: Arc::new(Mutex::new(None)),
                stderr_tail: Arc::new(Mutex::new(VecDeque::new())),
                locale: UiLocale::ZhCn,
                sequence: 0,
                _test_requests: Some(requests),
            },
            replies,
        )
    }

    pub fn set_locale(&mut self, locale: UiLocale) {
        self.locale = locale;
    }

    pub fn stderr_summary(&self) -> Option<String> {
        let guard = self.stderr_tail.lock().ok()?;
        summarize_stderr_lines(&guard)
    }

    pub fn send(&mut self, op: &str, args: Value) -> Result<u64> {
        self.sequence += 1;
        let id = self.sequence;
        let disconnected = i18n::t(
            self.locale,
            "本机服务已断开，请重新打开纸燕。",
            "Local service disconnected. Please reopen Siftark.",
        );
        self.writer
            .send(json!({"id":id,"op":op,"args":args}))
            .map_err(|_| anyhow::anyhow!("{disconnected}"))?;
        Ok(id)
    }
}

pub fn sample_mode() -> bool {
    match env::current_exe()
        .ok()
        .and_then(|p| p.file_name().map(|n| n.to_owned()))
    {
        Some(n) if n == "SiftarkDemo" => true,
        Some(n) if n == "Siftark" => false,
        _ => env::var_os("SIFTARK_SAMPLE").is_some() || env::var_os("CLIP_NATIVE_SAMPLE").is_some(),
    }
}

fn read_config_ui_language(config_path: &Path) -> Option<UiLocale> {
    let text = fs::read_to_string(config_path).ok()?;
    let value: Value = serde_json::from_str(&text).ok()?;
    let raw = value.get("ui_language")?.as_str()?.trim();
    if raw.is_empty() {
        return None;
    }
    Some(UiLocale::from_str_lossy(raw))
}

fn resolve_initial_locale_inner(
    env_lang: Option<OsString>,
    config_override: Option<OsString>,
    home: Option<&Path>,
) -> UiLocale {
    if let Some(raw) = env_lang
        && let Some(text) = raw.to_str()
        && !text.trim().is_empty()
    {
        return UiLocale::from_str_lossy(text);
    }
    let config_path = config_override
        .filter(|v| !v.is_empty())
        .map(PathBuf::from)
        .or_else(|| home.map(|h| h.join(USER_CONFIG_RELPATH)));
    if let Some(cfg_path) = config_path
        && let Some(configured) = read_config_ui_language(&cfg_path)
    {
        return configured;
    }
    UiLocale::ZhCn
}

/// Read startup UI locale before launching Python so menus, titlebar, and boot
/// errors appear in the right language from millisecond 0.
pub fn initial_locale() -> UiLocale {
    let home = env::var_os("HOME").map(PathBuf::from);
    resolve_initial_locale_inner(
        env::var_os("SIFTARK_UI_LANGUAGE"),
        env::var_os("SIFTARK_CONFIG_PATH"),
        home.as_deref(),
    )
}

fn expand_tilde(raw: &str, home: Option<&Path>) -> PathBuf {
    let trimmed = raw.trim();
    if let Some(h) = home {
        if trimmed == "~" {
            return h.to_path_buf();
        }
        if let Some(rest) = trimmed.strip_prefix("~/") {
            return h.join(rest);
        }
    }
    PathBuf::from(trimmed)
}

fn read_config_library_root(config_path: &Path, home: Option<&Path>) -> Option<PathBuf> {
    let text = fs::read_to_string(config_path).ok()?;
    let value: Value = serde_json::from_str(&text).ok()?;
    let raw = value.get("library_root")?.as_str()?.trim();
    if raw.is_empty() {
        return None;
    }
    Some(expand_tilde(raw, home))
}

struct RootResolveInput<'a> {
    bundled: bool,
    demo: bool,
    root_override: Option<PathBuf>,
    siftark_env: Option<OsString>,
    clip_env: Option<OsString>,
    sample_env: Option<OsString>,
    config_override: Option<OsString>,
    home: Option<&'a Path>,
}

fn resolve_library_root_inner(input: RootResolveInput<'_>) -> Option<PathBuf> {
    if let Some(explicit) = input.root_override {
        return Some(explicit);
    }
    let env_root = input
        .siftark_env
        .filter(|v| !v.is_empty())
        .or_else(|| input.clip_env.filter(|v| !v.is_empty()))
        .map(PathBuf::from);
    if input.demo {
        return input
            .sample_env
            .filter(|v| !v.is_empty())
            .map(PathBuf::from)
            .or(if input.bundled { None } else { env_root });
    }
    if let Some(root) = env_root {
        return Some(root);
    }
    let config_path = input
        .config_override
        .filter(|v| !v.is_empty())
        .map(PathBuf::from)
        .or_else(|| input.home.map(|h| h.join(USER_CONFIG_RELPATH)));
    if let Some(cfg_path) = config_path
        && let Some(configured) = read_config_library_root(&cfg_path, input.home)
    {
        return Some(configured);
    }
    input.home.map(|h| h.join(DEFAULT_LIBRARY_RELPATH))
}

fn python_user_bin_dirs(home: &Path) -> Vec<PathBuf> {
    let base = home.join("Library/Python");
    let Ok(entries) = fs::read_dir(base) else {
        return Vec::new();
    };
    let mut candidates = Vec::new();
    for entry in entries.flatten() {
        let bin = entry.path().join("bin");
        if !bin.is_dir() {
            continue;
        }
        let name = entry.file_name().to_string_lossy().into_owned();
        let parsed = name
            .split('.')
            .map(|part| part.parse::<u32>().ok())
            .collect::<Option<Vec<u32>>>();
        candidates.push((parsed, name, bin));
    }
    candidates.sort_by(|a, b| match (&a.0, &b.0) {
        (Some(va), Some(vb)) => vb.cmp(va).then_with(|| b.1.cmp(&a.1)),
        (Some(_), None) => Ordering::Less,
        (None, Some(_)) => Ordering::Greater,
        (None, None) => b.1.cmp(&a.1),
    });
    candidates.into_iter().map(|(_, _, bin)| bin).collect()
}

fn build_service_path(
    current_path: Option<&OsStr>,
    home: Option<&Path>,
    runtime_bin: Option<&Path>,
    extra_tool_dirs: &[&Path],
    system_fallback_dirs: &[&Path],
) -> Option<OsString> {
    let mut dirs = Vec::new();
    let mut seen = HashSet::new();
    if let Some(current) = current_path {
        for dir in env::split_paths(current) {
            if !dir.as_os_str().is_empty() && seen.insert(dir.clone()) {
                dirs.push(dir);
            }
        }
    }
    let mut push_dir = |dir: PathBuf| {
        if dir.is_dir() && seen.insert(dir.clone()) {
            dirs.push(dir);
        }
    };
    if let Some(bin) = runtime_bin {
        push_dir(bin.to_path_buf());
    }
    if let Some(h) = home {
        push_dir(h.join(".local/bin"));
    }
    for dir in extra_tool_dirs {
        push_dir((*dir).to_path_buf());
    }
    if let Some(h) = home {
        for bin in python_user_bin_dirs(h) {
            push_dir(bin);
        }
    }
    for dir in system_fallback_dirs {
        push_dir((*dir).to_path_buf());
    }
    env::join_paths(dirs).ok()
}

fn service_command(
    demo: bool,
    root_override: Option<PathBuf>,
    locale: UiLocale,
) -> Result<Command> {
    let exe = env::current_exe()?;
    let bundled = exe
        .parent()
        .and_then(|p| p.file_name())
        .is_some_and(|n| n == "MacOS");
    let resources = exe
        .ancestors()
        .nth(2)
        .context(i18n::t(
            locale,
            "找不到运行环境",
            "Runtime environment not found",
        ))?
        .join("Resources");
    let python = if bundled {
        resources.join("runtime/bin/python3")
    } else {
        PathBuf::from(
            env::var_os("SIFTARK_PYTHON")
                .or_else(|| env::var_os("CLIP_NATIVE_PYTHON"))
                .context(i18n::t(
                    locale,
                    "请从纸燕启动器运行",
                    "Please launch Siftark via its launcher",
                ))?,
        )
    };
    let mut cmd = Command::new(python);
    cmd.args(["-I", "-B", "-u", "-m", "siftark.desktop.bridge"]);
    let runtime_bin = bundled.then(|| resources.join("runtime/bin"));
    let home = env::var_os("HOME").map(PathBuf::from);
    let extra_dirs: Vec<&Path> = DEFAULT_TOOL_DIRS.iter().map(Path::new).collect();
    let fallback_dirs: Vec<&Path> = SYSTEM_FALLBACK_DIRS.iter().map(Path::new).collect();
    if let Some(path) = build_service_path(
        env::var_os("PATH").as_deref(),
        home.as_deref(),
        runtime_bin.as_deref(),
        &extra_dirs,
        &fallback_dirs,
    ) {
        cmd.env("PATH", path);
    }
    if demo {
        cmd.arg("--sample");
    }
    let sample_env =
        env::var_os("SIFTARK_SAMPLE_ROOT").or_else(|| env::var_os("CLIP_NATIVE_SAMPLE_ROOT"));
    let root = resolve_library_root_inner(RootResolveInput {
        bundled,
        demo,
        root_override,
        siftark_env: env::var_os("SIFTARK_LIBRARY_ROOT"),
        clip_env: env::var_os("CLIP_LIBRARY_ROOT"),
        sample_env,
        config_override: env::var_os("SIFTARK_CONFIG_PATH"),
        home: home.as_deref(),
    });
    if let Some(root) = root {
        cmd.arg("--root").arg(root);
    } else if !bundled {
        anyhow::bail!(
            "{}",
            i18n::t(locale, "未指定资料库", "Library root not specified")
        );
    }
    Ok(cmd)
}

pub struct UpgradeResult {
    pub message: String,
    pub sample: bool,
}

pub fn upgrade_vault(
    root: &Path,
    persist_config: bool,
    sample: bool,
    locale: UiLocale,
) -> Result<UpgradeResult, String> {
    let exe = env::current_exe().map_err(|e| e.to_string())?;
    let bundled = exe
        .parent()
        .and_then(|p| p.file_name())
        .is_some_and(|n| n == "MacOS");
    let resources = exe
        .ancestors()
        .nth(2)
        .ok_or_else(|| {
            i18n::t(locale, "找不到运行环境", "Runtime environment not found").to_owned()
        })?
        .join("Resources");
    let python = if bundled {
        resources.join("runtime/bin/python3")
    } else {
        PathBuf::from(
            env::var_os("SIFTARK_PYTHON")
                .or_else(|| env::var_os("CLIP_NATIVE_PYTHON"))
                .ok_or_else(|| {
                    i18n::t(
                        locale,
                        "请从纸燕启动器运行",
                        "Please launch Siftark via its launcher",
                    )
                    .to_owned()
                })?,
        )
    };
    let mut cmd = Command::new(python);
    cmd.args([
        "-I",
        "-B",
        "-u",
        "-m",
        "siftark.desktop.bridge",
        "--upgrade-vault",
    ])
    .arg(root);
    if persist_config && !sample {
        cmd.arg("--persist-config");
    }
    if sample {
        cmd.arg("--sample-vault");
    }
    cmd.stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    let runtime_bin = bundled.then(|| resources.join("runtime/bin"));
    let home = env::var_os("HOME").map(PathBuf::from);
    let extra_dirs: Vec<&Path> = DEFAULT_TOOL_DIRS.iter().map(Path::new).collect();
    let fallback_dirs: Vec<&Path> = SYSTEM_FALLBACK_DIRS.iter().map(Path::new).collect();
    if let Some(path) = build_service_path(
        env::var_os("PATH").as_deref(),
        home.as_deref(),
        runtime_bin.as_deref(),
        &extra_dirs,
        &fallback_dirs,
    ) {
        cmd.env("PATH", path);
    }
    let out = cmd.output().map_err(|e| match locale {
        UiLocale::ZhCn => format!("启动升级程序失败：{e}"),
        UiLocale::EnUs => format!("Failed to launch upgrader: {e}"),
    })?;
    let parsed: Value = serde_json::from_slice(&out.stdout).unwrap_or(Value::Null);
    if out.status.success() && parsed["ok"].as_bool() == Some(true) {
        Ok(UpgradeResult {
            message: parsed["message"]
                .as_str()
                .unwrap_or(i18n::t(
                    locale,
                    "已备份并完成升级。",
                    "Backup verified and upgrade completed.",
                ))
                .to_owned(),
            sample: sample || parsed["sample"].as_bool().unwrap_or(false),
        })
    } else {
        let msg = parsed["error"]
            .as_str()
            .map(str::to_owned)
            .unwrap_or_else(|| {
                let err = String::from_utf8_lossy(&out.stderr);
                let tail = err.trim();
                if tail.is_empty() {
                    i18n::t(
                        locale,
                        "升级未能完成，原资料库未被改动。",
                        "Upgrade did not complete; the original library was not modified.",
                    )
                    .to_owned()
                } else {
                    match locale {
                        UiLocale::ZhCn => format!("升级失败：{tail}"),
                        UiLocale::EnUs => format!("Upgrade failed: {tail}"),
                    }
                }
            });
        Err(msg)
    }
}

fn pump(
    demo: bool,
    root_override: Option<PathBuf>,
    locale: UiLocale,
    requests: mpsc::Receiver<Value>,
    output: &async_channel::Sender<Reply>,
    child_slot: Arc<Mutex<Option<Child>>>,
    stderr_tail: Arc<Mutex<VecDeque<String>>>,
) -> Result<()> {
    let mut cmd = service_command(demo, root_override, locale)?;
    let mut child = cmd
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()?;
    let input = Arc::new(Mutex::new(child.stdin.take().context(i18n::t(
        locale,
        "无法建立写入通道",
        "Failed to open service stdin pipe",
    ))?));
    let stdout = child.stdout.take().context(i18n::t(
        locale,
        "无法建立读取通道",
        "Failed to open service stdout pipe",
    ))?;
    if let Some(stderr) = child.stderr.take() {
        let tail = stderr_tail.clone();
        thread::spawn(move || {
            let mut reader = BufReader::new(stderr);
            let mut buf = Vec::new();
            loop {
                buf.clear();
                let Ok(n) = reader.by_ref().take(8192).read_until(b'\n', &mut buf) else {
                    break;
                };
                if n == 0 {
                    break;
                }
                let line = String::from_utf8_lossy(&buf).trim_end().to_owned();
                if !line.is_empty() {
                    push_stderr_line(&tail, line.clone());
                    eprintln!("service stderr: {line}");
                }
            }
        });
    }
    if let Ok(mut slot) = child_slot.lock() {
        *slot = Some(child);
    } else {
        let _ = child.kill();
        let _ = child.wait();
        output.close();
        return Ok(());
    }
    let writer_input = input.clone();
    thread::spawn(move || {
        for request in requests {
            let Ok(mut guard) = writer_input.lock() else {
                break;
            };
            if writeln!(guard, "{request}").is_err() {
                break;
            }
        }
    });
    let mut reader = BufReader::new(stdout);
    let mut buf = Vec::with_capacity(4096);
    loop {
        buf.clear();
        let read_res = reader
            .by_ref()
            .take((MAX_REPLY_BYTES + 1) as u64)
            .read_until(b'\n', &mut buf);
        let Ok(n) = read_res else {
            break;
        };
        if n == 0 {
            break;
        }
        if buf.len() > MAX_REPLY_BYTES {
            let msg = "Reply from local service exceeded size limit";
            push_stderr_line(&stderr_tail, msg.to_owned());
            eprintln!("{msg}");
            break;
        }
        let Ok(line) = std::str::from_utf8(&buf) else {
            let msg = "Non-UTF8 reply from local service";
            push_stderr_line(&stderr_tail, msg.to_owned());
            eprintln!("{msg}");
            break;
        };
        let trimmed = line.trim_end_matches(['\r', '\n']);
        if trimmed.is_empty() {
            continue;
        }
        let Ok(reply) = serde_json::from_str::<Reply>(trimmed) else {
            let msg = "Invalid reply from local service";
            push_stderr_line(&stderr_tail, msg.to_owned());
            eprintln!("{msg}");
            break;
        };
        if output.send_blocking(reply).is_err() {
            break;
        }
    }
    // Always drop stdin and kill before waiting so bad stdout/hangs never deadlock or orphan.
    drop(input);
    output.close();
    if let Ok(mut slot) = child_slot.lock()
        && let Some(mut child) = slot.take()
    {
        let _ = child.kill();
        let _ = child.wait();
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicU64, Ordering as AtomicOrdering};

    struct TempDir(PathBuf);

    impl TempDir {
        fn new(label: &str) -> Self {
            static COUNTER: AtomicU64 = AtomicU64::new(0);
            let n = COUNTER.fetch_add(1, AtomicOrdering::Relaxed);
            let path =
                env::temp_dir().join(format!("siftark-bridge-{label}-{}-{n}", std::process::id()));
            let _ = fs::remove_dir_all(&path);
            fs::create_dir_all(&path).expect("create temp dir");
            Self(path)
        }
    }

    impl Drop for TempDir {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }

    #[test]
    fn resolves_initial_locale_env_over_config_over_default() {
        let tmp = TempDir::new("locale-precedence");
        let home = tmp.0.join("home");
        let cfg_dir = home.join("Library/Application Support/Siftark");
        fs::create_dir_all(&cfg_dir).expect("mkdir cfg");

        assert_eq!(
            resolve_initial_locale_inner(None, None, Some(&home)),
            UiLocale::ZhCn
        );

        fs::write(cfg_dir.join("config.json"), r#"{"ui_language": "en-US"}"#)
            .expect("write config");
        assert_eq!(
            resolve_initial_locale_inner(None, None, Some(&home)),
            UiLocale::EnUs
        );

        assert_eq!(
            resolve_initial_locale_inner(Some(OsString::from("zh-CN")), None, Some(&home)),
            UiLocale::ZhCn
        );
        assert_eq!(
            resolve_initial_locale_inner(Some(OsString::from("en_GB.UTF-8")), None, Some(&home)),
            UiLocale::EnUs
        );
    }

    #[test]
    fn reply_structured_error_helpers_read_top_level_and_data_fields() {
        let top: Reply = serde_json::from_str(
            r#"{"id":0,"error":"boom","fatal":true,"code":"ai_unconfigured","sample_partial":true}"#,
        )
        .unwrap();
        assert!(top.is_fatal());
        assert_eq!(top.error_code(), Some("ai_unconfigured"));
        assert!(top.is_sample_partial());

        let nested: Reply = serde_json::from_str(
            r#"{"id":1,"error":"boom","data":{"fatal":true,"code":"ai_unconfigured","sample_partial":true}}"#,
        )
        .unwrap();
        assert!(nested.is_fatal());
        assert_eq!(nested.error_code(), Some("ai_unconfigured"));
        assert!(nested.is_sample_partial());

        let plain: Reply = serde_json::from_str(r#"{"id":2,"error":"plain"}"#).unwrap();
        assert!(!plain.is_fatal());
        assert_eq!(plain.error_code(), None);
        assert!(!plain.is_sample_partial());
    }

    #[test]
    fn stderr_summary_keeps_bounded_recent_tail() {
        let mut lines = VecDeque::new();
        assert_eq!(summarize_stderr_lines(&lines), None);
        for i in 1..=6 {
            lines.push_back(format!("line {i}"));
        }
        assert_eq!(
            summarize_stderr_lines(&lines).as_deref(),
            Some("line 3\nline 4\nline 5\nline 6")
        );
    }

    #[test]
    fn resolves_library_root_precedence_and_neutral_default() {
        let tmp = TempDir::new("root-precedence");
        let home = tmp.0.join("home");
        let cfg_dir = home.join("Library/Application Support/Siftark");
        fs::create_dir_all(&cfg_dir).expect("mkdir cfg");

        // 1. Neutral default when nothing is configured
        assert_eq!(
            resolve_library_root_inner(RootResolveInput {
                bundled: true,
                demo: false,
                root_override: None,
                siftark_env: None,
                clip_env: None,
                sample_env: None,
                config_override: None,
                home: Some(&home),
            }),
            Some(home.join("Documents/Siftark Library"))
        );

        // 2. config.json overrides neutral default (including ~/ expansion)
        fs::write(
            cfg_dir.join("config.json"),
            r#"{"library_root": "~/CustomVault"}"#,
        )
        .expect("write config");
        assert_eq!(
            resolve_library_root_inner(RootResolveInput {
                bundled: true,
                demo: false,
                root_override: None,
                siftark_env: None,
                clip_env: None,
                sample_env: None,
                config_override: None,
                home: Some(&home),
            }),
            Some(home.join("CustomVault"))
        );

        // 3. CLIP_LIBRARY_ROOT overrides config.json
        assert_eq!(
            resolve_library_root_inner(RootResolveInput {
                bundled: true,
                demo: false,
                root_override: None,
                siftark_env: None,
                clip_env: Some(OsString::from("/tmp/legacy-vault")),
                sample_env: None,
                config_override: None,
                home: Some(&home),
            }),
            Some(PathBuf::from("/tmp/legacy-vault"))
        );

        // 4. SIFTARK_LIBRARY_ROOT overrides CLIP_LIBRARY_ROOT
        assert_eq!(
            resolve_library_root_inner(RootResolveInput {
                bundled: true,
                demo: false,
                root_override: None,
                siftark_env: Some(OsString::from("/tmp/siftark-vault")),
                clip_env: Some(OsString::from("/tmp/legacy-vault")),
                sample_env: None,
                config_override: None,
                home: Some(&home),
            }),
            Some(PathBuf::from("/tmp/siftark-vault"))
        );

        // 5. Explicit in-app root_override wins over everything
        assert_eq!(
            resolve_library_root_inner(RootResolveInput {
                bundled: true,
                demo: true,
                root_override: Some(PathBuf::from("/tmp/in-app-sample")),
                siftark_env: Some(OsString::from("/tmp/siftark-vault")),
                clip_env: None,
                sample_env: None,
                config_override: None,
                home: Some(&home),
            }),
            Some(PathBuf::from("/tmp/in-app-sample"))
        );
    }

    #[test]
    fn build_service_path_enriches_minimal_gui_path_and_sorts_python_versions() {
        let tmp = TempDir::new("enrich");
        let home = tmp.0.join("home");
        let runtime_bin = tmp.0.join("runtime/bin");
        let local_bin = home.join(".local/bin");
        let extra_brew = tmp.0.join("brew/bin");
        let extra_local = tmp.0.join("local/bin");
        let py39 = home.join("Library/Python/3.9/bin");
        let py311 = home.join("Library/Python/3.11/bin");
        let py312 = home.join("Library/Python/3.12/bin");
        let py_misc = home.join("Library/Python/custom/bin");
        let fallback = tmp.0.join("sbin");
        for dir in [
            &runtime_bin,
            &local_bin,
            &extra_brew,
            &extra_local,
            &py39,
            &py311,
            &py312,
            &py_misc,
            &fallback,
        ] {
            fs::create_dir_all(dir).expect("mkdir");
        }
        let current = env::join_paths([Path::new("/usr/bin"), Path::new("/bin")]).expect("join");
        let joined = build_service_path(
            Some(&current),
            Some(&home),
            Some(&runtime_bin),
            &[extra_brew.as_path(), extra_local.as_path()],
            &[Path::new("/usr/bin"), fallback.as_path()],
        )
        .expect("path");
        let result: Vec<PathBuf> = env::split_paths(&joined).collect();
        assert_eq!(
            result,
            vec![
                PathBuf::from("/usr/bin"),
                PathBuf::from("/bin"),
                runtime_bin,
                local_bin,
                extra_brew,
                extra_local,
                py312,
                py311,
                py39,
                py_misc,
                fallback,
            ]
        );
    }

    #[test]
    fn build_service_path_handles_missing_home_and_nonexistent_dirs() {
        let tmp = TempDir::new("missing");
        let existing_extra = tmp.0.join("exists");
        let missing_extra = tmp.0.join("nope");
        let missing_runtime = tmp.0.join("no-runtime");
        fs::create_dir_all(&existing_extra).expect("mkdir");
        let current = env::join_paths([
            Path::new("/usr/bin"),
            Path::new("/usr/bin"),
            Path::new(""),
            Path::new("/custom/caller"),
        ])
        .expect("join");
        let joined = build_service_path(
            Some(&current),
            None,
            Some(&missing_runtime),
            &[missing_extra.as_path(), existing_extra.as_path()],
            &[Path::new("/nonexistent/fallback")],
        )
        .expect("path");
        let result: Vec<PathBuf> = env::split_paths(&joined).collect();
        assert_eq!(
            result,
            vec![
                PathBuf::from("/usr/bin"),
                PathBuf::from("/custom/caller"),
                existing_extra,
            ]
        );
    }
}
