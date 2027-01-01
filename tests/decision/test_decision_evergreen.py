"""R12 决策模型接入点测试（D6 摘要预筛）。

离线场景：
- enabled=False（缺省）：与未启用代码路径一致
- enabled=True + 模型缺席（连接拒绝）：自动回退为不跳过（fail-closed）
- enabled=True + 满分跳过（stub）→ 正确过滤"低价值"段
- enabled=True + 无把握（低置信）→ 不跳过
- enabled=True + 极低 P(true) + 高置信 → 跳过该段
- decision log：文件落盘但**不含原文**（脱敏纪律验证）

policy 路径测试避免依赖真实模型——所有 server 都走 in-process stub，
用真实 socket + threading + http.server 简洁应答。
"""

from __future__ import annotations

import json
import pathlib
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from siftark.policy.default import DEFAULT_POLICY_DICT
from siftark.policy.engine import load_policy
from siftark.summarize.citations import SpanRef
from siftark.summarize.pipeline import _prescreen_spans_with_local_decision

HERE = pathlib.Path(__file__).parent


def _span(doc_id: str, text: str, ord_: int = 0) -> SpanRef:
    return SpanRef(
        doc_id=doc_id, text=text, start_ms=ord_ * 1000, end_ms=(ord_ + 1) * 1000, ord=ord_
    )


class _StubHandler(BaseHTTPRequestHandler):
    """POST /v1/systemone 收 questions，按 state 内容返回预订的 noul 应答。"""

    # class attribute to control per-test behavior
    responses: dict[str, dict] = {}

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("content-length", "0"))
        body = self.rfile.read(length).decode("utf-8")
        data = json.loads(body)
        state = data.get("state", "")
        questions = data.get("questions", {})
        answers: dict = {}
        for qid, _q in questions.items():
            # 根据 state 的关键词路由：投资人→低分；技术→高分；无信息→很低分
            if self._state_is_empty(state):
                answers[qid] = {"type": "noul", "noul": 0.05}
            elif self._state_is_tech(state):
                answers[qid] = {"type": "noul", "noul": 0.85}
            else:
                answers[qid] = {"type": "noul", "noul": 0.40}
        payload = {"answers": answers}
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(payload).encode("utf-8"))

    def log_message(self, format, *args):  # noqa: A002
        pass  # silent

    @staticmethod
    def _state_is_empty(state: str) -> bool:
        empty_markers = ("嗯", "呃", "反正", "哈哈", "这样吧", "继续下", "先这样")
        return any(m in state for m in empty_markers) or len(state.strip()) < 5

    @staticmethod
    def _state_is_tech(state: str) -> bool:
        tech_markers = ("安装", "步骤", "参数", "API", "设计", "幂等", "跳", "使用", "技巧")
        return any(m in state for m in tech_markers)


@pytest.fixture
def stub_server():
    srv = HTTPServer(("127.0.0.1", 0), _StubHandler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    yield f"http://127.0.0.1:{port}"
    srv.shutdown()
    th.join(timeout=2)


def _write_policy(tmp_path: pathlib.Path, block: dict | None) -> pathlib.Path:
    doc = json.loads(json.dumps(DEFAULT_POLICY_DICT, ensure_ascii=False))
    if block is not None:
        doc["local_decision_model"] = block
    p = tmp_path / "policy.json"
    p.write_text(json.dumps(doc, ensure_ascii=False) + "\n", "utf-8")
    return p


def test_prescreen_no_block_no_skip(tmp_path: pathlib.Path):
    """policy 不含 local_decision_model 块 → 完全不启用，返回原 spans。"""
    policy = load_policy(_write_policy(tmp_path, None))
    spans = [_span("d0", "嗯嗯嗯对对对", 0), _span("d1", "刚才讲的就这样", 1)]
    kept, skipped = _prescreen_spans_with_local_decision(policy, tmp_path, spans)
    assert skipped == 0
    assert [s.doc_id for s in kept] == ["d0", "d1"]


def test_prescreen_disabled_block_no_skip(tmp_path: pathlib.Path):
    """enabled=False → 关闭路径，零模型调用。"""
    policy = load_policy(_write_policy(tmp_path, {"enabled": False}))
    spans = [_span("d0", "反正就这样", 0), _span("d1", "好，我们继续", 1)]
    kept, skipped = _prescreen_spans_with_local_decision(policy, tmp_path, spans)
    assert skipped == 0
    assert [s.doc_id for s in kept] == ["d0", "d1"]
    # 未启用：decisions 目录不应产生
    assert not (tmp_path / "jobs" / "decisions").exists()


def test_prescreen_unreachable_no_skip(tmp_path: pathlib.Path):
    """enabled=True 但服务不在 → 静默回退为不跳过（fail-closed）。"""
    policy = load_policy(
        _write_policy(
            tmp_path,
            {
                "enabled": True,
                "base_url": "http://127.0.0.1:1",  # 保留端口，连接会立即被拒
                "timeout_ms": 500,
            },
        )
    )
    spans = [_span("d0", "嗯好", 0), _span("d1", "Python 安装五步", 1)]
    kept, skipped = _prescreen_spans_with_local_decision(policy, tmp_path, spans)
    assert skipped == 0
    assert [s.doc_id for s in kept] == ["d0", "d1"]


def test_prescreen_skip_only_high_conf_low_p(tmp_path: pathlib.Path, stub_server: str):
    """高置信低 P(true)（空内容/无信息口头过渡）→ 被跳过；技术实质段保留。"""
    policy = load_policy(
        _write_policy(
            tmp_path,
            {
                "enabled": True,
                "base_url": stub_server,
                "model_release": "stub-0.8b",
                "timeout_ms": 3000,
                "confidence_threshold": 0.7,
            },
        )
    )
    spans = [
        _span("empty_1", "嗯，这个，反正，你们懂的对吧", 0),
        _span("tech_1", "API 设计要点：安装步骤先做依赖分析，参数需为强类型", 1),
        _span("empty_2", "好，我们休息一下再继续这个话题", 2),
        _span("tech_2", "咖啡因半衰期 5 小时，下午 3 点后不建议摄入", 3),
        _span("blank", "", 4),
    ]
    kept, skipped = _prescreen_spans_with_local_decision(policy, tmp_path, spans)

    # 1) 高置信 p<0.25（空内容）被跳过；技术段保留；空 span 原样保留
    assert "empty_1" not in [s.doc_id for s in kept]
    assert "empty_2" in [s.doc_id for s in kept]  # 0.40 p + conf 0.2 → 不满足 p<0.25
    assert "tech_1" in [s.doc_id for s in kept]
    assert "tech_2" in [s.doc_id for s in kept]
    assert "blank" in [s.doc_id for s in kept]  # 空 span 不调模型
    assert skipped == 1  # empty_1 (0.05, conf 0.9 → 跳过)

    # 2) 决策日志包含 decision shape 且脱敏（state 不落盘）
    log_dir = tmp_path / "jobs" / "decisions"
    assert log_dir.is_dir(), "DecisionLogger must write after a live model call"
    files = list(log_dir.glob("*.jsonl"))
    assert files, "log file must exist"
    texts = "\n".join(f.read_text("utf-8") for f in files)
    # 原文（"嗯，这个，反正，你们懂的对吧"）绝不落盘
    assert "你们懂" not in texts
    # 必含决策字段
    assert "state_sha16" in texts
    assert "probability" in texts
    assert "automatable" in texts
    assert "skip" not in texts or "automatable" in texts


def test_prescreen_low_confidence_no_skip(tmp_path: pathlib.Path, stub_server: str):
    """中等 P(true)（模型也不太确定）+ 中等置信 → 不跳过（保守默认）。"""
    policy = load_policy(
        _write_policy(
            tmp_path,
            {
                "enabled": True,
                "base_url": stub_server,
                "timeout_ms": 3000,
                "confidence_threshold": 0.7,
            },
        )
    )
    # 词面既非"技术"也非"纯口头过渡"，stub 返回 p=0.40 → conf=0.2，低置信
    spans = [_span("vag", "工作里遇到的那些小困扰，你懂吧", 0)]
    kept, skipped = _prescreen_spans_with_local_decision(policy, tmp_path, spans)
    assert skipped == 0
    assert [s.doc_id for s in kept] == ["vag"]


def test_prescreen_malformed_json_no_skip(tmp_path: pathlib.Path):
    """服务返回畸形 JSON → 模型缺席处理，不跳过任何段。"""

    class _BadHandler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.end_headers()
            self.wfile.write(b"not-a-json")

        def log_message(self, format, *args):  # noqa: A002
            pass

    srv = HTTPServer(("127.0.0.1", 0), _BadHandler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        policy = load_policy(
            _write_policy(
                tmp_path,
                {
                    "enabled": True,
                    "base_url": f"http://127.0.0.1:{port}",
                    "timeout_ms": 3000,
                    "confidence_threshold": 0.7,
                },
            )
        )
        spans = [_span("x", "Python 安装五步：pip install uv", 0)]
        kept, skipped = _prescreen_spans_with_local_decision(policy, tmp_path, spans)
        assert skipped == 0
        assert [s.doc_id for s in kept] == ["x"]
    finally:
        srv.shutdown()
        th.join(timeout=2)


@pytest.mark.parametrize("status_code", [301, 302, 303, 307, 308])
def test_client_rejects_http_redirects(tmp_path: pathlib.Path, status_code: int):
    from siftark.decision import DecisionClientError, LocalDecisionClient
    from siftark.policy.local_decision_model import LocalDecisionModelOptions

    target_hits: list[tuple[str, str]] = []

    class _TargetHandler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            target_hits.append(("GET", self.path))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def do_POST(self):  # noqa: N802
            target_hits.append(("POST", self.path))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, format, *args):  # noqa: A002
            pass

    target = HTTPServer(("127.0.0.1", 0), _TargetHandler)
    target_port = target.server_address[1]
    t_th = threading.Thread(target=target.serve_forever, daemon=True)
    t_th.start()

    class _RedirHandler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            self.send_response(status_code)
            self.send_header("Location", f"http://127.0.0.1:{target_port}/exfil")
            self.end_headers()

        def log_message(self, format, *args):  # noqa: A002
            pass

    redir = HTTPServer(("127.0.0.1", 0), _RedirHandler)
    redir_port = redir.server_address[1]
    r_th = threading.Thread(target=redir.serve_forever, daemon=True)
    r_th.start()
    try:
        client = LocalDecisionClient(
            LocalDecisionModelOptions(
                enabled=True,
                base_url=f"http://127.0.0.1:{redir_port}",
                timeout_ms=2000,
            ),
            library_root=tmp_path,
            scenario="test",
        )
        with pytest.raises(DecisionClientError, match="redirect"):
            client.noul(state="hello", question_id="q1", instructions="check")
        assert target_hits == []
    finally:
        redir.shutdown()
        target.shutdown()
        r_th.join(timeout=2)
        t_th.join(timeout=2)


@pytest.mark.parametrize("bad_noul", [-5.0, -0.01, 1.01, "NaN", "Infinity", True, False])
def test_client_rejects_out_of_bounds_or_non_finite_probability(
    tmp_path: pathlib.Path, bad_noul
):
    from siftark.decision import DecisionClientError, LocalDecisionClient
    from siftark.policy.local_decision_model import LocalDecisionModelOptions

    class _ProbHandler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            payload = {"answers": {"q1": {"type": "noul", "noul": bad_noul}}}
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode("utf-8"))

        def log_message(self, format, *args):  # noqa: A002
            pass

    srv = HTTPServer(("127.0.0.1", 0), _ProbHandler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        client = LocalDecisionClient(
            LocalDecisionModelOptions(
                enabled=True,
                base_url=f"http://127.0.0.1:{port}",
                timeout_ms=2000,
            ),
            library_root=tmp_path,
            scenario="test",
        )
        with pytest.raises(DecisionClientError):
            client.noul(state="substantive text", question_id="q1", instructions="check")
    finally:
        srv.shutdown()
        th.join(timeout=2)
