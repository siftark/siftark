"""Regression tests for AI-BUG-09 per-source Q&A evidence validation."""

from __future__ import annotations

from siftark.summarize.evidence import answer_evidence_failures


def test_cross_source_number_swap_rejected():
    sources = ["System Alpha latency is 12ms.", "System Beta latency is 45ms."]
    swapped = "报告一称延迟是 45ms [来源1]，报告二称延迟是 12ms [来源2]。"
    failures = answer_evidence_failures(swapped, sources)
    assert failures
    assert any("[来源1]" in f for f in failures)
    assert any("[来源2]" in f for f in failures)

    accurate = "报告一称延迟是 12ms [来源1]，报告二称延迟是 45ms [来源2]。"
    assert answer_evidence_failures(accurate, sources) == ()


def test_negation_flip_rejected():
    sources = ["System Alpha latency is 12ms."]
    flipped = "System Alpha 的延迟不是 12ms [来源1]。"
    failures = answer_evidence_failures(flipped, sources)
    assert failures
    assert any("negation" in f for f in failures)

    ok = "System Alpha 的延迟是 12ms [来源1]。"
    assert answer_evidence_failures(ok, sources) == ()
