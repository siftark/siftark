"""R03-T10 主控接线测试：计费落账 jobs.cost_calls + semantic_review 开关。

接线点（服务层，全离线假 provider）：

- ``service/actions.regenerate_summary``（阶段漏斗 run_due_stages 的单一
  入口）：cost_recorder 把本次运行计费调用累计到 capture 对应 summarize
  job 的 ``jobs.cost_calls``；单批参数 60000（契约 §8 ≤3 次计费）；
  ``semantic_review`` 从 ``policy.llm`` 读（缺省开）。
- ``policy.llm.semantic_review``（新 schema 键，boolean 缺省 true）。
"""

from __future__ import annotations

from pathlib import Path

from smlib import FakeLlmProvider, make_policy, seed_article_resource, valid_article_points

from siftark.policy.schema import POLICY_SCHEMA
from siftark.service.actions import regenerate_summary
from siftark.service.stages import register_stage_jobs

#: make_policy(llm=...) 的最小合法云端块（base_url 只进配置不联网——
#: 假 provider 全离线，构造期 NetworkGuard 只看 allowlist 命中）
_LLM_BLOCK = {
    "provider": "deepseek",
    "base_url": "https://api.deepseek.example",
    "model": "deepseek-flash",
    "key_ref": "deepseek_api_key",
}


def _summarize_job_id(conn, capture_id: str) -> str | None:
    sql = "SELECT job_id FROM jobs WHERE kind='summarize' AND capture_id=? LIMIT 1"
    row = conn.execute(sql, (capture_id,)).fetchone()
    return None if row is None else row["job_id"]


def _cost_calls(conn, job_id: str) -> int:
    sql = "SELECT cost_calls FROM jobs WHERE job_id=?"
    return conn.execute(sql, (job_id,)).fetchone()["cost_calls"]


def _good_provider(seed) -> FakeLlmProvider:
    payload = valid_article_points(seed.doc_ids)
    return FakeLlmProvider([payload, payload])


class TestCostRecorderWiring:
    def test_regenerate_records_cost_on_stage_job(self, tmp_path: Path) -> None:
        seed = seed_article_resource(tmp_path)
        register_stage_jobs(
            seed.conn, seed.resource_id, seed.capture_id, kinds=("summarize",)
        )
        job_id = _summarize_job_id(seed.conn, seed.capture_id)
        assert job_id is not None
        assert _cost_calls(seed.conn, job_id) == 0

        result = regenerate_summary(
            seed.conn,
            library_root=seed.library_root,
            capture_id=seed.capture_id,
            provider=_good_provider(seed),
            policy=seed.policy,
            fresh=True,
        )
        assert result.ok
        # 单批短文折叠提取+整合为 1 次，加上语义复核 = 2 次计费，全部落账
        assert _cost_calls(seed.conn, job_id) == 2

    def test_cost_survives_connection_close(self, tmp_path: Path) -> None:
        """T12 审查 P1-1 回归锁：计费落账必须在连接 close（生产 _session
        形态，close=隐式回滚）后仍可读——recorder 自 commit。"""
        seed = seed_article_resource(tmp_path)
        register_stage_jobs(
            seed.conn, seed.resource_id, seed.capture_id, kinds=("summarize",)
        )
        job_id = _summarize_job_id(seed.conn, seed.capture_id)
        assert job_id is not None
        result = regenerate_summary(
            seed.conn,
            library_root=seed.library_root,
            capture_id=seed.capture_id,
            provider=_good_provider(seed),
            policy=seed.policy,
        )
        assert result.ok
        seed.conn.close()
        from siftark.catalog import connect

        fresh_conn = connect(seed.library_root / "catalog.sqlite")
        try:
            assert _cost_calls(fresh_conn, job_id) == 2, "close 后计费丢失（P1-1 回归）"
        finally:
            fresh_conn.close()

    def test_single_batch_budget_conforms_to_contract(self, tmp_path: Path) -> None:
        """契约 §8 ≤3 次计费/派生：接线后单批（60000）+整合+复核恰 3 次。"""
        seed = seed_article_resource(tmp_path)
        provider = _good_provider(seed)
        result = regenerate_summary(
            seed.conn,
            library_root=seed.library_root,
            capture_id=seed.capture_id,
            provider=provider,
            policy=seed.policy,
        )
        assert result.ok
        assert len(provider.calls) == 2, [s[:40] for s, _ in provider.calls]

    def test_budget_filling_input_stays_single_batch(self, tmp_path: Path) -> None:
        """T12 审查 P1-2 回归锁：占满 60000 预算的输入不得切批（预算口径
        =模型行 [doc:id] 前缀计入，与分批同尺）——50×1190 字符裸文本
        join 后 59549 ≤ 60000，但模型行前缀 +33/块会溢出裸文本口径；
        修复后选块按模型行裁剪 → 恰 1 批生成+整合+复核=3 次调用。
        引文逐字引用前两块真实段文（要点零新增信息——确定性层直过），
        尾部块按预算裁剪属预期（input_coverage 如实记录）。"""
        import json

        paragraphs = tuple(f"预算占满段落{i}，正文内容。" * 59 for i in range(50))
        seed = seed_article_resource(tmp_path, paragraphs=paragraphs)
        payload = json.dumps(
            {
                "one_line": "正文内容如段落所示。",
                "points": [
                    {"point": "段落陈述正文内容。", "doc_id": seed.doc_ids[0],
                     "quote": "预算占满段落0，正文内容。"},
                    {"point": "首段重复正文内容。", "doc_id": seed.doc_ids[1],
                     "quote": "预算占满段落1，正文内容。"},
                ],
            },
            ensure_ascii=False,
        )
        provider = FakeLlmProvider([payload, payload])
        result = regenerate_summary(
            seed.conn,
            library_root=seed.library_root,
            capture_id=seed.capture_id,
            provider=provider,
            policy=seed.policy,
        )
        assert result.ok
        assert len(provider.calls) == 3, (
            f"占满预算输入应单批（3 次调用），实际 {len(provider.calls)} 次"
        )
        assert len(provider.review_calls) == 1


class TestSemanticReviewSwitch:
    def test_disabled_skips_review_call(self, tmp_path: Path) -> None:
        seed = seed_article_resource(
            tmp_path, policy=make_policy(llm={**_LLM_BLOCK, "semantic_review": False})
        )
        provider = _good_provider(seed)
        result = regenerate_summary(
            seed.conn,
            library_root=seed.library_root,
            capture_id=seed.capture_id,
            provider=provider,
            policy=seed.policy,
        )
        assert result.ok
        assert provider.review_calls == [], "关闭复核后不得有复核调用"
        assert len(provider.calls) == 1  # 单批短文提取已完整，跳过整合且无复核

    def test_default_on_runs_review(self, tmp_path: Path) -> None:
        seed = seed_article_resource(tmp_path, policy=make_policy(llm=dict(_LLM_BLOCK)))
        provider = _good_provider(seed)
        result = regenerate_summary(
            seed.conn,
            library_root=seed.library_root,
            capture_id=seed.capture_id,
            provider=provider,
            policy=seed.policy,
        )
        assert result.ok
        assert len(provider.review_calls) == 1

    def test_policy_schema_accepts_new_key(self) -> None:
        """policy.llm.semantic_review 进 schema（可选 boolean，缺省 true）。"""
        llm_props = POLICY_SCHEMA["properties"]["llm"]
        assert llm_props["properties"]["semantic_review"] == {"type": "boolean"}
        assert "semantic_review" not in llm_props["required"]
        from siftark.policy.engine import LlmConfig

        cfg = LlmConfig(
            provider="deepseek",
            base_url="https://api.deepseek.example",
            model="deepseek-flash",
            key_ref="deepseek_api_key",
        )
        assert cfg.semantic_review is True  # 旧 policy 字面（无该键）不受影响
