"""Unit tests for build_native.py CLI argument and archive-target validations."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PACKAGING_DIR = ROOT / "packaging" / "macos"
BUILD_NATIVE = PACKAGING_DIR / "build_native.py"


def _load_build_native():
    if str(PACKAGING_DIR) not in sys.path:
        sys.path.insert(0, str(PACKAGING_DIR))
    spec = importlib.util.spec_from_file_location("siftark_build_native", BUILD_NATIVE)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "bad_host",
    [
        "com.acme.my-vault.clipper",
        "BAD.UPPER",
        "a..b",
        ".leading.dot",
        "trailing.dot.",
        "singlelabel",
        "a." + ("b" * 128),
    ],
)
def test_build_native_rejects_invalid_host_name(tmp_path: Path, bad_host: str) -> None:
    mod = _load_build_native()
    assert not mod.is_valid_host_name(bad_host)

    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(BUILD_NATIVE),
            "--allow-dirty",
            "--host-name",
            bad_host,
            "--out",
            str(tmp_path / "out"),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2
    assert "Invalid --host-name" in proc.stderr


def test_build_native_accepts_valid_chromium_host_names() -> None:
    mod = _load_build_native()
    assert mod.is_valid_host_name("app.siftark.clipper")
    assert mod.is_valid_host_name("com.acme.my_vault.clipper_2")
    exact_128 = "a." + ("b" * 126)
    over_129 = "a." + ("b" * 127)
    assert len(exact_128) == 128 and mod.is_valid_host_name(exact_128)
    assert len(over_129) == 129 and not mod.is_valid_host_name(over_129)


def test_build_native_rejects_identical_dmg_and_extension_zip_even_with_overwrite(
    tmp_path: Path,
) -> None:
    same_lower = tmp_path / "Artifact.bin"
    same_upper = tmp_path / "artifact.BIN"

    for first, second in ((same_lower, same_lower), (same_lower, same_upper)):
        proc = subprocess.run(
            [
                sys.executable,
                "-B",
                str(BUILD_NATIVE),
                "--allow-dirty",
                "--overwrite-artifacts",
                "--dmg-out",
                str(first),
                "--extension-zip-out",
                str(second),
                "--out",
                str(tmp_path / "out"),
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode != 0
        assert "must not resolve to the same path" in proc.stderr


def test_default_extension_zip_isolated_for_custom_host_overlay_or_app_name(
    tmp_path: Path,
) -> None:
    mod = _load_build_native()
    out = tmp_path / "Siftark-0.1.0"

    # Official OSS build keeps canonical public filename.
    _, oss_zip, oss_dir = mod.resolve_archive_targets(
        out=out,
        version="0.1.0",
        app_name="Siftark",
        host_name="app.siftark.clipper",
        has_extension_overlay=False,
        build_dmg=False,
        dmg_out=None,
        build_ext_zip=True,
        ext_zip_out=None,
        overwrite_artifacts=False,
    )
    assert oss_zip == (tmp_path / "siftark-browser-extension-0.1.0.zip").resolve()
    assert oss_dir == "siftark-browser-extension"

    # Custom host_name isolates default extension ZIP away from official OSS filename.
    _, host_zip, host_dir = mod.resolve_archive_targets(
        out=out,
        version="0.1.0",
        app_name="Siftark",
        host_name="com.acme.custom_clipper",
        has_extension_overlay=False,
        build_dmg=False,
        dmg_out=None,
        build_ext_zip=True,
        ext_zip_out=None,
        overwrite_artifacts=False,
    )
    assert host_zip == (tmp_path / "siftark-custom-browser-extension-0.1.0.zip").resolve()
    assert host_dir == "siftark-custom-browser-extension"

    # Lowercase --app-name siftark with custom host_name still isolates away from OSS filename.
    _, lower_host_zip, lower_host_dir = mod.resolve_archive_targets(
        out=out,
        version="0.1.0",
        app_name="siftark",
        host_name="com.acme.custom_clipper",
        has_extension_overlay=False,
        build_dmg=False,
        dmg_out=None,
        build_ext_zip=True,
        ext_zip_out=None,
        overwrite_artifacts=False,
    )
    assert lower_host_zip == (tmp_path / "siftark-custom-browser-extension-0.1.0.zip").resolve()
    assert lower_host_dir == "siftark-custom-browser-extension"

    # Custom app_name isolates default extension ZIP with slugged prefix.
    _, app_zip, app_dir = mod.resolve_archive_targets(
        out=tmp_path / "MyVault-0.1.0",
        version="0.1.0",
        app_name="MyVault",
        host_name="app.siftark.clipper",
        has_extension_overlay=False,
        build_dmg=False,
        dmg_out=None,
        build_ext_zip=True,
        ext_zip_out=None,
        overwrite_artifacts=False,
    )
    assert app_zip == (tmp_path / "myvault-browser-extension-0.1.0.zip").resolve()
    assert app_dir == "myvault-browser-extension"


def test_build_native_rejects_abbreviated_flags(tmp_path: Path) -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(BUILD_NATIVE),
            "--allow-dirty",
            f"--ou={tmp_path / 'out'}",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2
    assert "unrecognized arguments" in proc.stderr


def test_assert_no_host_path_leaks_skips_third_party_wheels_on_generic_ci_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load_build_native()
    runner_home = Path("/") / "Users" / "runner"
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: runner_home))

    bundle = tmp_path / "Siftark.app"
    wheel_so = (
        bundle / "Contents/Resources/runtime/lib/python3.12/site-packages/PIL/_imaging.so"
    )
    wheel_so.parent.mkdir(parents=True)
    wheel_so.write_bytes(str(runner_home).encode("utf-8"))
    # Third-party wheel compiled on a hosted runner must not fail on generic CI users.
    mod._assert_no_host_path_leaks(bundle)

    first_party = (
        bundle / "Contents/Resources/runtime/lib/python3.12/site-packages/siftark/cli.py"
    )
    first_party.parent.mkdir(parents=True)
    first_party.write_bytes(str(runner_home).encode("utf-8"))
    with pytest.raises(RuntimeError, match="siftark/cli.py"):
        mod._assert_no_host_path_leaks(bundle)


def test_packaged_siftark_and_browser_host_resolve_symlinks(tmp_path: Path) -> None:
    fake_resources = tmp_path / "App With Space.app" / "Contents" / "Resources"
    fake_bin = fake_resources / "bin"
    fake_browser = fake_resources / "browser"
    fake_runtime_bin = fake_resources / "runtime" / "bin"
    fake_bin.mkdir(parents=True)
    fake_browser.mkdir(parents=True)
    fake_runtime_bin.mkdir(parents=True)

    # Copy both real wrappers and install a stub runtime python3 that prints its resolved argv.
    siftark_target = fake_bin / "siftark"
    siftark_target.write_text(
        (PACKAGING_DIR / "siftark").read_text(encoding="utf-8"), encoding="utf-8"
    )
    siftark_target.chmod(0o755)
    host_target = fake_browser / "host"
    host_target.write_text(
        (PACKAGING_DIR / "browser-host").read_text(encoding="utf-8"), encoding="utf-8"
    )
    host_target.chmod(0o755)
    stub_py = fake_runtime_bin / "python3"
    stub_py.write_text("#!/bin/sh\nprintf '%s\\n' \"$0\" \"$@\"\n", encoding="utf-8")
    stub_py.chmod(0o755)

    # Nested relative symlink chain for the CLI wrapper (distinct name to satisfy test guard).
    hop_dir = tmp_path / "hops" / "inner"
    hop_dir.mkdir(parents=True)
    hop_link = hop_dir / "siftark-hop"
    hop_link.symlink_to("../../App With Space.app/Contents/Resources/bin/siftark")
    entry_link = tmp_path / "local" / "bin" / "siftark-cli"
    entry_link.parent.mkdir(parents=True)
    entry_link.symlink_to(hop_link)

    help_proc = subprocess.run(
        [str(entry_link), "--help"], capture_output=True, text=True, check=False
    )
    assert help_proc.returncode == 0
    assert "Usage: siftark" in help_proc.stdout

    doc_proc = subprocess.run(
        [str(entry_link), "doctor"], capture_output=True, text=True, check=False
    )
    assert doc_proc.returncode == 0
    assert doc_proc.stdout.splitlines()[0] == str(stub_py)

    # Symlinked browser-host preserves invoked basename (`alt-host` -> `--client alt`).
    alt_link = tmp_path / "local" / "bin" / "alt-host"
    alt_link.symlink_to(host_target)
    host_proc = subprocess.run(
        [str(alt_link), "chrome-extension://abcdef/"], capture_output=True, text=True, check=False
    )
    assert host_proc.returncode == 0
    lines = host_proc.stdout.splitlines()
    assert lines[0] == str(stub_py)
    assert "--client" in lines and lines[lines.index("--client") + 1] == "alt"


def test_packaged_siftark_empty_embeddings_dir_falls_back_to_user_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    from siftark.search import embeddings

    fake_resources = tmp_path / "Siftark.app" / "Contents" / "Resources"
    fake_bin = fake_resources / "bin"
    fake_runtime_bin = fake_resources / "runtime" / "bin"
    empty_embeddings = fake_resources / "embeddings"
    fake_bin.mkdir(parents=True)
    fake_runtime_bin.mkdir(parents=True)
    empty_embeddings.mkdir(parents=True)

    siftark_target = fake_bin / "siftark-empty-emb-test"
    siftark_target.write_text(
        (PACKAGING_DIR / "siftark").read_text(encoding="utf-8"), encoding="utf-8"
    )
    siftark_target.chmod(0o755)
    stub_py = fake_runtime_bin / "python3"
    stub_py.write_text(
        '#!/bin/sh\nprintf "FASTEMBED=%s\\n" "${FASTEMBED_CACHE_PATH:-}"\n',
        encoding="utf-8",
    )
    stub_py.chmod(0o755)

    env = {"PATH": "/usr/bin:/bin", "TMPDIR": os.environ.get("TMPDIR", "/tmp")}
    proc = subprocess.run(
        [str(siftark_target), "doctor"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert proc.stdout.strip() == "FASTEMBED="

    # Python's weight-validated resolver ignores empty Resources/embeddings and uses user cache.
    fake_user_cache = tmp_path / "user-cache"
    monkeypatch.delenv("FASTEMBED_CACHE_PATH", raising=False)
    monkeypatch.setattr(sys, "executable", str(stub_py))
    monkeypatch.setattr(embeddings, "USER_EMBEDDING_CACHE_DIR", fake_user_cache)
    monkeypatch.setattr(embeddings, "LEGACY_EMBEDDING_CACHE_DIR", tmp_path / "missing-legacy")
    assert embeddings._bundled_embedding_cache_dir() is None
    assert embeddings.resolve_embedding_cache_dir() == fake_user_cache

    # Once valid weights exist inside Resources/embeddings, resolver selects the bundled dir.
    (empty_embeddings / "model.onnx").write_bytes(b"\x08\x07" + b"\x12\x02hi" * 8)
    (empty_embeddings / "tokenizer.json").write_text('{"version":"1.0"}', encoding="utf-8")
    assert embeddings._bundled_embedding_cache_dir() == empty_embeddings.resolve()
    assert embeddings.resolve_embedding_cache_dir() == empty_embeddings.resolve()
