"""P3-5 service 层 ask 接线测试：默认构造降级策略 / embedder 复用 / 契约。

全离线：显式注入 Fake LLM 时零默认构造；降级路径用「端点配错」的 policy
触发构造期 fail-fast（不联网）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from qa_support import FakeLlm, seed_root_docs

from siftark.catalog import connect as catalog_connect
from siftark.search.embeddings import EMBEDDING_DIM, FakeEmbeddingProvider
from siftark.search.vecindex import index_all
from siftark.service import ClipService, LibraryConfig, init_library

#: 冒烟正文与查询（FTS 主通道命中）
DOC_TEXT = "极地苔原采样五点法：逐株登记并拍照存档。"
QUERY = "苔原采样"


@pytest.fixture
def root(tmp_path: Path) -> Path:
    root = tmp_path / "svcroot"
    seed_root_docs(root, [DOC_TEXT])
    return root


def _service(root: Path, **kwargs) -> ClipService:
    return ClipService(LibraryConfig(library_root=root), **kwargs)


def test_service_ask_with_explicit_llm(root: Path) -> None:
    """显式 Fake LLM → answer 生成；mode 无 llm 后缀（未走默认构造）。"""
    answer = "苔原采样用五点法 [来源1]。"
    service = _service(root)
    outcome = service.ask(QUERY, llm=FakeLlm(answer))
    assert outcome.answer_md == answer
    assert outcome.error_category is None
    assert len(outcome.evidence) == 1
    assert outcome.evidence[0].text == DOC_TEXT
    # ask 走统一出口（R03-T08）：embedder 未注入 → keyword 引擎口径
    # （QUERY 4 汉字 → FTS 通道）；显式 llm：mode 只含检索通道注记，无 llm 后缀
    assert outcome.mode == "fts"


def test_service_ask_empty_question(root: Path) -> None:
    """空问题 ValueError（口径同 search）。"""
    service = _service(root)
    with pytest.raises(ValueError, match="不能为空"):
        service.ask("   ")


def test_service_ask_zero_hit(root: Path) -> None:
    """service 层零命中：answer None + 不联网文案 + llm 未被调用。"""
    llm = FakeLlm("不该被调用")
    outcome = _service(root).ask("紫麒麟凤凰不存在词", llm=llm)
    assert outcome.answer_md is None
    assert outcome.evidence == ()
    assert "本地库无命中" in outcome.next_action
    assert llm.calls == []


def test_service_ask_default_llm_degraded_on_bad_endpoint(root: Path) -> None:
    """默认构造降级：policy 端点配错（非回环）→ LlmError(endpoint_forbidden)
    → 降级证据包模式，mode 注明（不炸问答、不冒充已生成回答）。"""
    cfg = LibraryConfig(library_root=root)
    init_library(cfg)  # 先落默认 policy，再改端点（服务构造前）
    policy = json.loads(cfg.policy_path.read_text(encoding="utf-8"))
    policy["asr"]["endpoint"] = "http://192.168.10.5:8000/v1/audio/transcriptions"
    cfg.policy_path.write_text(json.dumps(policy, ensure_ascii=False), encoding="utf-8")

    service = ClipService(cfg)
    outcome = service.ask(QUERY)  # llm=None → 尝试默认构造 → fail-fast → 降级
    assert outcome.answer_md is None
    assert outcome.error_category is None  # 构造失败是降级不是问答错误
    assert len(outcome.evidence) == 1  # 证据包完整
    # R03-T08 统一出口：embedder 未注入 → keyword 引擎口径 + llm 降级后缀
    assert outcome.mode == "fts; llm=degraded(endpoint_forbidden)"
    assert "未配置 LLM" in outcome.next_action


def test_service_ask_reuses_service_embedder(tmp_path: Path) -> None:
    """service 构造注入的 embedder 被 ask 复用（同 search 语义）：向量索引
    建好后 mode 变 hybrid（Fake provider，零真实模型）。"""
    root = tmp_path / "hybridroot"
    seed_root_docs(root, [DOC_TEXT, "无关段落：咖啡时间。"])
    fake = FakeEmbeddingProvider(dim=EMBEDDING_DIM)
    conn = catalog_connect(root / "catalog.sqlite")
    try:
        index_all(conn, fake)
    finally:
        conn.close()
    service = ClipService(LibraryConfig(library_root=root), embedder=fake)
    outcome = service.ask(QUERY, llm=FakeLlm("答案 [来源1]。"))
    assert outcome.answer_md == "答案 [来源1]。"
    assert outcome.mode is not None and outcome.mode.startswith("hybrid_semantic(")
