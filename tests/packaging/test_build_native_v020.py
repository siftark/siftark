"""Unit tests for v0.2.0 packaging, multi-overlay composition, signing, and release templates."""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PACKAGING_DIR = ROOT / "packaging" / "macos"
BUILD_NATIVE = PACKAGING_DIR / "build_native.py"
VERSIONING = PACKAGING_DIR / "versioning.py"
EXTENSION_SRC = ROOT / "browser-extension"


def _load_module(name: str, path: Path):
    if str(PACKAGING_DIR) not in sys.path:
        sys.path.insert(0, str(PACKAGING_DIR))
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_version_manifest_emits_overlay_git_branch_and_redacts_sign_identity(
    tmp_path: Path,
) -> None:
    bn = _load_module("siftark_build_native_v020_manifest", BUILD_NATIVE)
    ver = _load_module("siftark_versioning_v020", VERSIONING)

    overlay_repo = tmp_path / "overlay-repo"
    overlay_repo.mkdir()
    subprocess.run(
        ["git", "init", "--quiet", "-b", "release/overlay-v2"],
        cwd=overlay_repo,
        check=True,
    )
    subprocess.run(["git", "config", "user.name", "Test"], cwd=overlay_repo, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=overlay_repo,
        check=True,
    )
    (overlay_repo / "README.md").write_text("overlay\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=overlay_repo, check=True)
    subprocess.run(["git", "commit", "--quiet", "-m", "init"], cwd=overlay_repo, check=True)
    overlay_meta = ver.git_release_metadata(overlay_repo)

    secret_identity = "Developer ID Application: Example Organization (TEAM123456)"
    manifest = bn.build_version_manifest(
        version="0.1.1",
        build="2",
        app_name="Siftark",
        bundle_id="app.siftark.desktop",
        host_name="app.siftark.clipper",
        meta={"commit": "12345678", "branch": "main", "dirty": False},
        overlay_meta=overlay_meta,
        built_at="2027-01-02T00:00:00Z",
        embeddings_revision=None,
        sign_identity=secret_identity,
        plugin_info={"plugins": ["demo"], "launchers": [], "cli_commands": []},
        copied_icons=[],
        apps_manifest={},
        dmg_artifact=None,
        ext_zip_artifact=None,
        sha256sums_paths=[],
    )
    assert manifest["overlay_git_commit"] == overlay_meta["commit"]
    assert manifest["overlay_git_branch"] == "release/overlay-v2"
    assert manifest["overlay_git_dirty"] is False
    assert manifest["signing_mode"] == "developer_id"
    serialized = json.dumps(manifest)
    assert secret_identity not in serialized
    assert "TEAM123456" not in serialized

    plain = bn.build_version_manifest(
        version="0.1.1",
        build="2",
        app_name="Siftark",
        bundle_id="app.siftark.desktop",
        host_name="app.siftark.clipper",
        meta={"commit": "12345678", "branch": "main", "dirty": False},
        overlay_meta=None,
        built_at="2027-01-02T00:00:00Z",
        embeddings_revision=None,
        sign_identity=None,
        plugin_info={"plugins": [], "launchers": [], "cli_commands": []},
        copied_icons=[],
        apps_manifest={},
        dmg_artifact=None,
        ext_zip_artifact=None,
        sha256sums_paths=[],
    )
    assert plain["overlay_git_commit"] is None
    assert plain["overlay_git_branch"] is None
    assert plain["overlay_git_dirty"] is None
    assert plain["signing_mode"] == "ad_hoc"


def test_single_extension_overlay_preserves_direct_collectors_local(tmp_path: Path) -> None:
    bn = _load_module("siftark_build_native_v020_single_ovl", BUILD_NATIVE)
    target = tmp_path / "ext"
    shutil.copytree(EXTENSION_SRC, target)

    ovl1 = tmp_path / "ovl1"
    ovl1.mkdir()
    (ovl1 / "collectors.local.js").write_text(
        'export default [{ id: "alpha", hosts: ["alpha.example.org"] }];\n',
        encoding="utf-8",
    )
    ovl2 = tmp_path / "ovl2"
    ovl2.mkdir()
    (ovl2 / "extra_note.js").write_text("export const EXTRA = true;\n", encoding="utf-8")

    result = bn._copy_extension_overlay([ovl1, ovl2], target)
    assert result == ["collectors.local.js"]
    assert not (target / "collectors.overlay.1.js").exists()
    assert (target / "extra_note.js").is_file()
    assert 'id: "alpha"' in (target / "collectors.local.js").read_text(encoding="utf-8")
    bn.verify_extension_bundle(target)


def test_multi_extension_overlay_composes_collectors_and_bundles_i18n_and_esm_in_zip(
    tmp_path: Path,
) -> None:
    bn = _load_module("siftark_build_native_v020_multi_ovl", BUILD_NATIVE)
    target = tmp_path / "ext"
    shutil.copytree(EXTENSION_SRC, target)

    ovl_a = tmp_path / "ovl-a"
    ovl_a.mkdir()
    (ovl_a / "alpha_helper.mjs").write_text(
        'export const ALPHA_LABEL = "Alpha Reader";\n',
        encoding="utf-8",
    )
    (ovl_a / "collectors.local.js").write_text(
        'import { ALPHA_LABEL } from "./alpha_helper.mjs";\n'
        "export default [\n"
        '  { id: "alpha", hosts: ["alpha.example.org"], label: "Alpha", labelEn: ALPHA_LABEL },\n'
        "];\n",
        encoding="utf-8",
    )

    ovl_b = tmp_path / "ovl-b"
    ovl_b.mkdir()
    # Deliberately ship a colliding filename and a single-object default export to test robustness.
    (ovl_b / "collectors.overlay.1.js").write_text(
        "export const PREEXISTING = 1;\n",
        encoding="utf-8",
    )
    (ovl_b / "collectors.local.js").write_text(
        'export default { id: "beta", hosts: ["beta.example.org"], '
        'label: "Beta", labelEn: "Beta" };\n',
        encoding="utf-8",
    )

    composed = bn._copy_extension_overlay([ovl_a, ovl_b], target)
    assert len(composed) == 2
    assert composed[0] == "collectors.overlay.1_1.js"
    assert composed[1] == "collectors.overlay.2.js"
    assert (target / "collectors.overlay.1.js").read_text(encoding="utf-8") == (
        "export const PREEXISTING = 1;\n"
    )
    bn.verify_extension_bundle(target)

    # Execute generated aggregator with real Node ESM against the full packaged collectors.js.
    node_bin = shutil.which("node")
    assert node_bin is not None, "node is required to verify generated ES module composition"
    collectors_uri = json.dumps((target / "collectors.js").as_uri())
    probe_script = (
        f"import {{ getCollectors, collectorLabelFor }} from {collectors_uri};\n"
        "const ids = getCollectors().map((c) => c.id);\n"
        "const alphaEn = collectorLabelFor('https://alpha.example.org/p/1', 'en-US');\n"
        "console.log(JSON.stringify({ ids, alphaEn }));\n"
    )
    proc = subprocess.run(
        [node_bin, "--input-type=module", "-e", probe_script],
        capture_output=True,
        text=True,
        check=True,
    )
    parsed = json.loads(proc.stdout)
    assert parsed["ids"][:2] == ["alpha", "beta"]
    assert "youtube-video" in parsed["ids"]
    assert parsed["alphaEn"] == "Alpha Reader"

    # Verify ZIP archive includes i18n.js, composed overlays, future .mjs modules, and legal files.
    zip_out = tmp_path / "siftark-custom-browser-extension-0.1.1.zip"
    bn._build_extension_zip(target, zip_out, archive_dir="siftark-custom-browser-extension")
    with zipfile.ZipFile(zip_out) as zf:
        names = set(zf.namelist())
    for expected in (
        "siftark-custom-browser-extension/i18n.js",
        "siftark-custom-browser-extension/collectors.js",
        "siftark-custom-browser-extension/collectors.local.js",
        "siftark-custom-browser-extension/collectors.overlay.1_1.js",
        "siftark-custom-browser-extension/collectors.overlay.2.js",
        "siftark-custom-browser-extension/alpha_helper.mjs",
        "siftark-custom-browser-extension/LICENSE",
        "siftark-custom-browser-extension/NOTICE",
    ):
        assert expected in names


def test_verify_extension_bundle_rejects_missing_i18n_or_broken_import(tmp_path: Path) -> None:
    bn = _load_module("siftark_build_native_v020_verify_ext", BUILD_NATIVE)
    bn.verify_extension_bundle(EXTENSION_SRC)

    missing_i18n = tmp_path / "ext-no-i18n"
    shutil.copytree(EXTENSION_SRC, missing_i18n)
    (missing_i18n / "i18n.js").unlink()
    with pytest.raises(RuntimeError, match="i18n.js"):
        bn.verify_extension_bundle(missing_i18n)

    broken_import = tmp_path / "ext-broken-import"
    shutil.copytree(EXTENSION_SRC, broken_import)
    (broken_import / "collectors.local.js").write_text(
        'import missing from "./does_not_exist.js";\nexport default [missing];\n',
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="does_not_exist.js"):
        bn.verify_extension_bundle(broken_import)


def test_extension_overlay_rejects_escaping_symlink_on_collectors(tmp_path: Path) -> None:
    bn = _load_module("siftark_build_native_v020_symlink", BUILD_NATIVE)
    outside = tmp_path / "outside.js"
    outside.write_text("export default [];\n", encoding="utf-8")
    ovl = tmp_path / "ovl"
    ovl.mkdir()
    (ovl / "collectors.local.js").symlink_to(outside)

    target = tmp_path / "ext"
    target.mkdir()
    with pytest.raises(ValueError, match="symlink escapes root"):
        bn._copy_extension_overlay([ovl], target)


@pytest.mark.parametrize("bad_identity", ["", "   ", "--options", "-s", "bad\nidentity"])
def test_sign_identity_validation_rejects_invalid_values(
    tmp_path: Path, bad_identity: str
) -> None:
    bn = _load_module("siftark_build_native_v020_sign_bad", BUILD_NATIVE)
    with pytest.raises(ValueError, match="Invalid --sign-identity"):
        bn.normalize_sign_identity(bad_identity)

    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(BUILD_NATIVE),
            "--allow-dirty",
            f"--sign-identity={bad_identity}",
            "--out",
            str(tmp_path / "out"),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2
    assert "Invalid --sign-identity" in proc.stderr


def test_sign_identity_and_entitlements_cli_and_codesign_args(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bn = _load_module("siftark_build_native_v020_sign_ok", BUILD_NATIVE)
    assert bn.normalize_sign_identity(None) is None
    assert bn.normalize_sign_identity("-") is None
    identity = "Developer ID Application: Example Corp (TEAM999999)"
    assert bn.normalize_sign_identity(f"  {identity}  ") == identity

    target = tmp_path / "Siftark.app"
    ent = tmp_path / "entitlements.plist"
    ent.write_text("<plist/>", encoding="utf-8")

    # Ad-hoc fallback command.
    assert bn.build_codesign_args(target, sign_identity=None) == [
        "codesign",
        "--force",
        "--sign",
        "-",
        "--timestamp=none",
        target,
    ]
    # Hardened runtime Developer ID command (with and without entitlements).
    assert bn.build_codesign_args(target, sign_identity=identity, hardened_runtime=True) == [
        "codesign",
        "--force",
        "--sign",
        identity,
        "--options",
        "runtime",
        "--timestamp",
        target,
    ]
    assert bn.build_codesign_args(
        target, sign_identity=identity, hardened_runtime=True, entitlements=ent
    ) == [
        "codesign",
        "--force",
        "--sign",
        identity,
        "--options",
        "runtime",
        "--timestamp",
        "--entitlements",
        ent,
        target,
    ]
    # Shared library / DMG command omits --options runtime and --entitlements.
    dylib = tmp_path / "libpython3.12.dylib"
    assert bn.build_codesign_args(
        dylib, sign_identity=identity, hardened_runtime=False, entitlements=ent
    ) == [
        "codesign",
        "--force",
        "--sign",
        identity,
        "--timestamp",
        dylib,
    ]

    # --entitlements without non-ad-hoc --sign-identity fails fast.
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(BUILD_NATIVE),
            "--allow-dirty",
            "--entitlements",
            str(ent),
            "--out",
            str(tmp_path / "out"),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2
    assert "--entitlements requires a non-ad-hoc --sign-identity" in proc.stderr

    # Verify inside-out Mach-O signing order for Developer ID bundles.
    bundle = tmp_path / "Fake.app"
    py_bin = bundle / "Contents/Resources/runtime/bin/python3"
    so_file = bundle / "Contents/Resources/runtime/lib/python3.12/site-packages/pkg/mod.so"
    dylib_file = bundle / "Contents/Resources/runtime/lib/libpython3.12.dylib"
    txt_file = bundle / "Contents/Resources/NOTICE"
    for p in (py_bin, so_file, dylib_file, txt_file):
        p.parent.mkdir(parents=True, exist_ok=True)
    macho_64 = b"\xcf\xfa\xed\xfe" + b"\x00" * 12
    py_bin.write_bytes(macho_64)
    so_file.write_bytes(macho_64)
    dylib_file.write_bytes(macho_64)
    txt_file.write_text("notice\n", encoding="utf-8")

    calls: list[tuple[object, ...]] = []
    monkeypatch.setattr(bn, "run", lambda *args, **_kw: calls.append(args))
    bn._sign_bundle(bundle, sign_identity=identity, entitlements=ent)

    # First three calls sign deepest Mach-O files, then the outer .app, then --verify.
    signed_targets = [c[-1] for c in calls[:-1]]
    assert signed_targets[-1] == bundle
    assert set(signed_targets[:-1]) == {py_bin, so_file, dylib_file}
    assert txt_file not in signed_targets
    assert signed_targets.index(so_file) < signed_targets.index(dylib_file)
    for call in calls[:-1]:
        tgt = call[-1]
        if tgt in (so_file, dylib_file):
            assert "--options" not in call and "--entitlements" not in call
            assert "--timestamp" in call
        else:
            assert "--options" in call and "runtime" in call
            assert "--timestamp" in call and "--entitlements" in call
    assert calls[-1] == ("codesign", "--verify", "--deep", "--strict", bundle)


def test_homebrew_cask_template_and_release_workflow_contracts() -> None:
    cask_path = ROOT / "packaging" / "homebrew" / "siftark.rb.template"
    cask_text = cask_path.read_text(encoding="utf-8")
    assert "depends_on arch: :arm64" in cask_text
    assert 'depends_on macos: ">= :sonoma"' in cask_text
    assert 'app "Siftark.app"' in cask_text
    assert 'binary "#{appdir}/Siftark.app/Contents/Resources/bin/siftark"' in cask_text
    zap_section = cask_text.split("zap trash:", 1)[1]
    assert "Siftark Library" not in zap_section
    assert "Siftark Backups" not in zap_section
    assert "config.json" not in zap_section
    assert "secrets" not in zap_section

    ruby_bin = shutil.which("ruby")
    if ruby_bin:
        proc = subprocess.run([ruby_bin, "-c", str(cask_path)], capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr

    release_yml = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    assert "ls dist/Siftark-*-arm64.dmg" not in release_yml
    assert "ls dist/siftark-browser-extension-*.zip" not in release_yml
    assert "dist/Siftark-*/Siftark.app" not in release_yml
    assert "Wave 1 is ad-hoc signed" not in release_yml
    for required in (
        "desktop-native/Cargo.toml",
        "pyproject.toml",
        "browser-extension/manifest.json",
        "scripts/architecture.py --check",
        "scripts/check_oss_hygiene.py",
        "--scan-dir",
        "version --json",
        "capabilities --json",
        "embeddings status",
        "xcrun notarytool submit",
        "xcrun stapler staple",
        "spctl --assess",
    ):
        assert required in release_yml

    ci_yml = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "make clipper-check" in ci_yml
    assert "scripts/check_i18n.py" in ci_yml
