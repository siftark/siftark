"""service/actions 三动作之 regenerate_summary（R02-T08；全离线假 provider）。

R01-11 验收锚点：失败摘要 fresh 增加 fake provider 调用次数、正常复用
不增加；noop 零 LLM 调用；自动重采样预算（未配置=只能显式）。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from smlib import (
    FakeLlmProvider,
    seed_article_resource,
    valid_article_points,
)

from siftark.service.actions import (
    AUTO_REGENERATE_BUDGET,
    ActionStatus,
    auto_regenerate_budget,
    regenerate_summary,
)


def run(seed, provider, *, fresh: bool = False, auto: bool = False, policy=None):
    return regenerate_summary(
        seed.conn,
        library_root=seed.library_root,
        capture_id=seed.capture_id,
        provider=provider,
        policy=policy if policy is not None else seed.policy,
        fresh=fresh,
        auto=auto,
    )


def good_provider(seed) -> FakeLlmProvider:
    payload = valid_article_points(seed.doc_ids)
    return FakeLlmProvider([payload, payload])


class TestRegenerateBasics:
    def test_unknown_capture(self, tmp_path: Path) -> None:
        seed = seed_article_resource(tmp_path)
        result = run(seed, good_provider(seed))
        assert result.ok  # 先成功一次（本次主对象是下面的 unknown）
        result = regenerate_summary(
            seed.conn,
            library_root=seed.library_root,
            capture_id="01NOPE000000000000000000A",
            provider=FakeLlmProvider([]),
        )
        assert not result.ok
        assert result.action_status is ActionStatus.UNKNOWN_CAPTURE
        assert result.resource_id is None

    def test_first_generate_then_noop_zero_llm_calls(self, tmp_path: Path) -> None:
        """无摘要 → 生成（2 次调用）；有效摘要存在且 fresh=False → noop 零调用。"""
        seed = seed_article_resource(tmp_path)
        first = run(seed, good_provider(seed))
        assert first.action_status is ActionStatus.ACCEPTED
        assert first.summary_outcome is not None and first.summary_outcome.ok
        assert first.capture_id == seed.capture_id
        assert first.resource_id == seed.resource_id

        sentinel = FakeLlmProvider([])  # 任何调用即 AssertionError
        second = run(seed, sentinel)
        assert second.action_status is ActionStatus.NOOP
        assert second.ok  # noop 是幂等成功
        assert sentinel.calls == []  # 零 LLM 调用（正常复用不增加）
        assert "零 LLM 调用" in second.message

    def test_envelope_to_json_contract(self, tmp_path: Path) -> None:
        seed = seed_article_resource(tmp_path)
        run(seed, good_provider(seed))  # 先生成有效摘要
        result = run(seed, FakeLlmProvider([]))  # 再触发 → noop 哨兵
        payload = result.to_json()
        assert set(payload) <= {
            "ok",
            "action_status",
            "next_action",
            "message",
            "resource_id",
            "capture_id",
            "job_id",
            "job_state",
            "error_category",
        }
        assert "summary_outcome" not in payload  # 内部字段不外发
        assert payload["action_status"] == "noop"

    def test_no_transcript_reported_honestly(self, tmp_path: Path) -> None:
        seed = seed_article_resource(tmp_path)
        seed.conn.execute("DELETE FROM documents WHERE capture_id = ?", (seed.capture_id,))
        seed.conn.commit()
        provider = FakeLlmProvider([])
        result = run(seed, provider)
        assert result.action_status is ActionStatus.ACCEPTED  # 动作受理
        assert provider.calls == []  # 没碰 LLM
        assert result.summary_outcome is not None
        assert result.summary_outcome.error_category == "no_transcript"
        assert "转写" in result.next_action


class TestFreshGeneration:
    def test_failed_summary_fresh_increases_llm_calls(self, tmp_path: Path) -> None:
        """R01-11 核心：失败摘要（citation_failed 作废、无 artifact）重跑——
        fresh=True 重新调 LLM（调用次数增加）并恢复成功。"""
        seed = seed_article_resource(tmp_path)
        # 第一次：不可解析输出 → citation_failed 作废，无 artifact
        bad = FakeLlmProvider(["这不是结构化输出", "仍然不是"])
        failed = run(seed, bad)
        assert failed.action_status is ActionStatus.ACCEPTED
        assert failed.summary_outcome is not None
        assert failed.summary_outcome.ok is False
        assert failed.summary_outcome.error_category == "citation_failed"
        assert len(bad.calls) == 2
        row = seed.conn.execute(
            "SELECT COUNT(*) AS n FROM artifacts WHERE capture_id = ? AND kind = 'summary'",
            (seed.capture_id,),
        ).fetchone()
        assert row["n"] == 0  # 失败不落正式文件

        # fresh=True：代际绕过 → 真实的第二次生成（+2 次调用）→ 成功
        good = good_provider(seed)
        recovered = run(seed, good, fresh=True)
        assert recovered.action_status is ActionStatus.ACCEPTED
        assert recovered.summary_outcome is not None and recovered.summary_outcome.ok
        assert len(good.calls) == 3  # 失败摘要 fresh 增加 provider 调用次数（含语义复核）

        # 成功后：fresh=False → noop（正常复用不增加）
        sentinel = FakeLlmProvider([])
        assert run(seed, sentinel).action_status is ActionStatus.NOOP
        assert sentinel.calls == []

    def test_plain_rerun_after_failure_also_regenerates(self, tmp_path: Path) -> None:
        """T09 语义回归：失败条目不作有效缓存复用——fresh=False 的显式
        重跑同样重新生成（不 fresh 也不拿失败输出凑数）。"""
        seed = seed_article_resource(tmp_path)
        run(seed, FakeLlmProvider(["坏的", "坏的"]))  # 失败一次
        good = good_provider(seed)
        result = run(seed, good)  # fresh=False
        assert result.summary_outcome is not None and result.summary_outcome.ok
        assert len(good.calls) == 3  # 提取+整合+复核（R03-T10）

    def test_fresh_on_valid_summary_bypasses_once(self, tmp_path: Path) -> None:
        """有效摘要 + fresh=True：受控代际绕过一次（+2 调用）；随后
        fresh=False 回到 noop（代际不污染标准缓存/有效复用）。"""
        seed = seed_article_resource(tmp_path)
        run(seed, good_provider(seed))
        again = good_provider(seed)
        result = run(seed, again, fresh=True)
        assert result.summary_outcome is not None and result.summary_outcome.ok
        assert len(again.calls) == 3  # 绕过生效（提取+整合+复核）
        sentinel = FakeLlmProvider([])
        assert run(seed, sentinel).action_status is ActionStatus.NOOP
        assert sentinel.calls == []


class TestAutoBudget:
    def test_auto_rejected_without_budget(self, tmp_path: Path) -> None:
        """未配置预算（默认 0）：auto 路径 rejected，只能显式触发。"""
        seed = seed_article_resource(tmp_path)
        assert AUTO_REGENERATE_BUDGET == 0
        assert auto_regenerate_budget(seed.policy) == 0
        result = run(seed, FakeLlmProvider([]), auto=True)
        assert result.action_status is ActionStatus.REJECTED
        assert "只能显式" in result.message

    def test_auto_budget_consumed_and_exhausted(self, tmp_path: Path) -> None:
        """预算 1：第一次 auto 受理（记账），第二次 rejected（1/1 耗尽）。"""
        seed = seed_article_resource(tmp_path)
        policy = SimpleNamespace(auto_regenerate_budget=1)
        first = run(seed, FakeLlmProvider(["坏的", "坏的"]), auto=True, policy=policy)
        assert first.action_status is ActionStatus.ACCEPTED
        assert first.summary_outcome is not None
        assert first.summary_outcome.ok is False  # 失败如实（预算照样消耗）
        second = run(seed, good_provider(seed), auto=True, policy=policy)
        assert second.action_status is ActionStatus.REJECTED
        assert "耗尽" in second.message
        assert "1/1" in second.message

    def test_auto_noop_when_valid_summary_exists(self, tmp_path: Path) -> None:
        """有效摘要已存在：auto 路径 noop（零成本），不消耗预算。"""
        seed = seed_article_resource(tmp_path)
        run(seed, good_provider(seed))
        policy = SimpleNamespace(auto_regenerate_budget=1)
        result = run(seed, FakeLlmProvider([]), auto=True, policy=policy)
        assert result.action_status is ActionStatus.NOOP

    def test_fresh_and_auto_mutually_exclusive(self, tmp_path: Path) -> None:
        seed = seed_article_resource(tmp_path)
        with pytest.raises(ValueError, match="互斥"):
            run(seed, good_provider(seed), fresh=True, auto=True)
