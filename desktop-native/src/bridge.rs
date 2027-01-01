//! One private child per window. Pipe I/O and JSON parsing never run in the render loop.
use std::{
    cmp::Ordering,
    collections::HashSet,
    env,
    ffi::{OsStr, OsString},
    fs,
    io::{BufRead, BufReader, Write},
    path::{Path, PathBuf},
    process::{Command, Stdio},
    sync::mpsc,
    thread,
};

const DEFAULT_TOOL_DIRS: &[&str] = &["/opt/homebrew/bin", "/opt/homebrew/sbin", "/usr/local/bin"];
const SYSTEM_FALLBACK_DIRS: &[&str] = &["/usr/bin", "/bin", "/usr/sbin", "/sbin"];
const DEFAULT_LIBRARY_RELPATH: &str = "Documents/Siftark Library";
const USER_CONFIG_RELPATH: &str = "Library/Application Support/Siftark/config.json";

use anyhow::{Context, Result};
use async_channel::Receiver;
use serde::Deserialize;
use serde_json::{Value, json};

#[derive(Deserialize)]
pub struct Reply {
    pub id: u64,
    pub error: Option<String>,
    pub data: Option<Value>,
}

pub struct Bridge {
    writer: mpsc::Sender<Value>,
    sequence: u64,
}

impl Bridge {
    pub fn connect() -> (Self, Receiver<Reply>) {
        Self::connect_with(sample_mode(), None)
    }

    pub fn connect_with(sample: bool, root_override: Option<PathBuf>) -> (Self, Receiver<Reply>) {
        let (writer, requests) = mpsc::channel();
        let (output, replies) = async_channel::bounded(16);
        thread::spawn(move || {
            if let Err(err) = pump(sample, root_override, requests, &output) {
                eprintln!("Local service: {err}");
            }
            // Closing the last sender wakes the reader. A lost connection never replays a write.
        });
        (
            Self {
                writer,
                sequence: 0,
            },
            replies,
        )
    }

    #[cfg(all(test, feature = "ui-test"))]
    pub(crate) fn disconnected() -> (Self, Receiver<Reply>) {
        let (writer, _requests) = mpsc::channel();
        let (output, replies) = async_channel::bounded(1);
        output.close();
        (
            Self {
                writer,
                sequence: 0,
            },
            replies,
        )
    }

    pub fn send(&mut self, op: &str, args: Value) -> Result<u64> {
        self.sequence += 1;
        let id = self.sequence;
        self.writer
            .send(json!({"id":id,"op":op,"args":args}))
            .map_err(|_| anyhow::anyhow!("本机服务已断开，请重新打开纸燕。"))?;
        Ok(id)
    }
}

pub fn sample_mode() -> bool {
    match env::current_exe()
        .ok()
        .and_then(|p| p.file_name().map(|n| n.to_owned()))
    {
        Some(n) if n == "SiftarkDemo" || n == "ClipNativeDemo" => true,
        Some(n) if n == "Siftark" || n == "ClipNative" => false,
        _ => env::var_os("SIFTARK_SAMPLE").is_some() || env::var_os("CLIP_NATIVE_SAMPLE").is_some(),
    }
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

fn service_command(demo: bool, root_override: Option<PathBuf>) -> Result<Command> {
    let exe = env::current_exe()?;
    let bundled = exe
        .parent()
        .and_then(|p| p.file_name())
        .is_some_and(|n| n == "MacOS");
    let resources = exe
        .ancestors()
        .nth(2)
        .context("找不到运行环境")?
        .join("Resources");
    let python = if bundled {
        resources.join("runtime/bin/python3")
    } else {
        PathBuf::from(
            env::var_os("SIFTARK_PYTHON")
                .or_else(|| env::var_os("CLIP_NATIVE_PYTHON"))
                .context("请从纸燕启动器运行")?,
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
    if bundled && !demo && env::var_os("FASTEMBED_CACHE_PATH").is_none() {
        let models = resources.join("embeddings");
        if models.is_dir() {
            cmd.env("FASTEMBED_CACHE_PATH", models);
        }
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
        anyhow::bail!("未指定资料库");
    }
    Ok(cmd)
}

fn pump(
    demo: bool,
    root_override: Option<PathBuf>,
    requests: mpsc::Receiver<Value>,
    output: &async_channel::Sender<Reply>,
) -> Result<()> {
    let mut cmd = service_command(demo, root_override)?;
    let mut child = cmd.stdin(Stdio::piped()).stdout(Stdio::piped()).spawn()?;
    let mut input = child.stdin.take().context("无法建立写入通道")?;
    let reader = BufReader::new(child.stdout.take().context("无法建立读取通道")?);
    thread::spawn(move || {
        for request in requests {
            if writeln!(input, "{request}").is_err() {
                break;
            }
        }
    });
    for line in reader.lines() {
        let Ok(line) = line else { break };
        let Ok(reply) = serde_json::from_str::<Reply>(&line) else {
            eprintln!("Invalid reply from local service");
            break;
        };
        if output.send_blocking(reply).is_err() {
            break;
        }
    }
    output.close();
    child.wait()?;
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
