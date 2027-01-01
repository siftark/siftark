"""能力表测试（任务卡 R02-T18）：如实性约束 + 快照锁。

三层：

1. **结构约束**：能力键封闭集、证据 kind 合法、平台键唯一、
   「能力存在 ⇒ 平台至少一条证据」；
2. **如实性约束**（本表的存在意义）：未实现/受风控的平台不得宣称对应能力
   ——douyin 已退役 f2 爬虫与 cookie 登录，采用浏览器扩展按需剪藏（Tier 2）与
   social_bookmark（Tier 3）；xiaohongshu 同口径并剥离 xsec_token；视频号无平台侧获取，
   不得列元数据/平台字幕；youtube 未交付的授权转写/本地播放不得列入
   （R02-S01 只交付元信息+平台字幕+原站观看）；
3. **快照锁**：table_digest() 哈希锁定全表内容——改表必须带证据更新并
   同步本文件的期望哈希，静默漂移（无证据就改能力宣称）直接测试失败。
"""

from __future__ import annotations

from siftark.capabilities import (
    CAP_ARTICLE_FULLTEXT,
    CAP_AUTHORIZED_ASR,
    CAP_LOCAL_PLAY,
    CAP_METADATA,
    CAP_ORIGIN_PLAY,
    CAP_PLATFORM_SUBTITLE,
    CAPABILITY_LABELS,
    EVIDENCE_ORDER,
    INPUT_ROUTES,
    PLATFORM_CAPABILITIES,
    as_rows,
    table_digest,
)


def test_closed_capability_keys() -> None:
    """所有平台声明的能力键都在封闭集内（dataclass 防线之外再验一次）。"""
    for cap in PLATFORM_CAPABILITIES.values():
        assert cap.capabilities <= frozenset(CAPABILITY_LABELS), cap.platform


def test_evidence_kinds_valid_and_present() -> None:
    """每平台至少一条证据；每条证据 kind 合法且 where 非空（防裸宣称）。"""
    assert PLATFORM_CAPABILITIES, "能力表不能为空"
    for cap in PLATFORM_CAPABILITIES.values():
        assert cap.evidence, f"{cap.platform} 无任何证据"
        for ref in cap.evidence:
            assert ref.kind in EVIDENCE_ORDER, (cap.platform, ref)
            assert ref.where.strip(), f"{cap.platform} 证据 {ref.kind} 无出处"


def test_platform_keys_unique() -> None:
    keys = [c.platform for c in PLATFORM_CAPABILITIES.values()]
    assert len(keys) == len(set(keys))
    for key, route in INPUT_ROUTES.items():
        assert route.key == key


def test_capability_implies_evidence() -> None:
    """宣称了任何能力的平台必须有 implemented 级证据（代码存在）。"""
    for cap in PLATFORM_CAPABILITIES.values():
        if cap.capabilities:
            kinds = {e.kind for e in cap.evidence}
            assert "implemented" in kinds, f"{cap.platform} 有能力却无实现证据"


def test_youtube_capabilities_are_honest() -> None:
    """YouTube OSS core: metadata + platform subtitles + origin playback; no local ASR/media."""
    yt = PLATFORM_CAPABILITIES["youtube"]
    assert yt.capabilities == frozenset({CAP_METADATA, CAP_PLATFORM_SUBTITLE, CAP_ORIGIN_PLAY})
    assert CAP_AUTHORIZED_ASR not in yt.capabilities
    assert CAP_LOCAL_PLAY not in yt.capabilities
    assert any("awaiting_deep_read" in text for text in yt.limits)
    assert not yt.login_required


def test_web_full_text_capabilities() -> None:
    web = PLATFORM_CAPABILITIES["web"]
    assert web.capabilities == frozenset({CAP_ARTICLE_FULLTEXT})
    assert not web.login_required


def test_plugin_capabilities_extend_table() -> None:
    from siftark.capabilities import PlatformCapability, all_platform_capabilities
    from siftark.plugins import PlatformPlugin, Plugin, register_plugin

    register_plugin(
        Plugin(
            name="test-cap-plugin",
            platforms=(
                PlatformPlugin(
                    id="demo_vid",
                    label="DemoVid",
                    source_kind="demo_vid",
                    is_video=True,
                    supports_local_asr=True,
                    capability=PlatformCapability(
                        platform="demo_vid",
                        display_name="DemoVid",
                        capabilities=frozenset({CAP_METADATA, CAP_AUTHORIZED_ASR, CAP_LOCAL_PLAY}),
                        login_required=False,
                        login_note="No login required",
                        limits=(),
                        evidence=PLATFORM_CAPABILITIES["youtube"].evidence,
                    ),
                ),
            ),
        )
    )
    merged = all_platform_capabilities()
    assert "demo_vid" in merged
    assert CAP_AUTHORIZED_ASR in merged["demo_vid"].capabilities


def test_vision_pipeline_is_sampling_not_full_frame() -> None:
    """R02-S02 后视觉入库管线已接，但必须如实标注「抽样非逐帧」+授权前提。

    provider 通道有 live 证明；入库管道是离线证明（真实样本待用户在场
    授权后跑 vision-sample）——两件事的证据都不得缺失。
    """
    vision = INPUT_ROUTES["vision_pipeline"]
    assert "抽样" in vision.description
    assert "非逐帧" in vision.description
    assert "vision" in vision.description  # 授权前提
    kinds = {e.kind for e in vision.evidence}
    assert {"implemented", "offline_proof", "live_proof"} <= kinds
    for cap in PLATFORM_CAPABILITIES.values():
        # 不得有任何平台把 OCR/视觉并入自身能力宣称（能力键封闭集也不允许）
        assert "ocr" not in cap.capabilities


def test_as_rows_shape_and_honesty() -> None:
    rows = as_rows()
    assert len(rows) == len(PLATFORM_CAPABILITIES)
    by_platform = {r["platform"]: r for r in rows}
    assert "平台字幕" in by_platform["youtube"]["capabilities"]
    assert "授权转写" not in by_platform["youtube"]["capabilities"]
    assert "文章全文" in by_platform["web"]["capabilities"]
    for row in rows:
        assert row["capabilities"], row["platform"]
        assert row["login"], row["platform"]
        assert row["evidence_levels"], row["platform"]


#: OSS core capability table snapshot digest (youtube + web).
EXPECTED_DIGEST = "f8dff90607c8ecf2"


def test_table_digest_snapshot() -> None:
    assert table_digest() == EXPECTED_DIGEST, (
        "能力表内容漂移：若为有意变更，须带证据更新并在 tests 同步 digest"
    )
