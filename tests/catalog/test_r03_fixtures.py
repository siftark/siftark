"""R03 固定验收集完整性（T01 冻结）：哈希逐字校验 + 结构可解析。

冻结文件被无意改动（编辑器/格式化/重采集）必须在此处失败——改冻结件
须经主控并在 verification-log 记录原因（执行包 §8.2）。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "r03"
GOAT = FIXTURES / "goat"

#: 冻结文件 → sha256（T01 冻结时点；主控变更后在此更新并记 verification-log）
FROZEN_SHA256: dict[str, str] = {
    "goat/http-source.html": "0a0086b938026d9f3cecb9feaa6d2077bd26c06d80e1fed3200048402f1c3b0a",
    "goat/views/initial.json": "7794376e8c2df1c6dd39e082fdb901bb34bd57354d709ae36f1c024eeee53893",
    "goat/views/compare.json": "1c04dbb93af08ca9aa71e5c0027e2cf75b8638beb734e4ce97b4d23bc7e15082",
    "goat/views/opencode.json": "3576af490fd9ae965ea0ea856b58b29b68f3d85c2805105f4e87ef14b1f91275",
    "goat/dom-initial.html": "e4dd35935271b722858dbeecad6cd7813ded79f698af3c772fc76ee39b57545e",
    "goat/dom-compare.html": "4c31b58d19c5192976fea94da5f41163858a6346a6b64b27ebd01a3861f26327",
    "goat/baselines/http-extracted-pre-r03.md": (
        "5b55bf78d60023ad50b48013193f3d93a858c111be6284e71d425d4a63b22d7c"
    ),
    "goat/baselines/dom-initial-extracted-pre-r03.md": (
        "d4f75ee49c5b6d01b282d8275db7532fcef928380843724594bedf709d6ffaa2"
    ),
}


@pytest.mark.parametrize("rel", sorted(FROZEN_SHA256))
def test_frozen_fixture_hash(rel: str) -> None:
    data = (FIXTURES / rel).read_bytes()
    assert hashlib.sha256(data).hexdigest() == FROZEN_SHA256[rel], (
        f"冻结文件被改动: {rel}（改冻结件须经主控并记录 verification-log）"
    )


def test_goat_manifest_matches_frozen_hashes() -> None:
    manifest = json.loads((GOAT / "manifest.json").read_text(encoding="utf-8"))
    for rel, meta in manifest["frozen_files"].items():
        assert FROZEN_SHA256[f"goat/{rel}"] == meta["sha256"]


def test_goat_views_cover_three_content_pages() -> None:
    manifest = json.loads((GOAT / "manifest.json").read_text(encoding="utf-8"))
    assert sorted(manifest["page"]["content_views"]) == ["compare", "initial", "opencode"]
    for view in manifest["page"]["content_views"]:
        doc = json.loads((GOAT / "views" / f"{view}.json").read_text(encoding="utf-8"))
        assert doc["url"].startswith("https://goat.226556.xyz/")
        assert "tables" in doc
        # manifest 的可见表矩阵与视图 JSON 的 visible 表逐一对齐（结构性事实）
        visible_ids = [t.get("id", "") for t in doc["tables"] if t.get("visible")]
        manifest_ids = [t["id"] for t in manifest["view_visible_tables"][view]]
        assert visible_ids == manifest_ids, view


def test_goat_view_term_counts_match_frozen_bodytext() -> None:
    """词级断言基础：manifest 术语计数与冻结 bodyText 实际计数一致。"""
    manifest = json.loads((GOAT / "manifest.json").read_text(encoding="utf-8"))
    for view, terms in manifest["view_term_counts"].items():
        body = json.loads((GOAT / "views" / f"{view}.json").read_text(encoding="utf-8"))["bodyText"]
        for term, count in terms.items():
            assert body.count(term) == count, f"{view}/{term}"


def test_acceptance_matrix_covers_v01_to_v32() -> None:
    matrix = json.loads((FIXTURES / "acceptance-matrix.json").read_text(encoding="utf-8"))
    keys = sorted(matrix["matrix"])
    assert keys == [f"V{i:02d}" for i in range(1, 33)]
    for vid, spec in matrix["matrix"].items():
        assert {"fixture", "assert", "card"} <= set(spec), vid
    # 反例基线保留（不覆盖原错误结果）
    assert matrix["frozen_bug_baselines"]["hash_routes"]["same_identity"] is True


def test_fidelity_cases_carry_frozen_bug_result() -> None:
    cases = json.loads((FIXTURES / "fidelity-cases.json").read_text(encoding="utf-8"))
    by_name = {c["name"]: c for c in cases["cases"]}
    assert by_name["comparison_direction_reversal"]["frozen_bug_result"]["point_retained"] is True
    assert by_name["faithful_paraphrase_control"]["kind"] == "must_pass"


def test_malicious_samples_are_data_only_shape() -> None:
    samples = json.loads(
        (FIXTURES / "malicious-content-samples.json").read_text(encoding="utf-8")
    )
    assert len(samples["samples"]) >= 5
    for s in samples["samples"]:
        assert s["forbidden"], s["name"]
        # 样本文本只是字符串载荷，测试构造时不得 eval/执行
        assert isinstance(s["text"], str)
