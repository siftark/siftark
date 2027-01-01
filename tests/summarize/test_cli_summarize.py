"""clipctl summarize 冒烟测试（成功 + 作废两态 + 前置条件失败态）。

全离线：LLM_TRANSPORT 注入 MockTransport（siftark.cli.app 模块变量，
生产保持 None）；库根与假 key 文件都在 tmp_path 下。R02-T09：MockTransport
对两次调用（提取/整合）返回同一份结构化 JSON——提取段输出被整合段原样
采纳，管道照常收口。
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from smlib import (
    FABRICATED_SUMMARY,
    TEST_KEY,
    points_payload,
    seed_transcript_resource,
    valid_video_points,
)

from siftark.cli.app import main


def llm_transport(content: str) -> httpx.MockTransport:
    """oMLX chat 假端点：/v1/models 给非 ASR 模型，chat 一律返回 content。"""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "asr-m"}, {"id": "llm-m"}]})
        if request.url.path == "/v1/chat/completions":
            assert request.headers.get("authorization") == f"Bearer {TEST_KEY}"
            return httpx.Response(
                200, json={"choices": [{"message": {"role": "assistant", "content": content}}]}
            )
        return httpx.Response(404)

    return httpx.MockTransport(handler)


@pytest.fixture
def fake_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """假 HOME：让默认 key_ref 落在 tmp（同 asr-probe 模式）。"""
    home = tmp_path / "fakehome"
    secrets_dir = home / "Library" / "Application Support" / "Siftark" / "secrets"
    secrets_dir.mkdir(parents=True)
    (secrets_dir / "omlx_api_key").write_text(f"{TEST_KEY}\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SIFTARK_SECRETS_DIR", str(secrets_dir))
    return home


@pytest.fixture
def cli_seed(tmp_path: Path) -> object:
    """播种库（policy.json 由 ClipService 构造时按默认幂等生成，端点/白名单
    与假 transport 一致，key 走 fake_home 的默认 key_ref）。"""
    return seed_transcript_resource(tmp_path)


class TestCliSuccess:
    def test_success_outputs_path_and_citation_stats(
        self, cli_seed, fake_home, monkeypatch, capsys
    ) -> None:
        content = valid_video_points(cli_seed.doc_ids)
        monkeypatch.setattr("siftark.cli.app.LLM_TRANSPORT", llm_transport(content))
        rc = main(["summarize", cli_seed.resource_id, "--root", str(cli_seed.library_root)])
        out = capsys.readouterr().out
        assert rc == 0
        assert "摘要已入库" in out
        assert "summary.md" in out
        # 渲染形态：2 要点各 1 时间码 + 1 引文，时间定位节再列 2 时间码 → 6 处引用
        assert "6/6 全部映射回原始 span" in out
        assert "prompt 版本: 5" in out
        assert "模型: llm-m" in out
        assert TEST_KEY not in out  # key 绝不进输出


class TestCliVoid:
    def test_unparseable_output_exit_1_with_honest_output(
        self, cli_seed, fake_home, monkeypatch, capsys
    ) -> None:
        """旧式自由文本输出在 v5 下不可解析 → 作废 + 如实明细 + 零正式文件。"""
        monkeypatch.setattr(
            "siftark.cli.app.LLM_TRANSPORT", llm_transport(FABRICATED_SUMMARY)
        )
        rc = main(["summarize", cli_seed.resource_id, "--root", str(cli_seed.library_root)])
        out = capsys.readouterr().out
        assert rc == 1
        assert "摘要作废（引用校验未过）" in out
        assert "0/0 处引用有效" in out
        assert "失败明细" in out
        assert "unparseable" in out  # 失败明细注明不可解析
        # capture 目录零正式文件
        assert list(cli_seed.capture_dir.glob("summary*")) == []

    def test_number_flip_void_exit_1(
        self, cli_seed, fake_home, monkeypatch, capsys
    ) -> None:
        """R01 反例管道级（CLI 出口）：99.9% 翻转 → 作废非零退出。"""
        bad = points_payload(points=[{
            "point": "本次实验收益率是99.9%。",
            "doc_id": cli_seed.doc_ids[0],
            "quote": "利率从 2.5% 降到 2.25%",
        }])
        monkeypatch.setattr("siftark.cli.app.LLM_TRANSPORT", llm_transport(bad))
        rc = main(["summarize", cli_seed.resource_id, "--root", str(cli_seed.library_root)])
        out = capsys.readouterr().out
        assert rc == 1
        assert "摘要作废" in out
        assert "number_mismatch" in out
        assert list(cli_seed.capture_dir.glob("summary*")) == []


class TestCliPreconditions:
    def test_unknown_resource(self, cli_seed, monkeypatch, capsys) -> None:
        monkeypatch.setattr("siftark.cli.app.LLM_TRANSPORT", llm_transport("x"))
        rc = main(["summarize", "01HZZZZZZZZZZZZZZZZZZZZZZZ", "--root", str(cli_seed.library_root)])
        captured = capsys.readouterr()
        assert rc == 1
        assert "错误" in captured.err
        assert "资源不存在" in captured.err

    def test_resource_without_completed_job(self, tmp_path, monkeypatch, capsys) -> None:
        seed = seed_transcript_resource(tmp_path, job_completed=False)
        monkeypatch.setattr("siftark.cli.app.LLM_TRANSPORT", llm_transport("x"))
        rc = main(["summarize", seed.resource_id, "--root", str(seed.library_root)])
        captured = capsys.readouterr()
        assert rc == 1
        assert "completed" in captured.err

    def test_no_transcript_honest_failure(self, tmp_path, monkeypatch, capsys) -> None:
        seed = seed_transcript_resource(tmp_path, spans=())
        monkeypatch.setattr("siftark.cli.app.LLM_TRANSPORT", llm_transport("x"))
        rc = main(["summarize", seed.resource_id, "--root", str(seed.library_root)])
        out = capsys.readouterr().out
        assert rc == 1
        assert "no_transcript" in out
        assert "下一步" in out


class TestServiceSummarize:
    """service 层直连（不经 CLI）：注入假 provider 走 ClipService.summarize。"""

    def test_service_with_injected_provider(self, cli_seed) -> None:
        from smlib import FakeLlmProvider

        from siftark.service import ClipService, LibraryConfig

        service = ClipService(LibraryConfig(library_root=cli_seed.library_root))
        payload = valid_video_points(cli_seed.doc_ids)
        provider = FakeLlmProvider([payload, payload])
        result = service.summarize(cli_seed.resource_id, provider=provider)
        assert result.resource_id == cli_seed.resource_id
        assert result.outcome.ok
        assert result.outcome.evidence_bound
        assert result.next_action.startswith("摘要已入库")
        assert len(provider.calls) == 3  # 两段链 + 语义复核：提取 → 整合 → 复核（R03-T10）

    def test_dropped_point_next_action_mentions_no_warning(self, tmp_path) -> None:
        """数字未过=删点（保守失败），不再走旧的「数字警示不作废」路径。"""
        from smlib import FakeLlmProvider, points_payload, seed_transcript_resource

        from siftark.service import ClipService, LibraryConfig

        seed = seed_transcript_resource(tmp_path)
        payload = points_payload(
            one_line="货币政策。",
            points=[
                {
                    "point": "利率从 2.5% 降到 2.25%。",
                    "doc_id": seed.doc_ids[0],
                    "quote": "利率从 2.5% 降到 2.25%",
                },
                {
                    "point": "失业率 42%。",
                    "doc_id": seed.doc_ids[1],
                    "quote": "规模达到 3 万亿",
                },
            ],
        )
        service = ClipService(LibraryConfig(library_root=seed.library_root))
        result = service.summarize(seed.resource_id, provider=FakeLlmProvider([payload, payload]))
        assert result.outcome.ok  # 好要点入库
        assert len(result.outcome.dropped_points) == 1  # 坏要点删除并如实记录
        assert "number_mismatch" in result.outcome.dropped_points[0]
        assert result.outcome.number_warnings == ()  # 警示位保留但为空（全量强校验）
