"""ClipService.snapshot 接线单测：catalog/manifest/资料包三态 + 错误路径。

全部离线：tmp 假库根 + 直接 INSERT 最小行（不依赖网络 mock）+
subprocess/which 全 mock + service 层 NetworkGuard 注入假 resolver。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

import pytest

from siftark.jobs import new_ulid
from siftark.objects.writer import CaptureWriter
from siftark.policy import NetworkGuard, Policy
from siftark.service import ClipService, LibraryConfig, UnknownResource
from siftark.snapshot import SnapshotError

LOSSLESS_BYTES = len(b"WEBP-LOSSLESS-BYTES" * 2)
RESIZED_BYTES = len(b"WEBP-RESIZED")


def _today_name() -> str:
    return f"{datetime.now().strftime('%Y-%m-%d')}-snapshot.webp"


@pytest.fixture
def svc(cfg: LibraryConfig, monkeypatch) -> ClipService:
    """service 层 NetworkGuard 注入假 DNS resolver（离线放行公网域名）。"""

    def _factory(policy: Policy) -> NetworkGuard:
        return NetworkGuard(policy, resolver=lambda host: ["93.184.216.34"])

    monkeypatch.setattr("siftark.service.orchestrator.NetworkGuard", _factory)
    return ClipService(cfg)


def _seed_capture(
    cfg: LibraryConfig,
    *,
    with_manifest: bool,
    resolved: str | None = "https://example.com/post",
    submitted: str = "https://example.com/post",
) -> tuple[str, str]:
    """直接 INSERT 最小 resources+captures 行（优先 SQL 造数，零网络 mock）。

    with_manifest=True 时用 CaptureWriter 造一个真实资料包
    （source-text.md + resource 级 manifest + catalog artifacts 行）。
    """
    rid, cid = new_ulid(), new_ulid()
    capture_dir = f"objects/{rid}/captures/{cid}"
    conn: sqlite3.Connection = sqlite3.connect(cfg.catalog_path)
    try:
        conn.execute("BEGIN")
        conn.execute(
            "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type, "
            "title) VALUES (?, 'web', ?, NULL, 'article', '快照测试文章')",
            (rid, "https://example.com/post"),
        )
        conn.execute(
            "INSERT INTO captures (capture_id, resource_id, submitted_url, resolved_page_url, "
            "captured_at, access_state, adapter, adapter_revision, coverage_mode, "
            "coverage_complete, missing, published_at, dir) "
            "VALUES (?, ?, ?, ?, '2026-10-04T00:00:00Z', 'public', 'web', 'test', "
            "'full_text', 1, '[]', NULL, ?)",
            (cid, rid, submitted, resolved, capture_dir),
        )
        if with_manifest:
            writer = CaptureWriter(cfg.library_root, rid, cid)
            record = writer.write_artifact(
                kind="source_text",
                filename="source-text.md",
                data="# 标题\n\n正文段落。",
                mime="text/markdown",
            )
            writer.write_manifest(
                {
                    "schema_version": 1,
                    "resource_id": rid,
                    "capture_id": cid,
                    "submitted_url": submitted,
                    "resolved_page_url": resolved,
                    "canonical_identity": {
                        "platform": "web",
                        "native_id": "https://example.com/post",
                        "part_id": None,
                    },
                    "content_type": "article",
                    "access_state": "public",
                    "captured_at": "2026-10-04T00:00:00Z",
                    "published_at": None,
                    "provenance": {
                        "adapter": "web",
                        "adapter_revision": "test",
                        "method": "direct_http",
                    },
                    "coverage": {"mode": "full_text", "complete": True, "missing": []},
                    "permissions": {"asr": False, "vision": False, "cloud_processing": False},
                    "artifacts": [asdict(record)],
                    "relations": [],
                }
            )
            conn.execute(
                "INSERT INTO artifacts (artifact_id, capture_id, kind, path, mime, bytes, sha256) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    new_ulid(),
                    cid,
                    record.kind,
                    record.path,
                    record.mime,
                    record.bytes,
                    record.sha256,
                ),
            )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()
    return rid, cid


def _fetch_artifact(cfg: LibraryConfig, capture_id: str) -> sqlite3.Row | None:
    conn = sqlite3.connect(cfg.catalog_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(
            "SELECT * FROM artifacts WHERE capture_id=? AND kind='screenshot'", (capture_id,)
        ).fetchone()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 资料包场景（有 manifest）
# ---------------------------------------------------------------------------


def test_snapshot_appends_manifest_and_catalog_row(fake_bins, fake_chrome, svc, cfg):
    rid, cid = _seed_capture(cfg, with_manifest=True)
    result = svc.snapshot(rid, chrome_bin=str(fake_chrome))

    assert result["resource_id"] == rid
    assert result["capture_id"] == cid
    expected_rel = f"captures/{cid}/screenshots/{_today_name()}"
    assert result["path"] == expected_rel  # T6 备忘：captures/<cid>/ 前缀
    assert result["bytes"] == LOSSLESS_BYTES
    assert result["downsampled"] is False

    # 渲染 URL 用 resolved_page_url
    assert fake_bins.chrome_calls[0][-1] == "https://example.com/post"

    # 文件真实落盘（经 CaptureWriter，screenshots/ 子目录）
    webp = cfg.library_root / "objects" / rid / "captures" / cid / "screenshots" / _today_name()
    assert webp.is_file()
    assert webp.read_bytes() == b"WEBP-LOSSLESS-BYTES" * 2

    # catalog artifacts 行
    row = _fetch_artifact(cfg, cid)
    assert row is not None
    assert row["path"] == expected_rel
    assert row["bytes"] == LOSSLESS_BYTES
    assert row["sha256"] == hashlib.sha256(b"WEBP-LOSSLESS-BYTES" * 2).hexdigest()
    assert row["mime"] == "image/webp"

    # resource 级 manifest 已增补 screenshot 项（其余字段读回）
    manifest = json.loads(
        (cfg.library_root / "objects" / rid / "manifest.json").read_text(encoding="utf-8")
    )
    paths = [a["path"] for a in manifest["artifacts"]]
    assert expected_rel in paths
    assert f"captures/{cid}/source-text.md" in paths  # 旧项保留
    assert manifest["capture_id"] == cid


def test_snapshot_render_url_falls_back_to_submitted(fake_bins, fake_chrome, svc, cfg):
    """resolved_page_url 为空 → 用 submitted_url 渲染。"""
    rid, _cid = _seed_capture(cfg, with_manifest=False, resolved=None, submitted="https://example.com/from-submit")
    svc.snapshot(rid, chrome_bin=str(fake_chrome))
    assert fake_bins.chrome_calls[0][-1] == "https://example.com/from-submit"


# ---------------------------------------------------------------------------
# 回填场景（无 manifest）
# ---------------------------------------------------------------------------


def test_snapshot_backfill_registers_catalog_row_only(fake_bins, fake_chrome, svc, cfg):
    rid, cid = _seed_capture(cfg, with_manifest=False)
    result = svc.snapshot(rid, chrome_bin=str(fake_chrome))

    # 只登记 catalog artifacts 行 + 文件落盘，不造资料包（manifest 不存在）
    assert _fetch_artifact(cfg, cid) is not None
    webp = cfg.library_root / "objects" / rid / "captures" / cid / "screenshots" / _today_name()
    assert webp.is_file()
    assert not (cfg.library_root / "objects" / rid / "manifest.json").exists()
    assert result["path"] == f"captures/{cid}/screenshots/{_today_name()}"


# ---------------------------------------------------------------------------
# 降采样（政策驱动，service 层读 policy 的 snapshot 节）
# ---------------------------------------------------------------------------


def test_snapshot_downsample_flag_flows_from_policy(fake_bins, fake_chrome, cfg, monkeypatch):
    def _factory(policy: Policy) -> NetworkGuard:
        return NetworkGuard(policy, resolver=lambda host: ["93.184.216.34"])

    monkeypatch.setattr("siftark.service.orchestrator.NetworkGuard", _factory)
    ClipService(cfg)  # 先初始化库根（写出默认政策）
    policy_path: Path = cfg.policy_path
    data = json.loads(policy_path.read_text(encoding="utf-8"))
    data["snapshot"]["max_lossless_bytes"] = 10  # 假 webp 40 字节必超限
    policy_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    svc1 = ClipService(cfg)  # 重新加载政策（红线 10 字节，允许降采样）

    rid, cid = _seed_capture(cfg, with_manifest=True)
    result = svc1.snapshot(rid, chrome_bin=str(fake_chrome))

    assert result["downsampled"] is True
    assert result["bytes"] == RESIZED_BYTES
    assert any("-resize" in c for c in fake_bins.cwebp_calls)
    # manifest 增补的 screenshot 项与最终字节一致（降采样版）
    manifest = json.loads(
        (cfg.library_root / "objects" / rid / "manifest.json").read_text(encoding="utf-8")
    )
    shot = next(a for a in manifest["artifacts"] if a["kind"] == "screenshot")
    assert shot["bytes"] == RESIZED_BYTES


# ---------------------------------------------------------------------------
# 错误路径
# ---------------------------------------------------------------------------


def test_snapshot_unknown_resource(svc):
    with pytest.raises(UnknownResource):
        svc.snapshot("01H0NOSUCHRESOURCE0000000000")


def test_snapshot_requires_at_least_one_capture(svc, cfg):
    rid = new_ulid()
    conn = sqlite3.connect(cfg.catalog_path)
    try:
        conn.execute(
            "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type) "
            "VALUES (?, 'web', 'https://example.com/only-resource', NULL, 'article')",
            (rid,),
        )
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(ValueError, match="尚无 capture"):
        svc.snapshot(rid)


def test_snapshot_twice_same_day_refuses_overwrite(fake_bins, fake_chrome, svc, cfg):
    """铁律「快照不覆盖」：同日重复 snapshot 由 CaptureWriter 拒绝。"""
    from siftark.objects import ArtifactExistsError

    rid, cid = _seed_capture(cfg, with_manifest=True)
    first = svc.snapshot(rid, chrome_bin=str(fake_chrome))
    with pytest.raises(ArtifactExistsError):
        svc.snapshot(rid, chrome_bin=str(fake_chrome))
    # 首次产物原样保留
    webp = cfg.library_root / "objects" / rid / "captures" / cid / "screenshots" / _today_name()
    assert webp.is_file()
    assert first["bytes"] == LOSSLESS_BYTES


def test_snapshot_internal_target_is_policy_refused(fake_bins, fake_chrome, svc, cfg):
    """闸门拒绝 → 脱敏 SnapshotError(policy_refused)，未起 Chrome。"""
    rid, _cid = _seed_capture(cfg, with_manifest=False, resolved="http://127.0.0.1:8000/inner")
    with pytest.raises(SnapshotError) as exc:
        svc.snapshot(rid, chrome_bin=str(fake_chrome))
    assert exc.value.category == "policy_refused"
    assert fake_bins.calls == []
    assert _fetch_artifact(cfg, _cid) is None  # 无登记
