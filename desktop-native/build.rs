use std::env;
use std::fs;
use std::path::Path;
use std::process::Command;

fn parse_bundle_build(toml: &str) -> u64 {
    let mut in_bundle = false;
    for raw in toml.lines() {
        let line = raw.split('#').next().unwrap_or("").trim();
        if line.is_empty() {
            continue;
        }
        if line.starts_with('[') && line.ends_with(']') {
            in_bundle = line == "[package.metadata.bundle]";
            continue;
        }
        if !in_bundle {
            continue;
        }
        if let Some((key, value)) = line.split_once('=')
            && key.trim() == "build"
        {
            let value = value.trim();
            let build = value.parse::<u64>().unwrap_or_else(|_| {
                panic!("Invalid [package.metadata.bundle].build value in Cargo.toml: {value:?}")
            });
            assert!(
                build > 0,
                "[package.metadata.bundle].build in Cargo.toml must be a positive integer"
            );
            return build;
        }
    }
    panic!("Missing [package.metadata.bundle].build in Cargo.toml");
}

fn build_macos_player(manifest_dir: &Path) {
    let out_dir = env::var("OUT_DIR").expect("OUT_DIR must be set");
    let out_path = Path::new(&out_dir);
    let source = manifest_dir.join("native").join("player.m");
    let obj = out_path.join("player.o");
    let archive = out_path.join("libclip_player.a");

    println!("cargo:rerun-if-changed=native/player.m");
    println!("cargo:rerun-if-env-changed=MACOSX_DEPLOYMENT_TARGET");

    let arch = match env::var("CARGO_CFG_TARGET_ARCH").as_deref() {
        Ok("aarch64") => "arm64",
        Ok("x86_64") => "x86_64",
        other => panic!("Unsupported macOS target arch for player.m: {other:?}"),
    };

    let mut clang = Command::new("clang");
    clang
        .arg("-fobjc-arc")
        .arg("-O2")
        .arg("-Wall")
        .arg("-Wextra")
        .arg("-arch")
        .arg(arch);
    if let Ok(target) = env::var("MACOSX_DEPLOYMENT_TARGET")
        && !target.trim().is_empty()
    {
        clang.arg(format!("-mmacosx-version-min={}", target.trim()));
    }
    let status = clang
        .arg("-c")
        .arg(&source)
        .arg("-o")
        .arg(&obj)
        .status()
        .expect("Failed to invoke clang for native/player.m");
    assert!(status.success(), "clang failed compiling native/player.m");

    let ar_status = Command::new("ar")
        .arg("rcs")
        .arg(&archive)
        .arg(&obj)
        .status()
        .expect("Failed to invoke ar for libclip_player.a");
    assert!(ar_status.success(), "ar failed building libclip_player.a");

    println!("cargo:rustc-link-search=native={out_dir}");
    println!("cargo:rustc-link-lib=static=clip_player");
    println!("cargo:rustc-link-lib=framework=WebKit");
    println!("cargo:rustc-link-lib=framework=AppKit");
    println!("cargo:rustc-link-lib=framework=Foundation");
}

fn main() {
    let manifest_dir = env::var("CARGO_MANIFEST_DIR").expect("CARGO_MANIFEST_DIR must be set");
    let manifest_path = Path::new(&manifest_dir);
    let cargo_toml = manifest_path.join("Cargo.toml");
    println!("cargo:rerun-if-changed=Cargo.toml");
    let text = fs::read_to_string(&cargo_toml).expect("Failed to read Cargo.toml");
    let build = parse_bundle_build(&text);
    println!("cargo:rustc-env=CLIP_BUNDLE_BUILD={build}");

    let target_os = env::var("CARGO_CFG_TARGET_OS").unwrap_or_default();
    let has_desktop = env::var_os("CARGO_FEATURE_DESKTOP").is_some();
    let has_ui_test = env::var_os("CARGO_FEATURE_UI_TEST").is_some();
    if target_os == "macos" && has_desktop && !has_ui_test {
        build_macos_player(manifest_path);
    }
}
