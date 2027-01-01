"""Offline precision acceptance test suite (zero network, zero real models)."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from pathlib import Path

import pytest

from siftark.catalog import init_db
from siftark.qa.acceptance import (
    ACCEPTANCE_CASES,
    ACCEPTANCE_PRECISION,
    FIXTURE_TS3_START_MS,
    AcceptanceCase,
    build_acceptance_fixture,
    precision_words,
    run_acceptance,
)
from siftark.search.embeddings import EMBEDDING_DIM, EmbeddingCaps
from siftark.search.hybrid import classify_query
from siftark.search.vecindex import index_all


class RiggedSynonymEmbedder:
    """Deterministic fake embedder aligning the two synonym/cross-segment test pairs."""

    def __init__(self, dim: int = EMBEDDING_DIM) -> None:
        self._dim = dim

    def caps(self) -> EmbeddingCaps:
        return EmbeddingCaps(
            provider_name="rigged-test", model_name="rigged-synonym-v1", dim=self._dim
        )

    def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        return [self._vec(t) for t in texts]

    def _vec(self, text: str) -> list[float]:
        if "怎么重构" in text or "该如何重构" in text:
            idx = self._dim - 2
        elif "第一天" in text:
            idx = self._dim - 1
        else:
            digest = hashlib.sha256(text.encode("utf-8")).digest()
            idx = 100 + int.from_bytes(digest[:4], "big") % (self._dim - 103)
        vec = [0.0] * self._dim
        vec[idx] = 1.0
        return vec


@pytest.fixture
def lib(tmp_path: Path):
    conn = init_db(tmp_path / "catalog.sqlite")
    fixture = build_acceptance_fixture(conn)
    yield conn, fixture
    conn.close()


def _by_id(report):
    return {r.case.case_id: r for r in report.results}


def _assert_precision(result, case_id: str) -> None:
    for word in ACCEPTANCE_PRECISION[case_id]:
        assert word in result.top_snippet, (case_id, word, result.top_snippet)


def test_ten_cases_pass_with_precision(lib) -> None:
    conn, fixture = lib
    provider = RiggedSynonymEmbedder()
    assert index_all(conn, provider) >= 6
    report = run_acceptance(conn, embedder=provider)

    assert len(report.results) == len(ACCEPTANCE_CASES) == 10
    by_id = _by_id(report)
    for result in report.results:
        assert result.verdict == "pass", (result.case.case_id, result.top_snippet)
        _assert_precision(result, result.case.case_id)
    assert (report.passed_n, report.partial_n, report.failed_n) == (10, 0, 0)

    # 2-char CJK query falls back to LIKE channel
    assert by_id["Q-02"].top_channel == "like"
    # Body-only alphanumeric term hits a document body span (not title metadata)
    assert by_id["Q-03"].top_doc_id is not None
    # Late video segment matches transcript resource at >= 1700s
    r8 = by_id["Q-08"]
    assert r8.top_resource_id == fixture.transcript_resource
    assert r8.top_coverage == "local_transcript"
    assert r8.top_start_ms == FIXTURE_TS3_START_MS >= 1_700_000
    # Synonym and cross-segment queries recall through the vector channel
    assert by_id["Q-09"].top_channel == "vector"
    assert by_id["Q-10"].top_channel == "vector"
    assert by_id["Q-10"].top_resource_id == fixture.transcript_resource


def test_keyword_only_baseline(lib) -> None:
    conn, _fixture = lib
    report = run_acceptance(conn)
    by_id = _by_id(report)
    keyword_cases = [f"Q-0{i}" for i in range(1, 9)]
    for case_id in keyword_cases:
        assert by_id[case_id].verdict == "pass", case_id
        _assert_precision(by_id[case_id], case_id)
    assert by_id["Q-09"].verdict == "fail"
    assert by_id["Q-10"].verdict == "partial"
    assert (report.passed_n, report.partial_n, report.failed_n) == (8, 1, 1)


def test_query_classification() -> None:
    assert classify_query("v3.46.1") == "precise"
    assert classify_query("2026-05-21") == "precise"
    assert classify_query("FTS5") == "precise"
    assert classify_query("Vec0") == "precise"
    assert classify_query("索引") == "semantic"
    assert classify_query("本地知识库怎么重构") == "semantic"
    assert classify_query("学术界 普及") == "semantic"


def test_miss_ok_reverse_judgement(lib) -> None:
    conn, _fixture = lib
    no_hit = AcceptanceCase(
        case_id="Q-T1",
        category="临时",
        query="绝不收录的自造墨云雀铃木词",
        expect_hint="应无命中",
        expect_kind="miss_ok",
    )
    accidental_hit = AcceptanceCase(
        case_id="Q-T2",
        category="临时",
        query="索引",
        expect_hint="不该命中却命中 -> fail",
        expect_kind="miss_ok",
    )
    report = run_acceptance(conn, cases=(no_hit, accidental_hit))
    assert [r.verdict for r in report.results] == ["miss_ok", "fail"]
    assert (report.passed_n, report.partial_n, report.failed_n) == (1, 0, 1)


def test_judge_fn_injection(lib) -> None:
    conn, _fixture = lib
    provider = RiggedSynonymEmbedder()
    index_all(conn, provider)

    calls: list[str] = []

    def judge(case, hits):  # noqa: ANN001
        calls.append(case.case_id)
        if case.case_id == "Q-09":
            return "partial"
        return None

    report = run_acceptance(conn, embedder=provider, judge_fn=judge)
    assert len(calls) == 10
    by_id = _by_id(report)
    assert by_id["Q-09"].verdict == "partial"
    assert by_id["Q-01"].verdict == "pass"
    assert (report.passed_n, report.partial_n, report.failed_n) == (9, 1, 0)

    def bogus(case, hits):  # noqa: ANN001
        return "great"

    with pytest.raises(ValueError, match="非法判定值"):
        run_acceptance(conn, embedder=provider, judge_fn=bogus)


def test_precision_table_matches_cases() -> None:
    case_ids = {case.case_id for case in ACCEPTANCE_CASES}
    assert set(ACCEPTANCE_PRECISION) == case_ids
    assert precision_words("Q-08") == {"学术界"}
    assert all(case.expect_kind in ("hit", "miss_ok", "partial") for case in ACCEPTANCE_CASES)
    partial = [c.case_id for c in ACCEPTANCE_CASES if c.expect_kind == "partial"]
    assert partial == ["Q-10"]
