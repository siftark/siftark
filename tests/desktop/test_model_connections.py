"""Exercise the real private desktop commands without cloud access or user files."""

import json
import stat
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from siftark.agent import store
from siftark.agent.integration import AgentManager
from siftark.agent.routing import ChoiceError, bind, revision
from siftark.application.connections import summary
from siftark.application.workspace import Workspace
from siftark.desktop import bridge
from siftark.policy import load_policy, network
from siftark.policy.chat import Selection
from siftark.service import ClipService, LibraryConfig
from siftark.usage.ledger import model_identity

MODEL = "team/custom-pro:2026"
SPEC = dict(
    name="Research Pro",
    model=MODEL,
    context=128000,
    output=4096,
    wire="reasoning",
    levels=["low", "high"],
)
KEY = "synthetic-test-only"


@pytest.fixture
def desk(tmp_path, monkeypatch):
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("SIFTARK_SECRETS_DIR", str(tmp_path / "home" / ".secrets"))
    monkeypatch.setattr(network, "_default_resolver", lambda _: ["93.184.216.34"])
    sent = []

    def handle(request):
        sent.append(request)
        tool = {"function": {"name": "ping", "arguments": "{}"}, "id": "1", "type": "function"}
        return httpx.Response(200, json={"choices": [{"message": {"tool_calls": [tool]}}]})

    workspace = Workspace(
        ClipService(LibraryConfig(tmp_path / "library"), transport=httpx.MockTransport(handle))
    )
    workspace.sent = sent
    yield workspace
    workspace.close()


def rpc(desk, op, *, error=False, **args):
    args.setdefault("version", revision(desk.service.policy))
    result = bridge.respond(desk, bridge.Request(id=1, op=op, args=args))
    assert KEY not in str(result)
    assert ("error" in result) is error, result
    return result["error"] if error else result["data"]


def add(desk, name="A", **override):
    p = rpc(
        desk,
        "save_provider",
        pid="",
        name=name,
        enabled=True,
        url=f"https://{name.lower()}.example/v1",
        key=KEY,
    )["provider"]
    rpc(desk, "save_model", pid=p, mid="", spec={**SPEC, **override})
    return desk.service.policy.chat.providers[-1].models[0].id


def rules(desk, **override):
    rpc(desk, "save_rules", **{**dict(cloud=True, web=False, notes=True, calc=False), **override})


def pick(desk, mid, **overrides):
    values = dict(model=mid, revision=revision(desk.service.policy), effort="high", confirmed=True)
    return Selection(**{**values, **overrides})


def test_key_scope_independent_defaults_and_reload(desk):
    service = desk.service
    first = add(desk)
    before = revision(service.policy)
    second = add(desk, "B")
    assert service.policy.chat.default == first and not service.policy.llm
    provider = service.policy.chat.providers[0]
    path = Path(provider.key_ref)
    from siftark.policy.secrets import default_secrets_dir

    assert path.parent == default_secrets_dir()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert path.read_text().strip() == KEY
    assert KEY not in service.cfg.policy_path.read_text()
    public = str(summary(service.policy))
    assert str(path) not in public and "key_ref" not in public and KEY not in public
    rpc(desk, "select_default", version=before, mid=second, background=False, error=True)
    rpc(desk, "select_default", mid=first, background=True)
    rpc(desk, "select_default", mid=second, background=False)
    saved = load_policy(service.cfg.policy_path)
    assert saved == service.policy
    assert saved.chat.default == second
    assert saved.llm.base_url == "https://a.example/v1"
    assert saved.llm.model == MODEL and saved.llm.wire == "reasoning"
    assert saved.llm.options.answer_max_tokens == 4096
    assert saved.llm.options.review_max_tokens == 4096
    rpc(
        desk,
        "save_provider",
        pid=provider.id,
        name="A",
        url="https://a.example/other",
        key="",
        enabled=True,
    )
    assert not service.policy.chat.providers[0].key_ref
    assert service.policy.llm.key_ref == str(path)
    rpc(desk, "test_connection", mid=first, confirmed=True, error=True)
    assert not desk.sent


@pytest.mark.parametrize(
    "url",
    [
        "http://foo.example",
        "https://127.0.0.1",
        "https://[::1]",
        "https://u:p@a.example",
        "https://a.example/?key=x",
        "https://a.example/path#x",
    ],
)
def test_reject_invalid_address_before_writing(desk, url):
    rpc(desk, "save_provider", pid="", name="A", enabled=True, url=url, key=KEY, error=True)
    assert not (Path.home() / ".secrets").exists()
    assert not desk.sent


@pytest.mark.parametrize(
    ("wire", "levels"), [("compatible", ["off"]), ("reasoning", ["low"]), ("deepseek", ["high"])]
)
def test_probe_uses_one_explicit_minimal_request_and_matching_fields(desk, wire, levels):
    mid = add(desk, wire=wire, levels=levels)
    assert not desk.service.policy.permissions_default.cloud_processing
    rpc(desk, "test_connection", mid=mid, confirmed=False, error=True)
    assert not desk.sent
    rpc(desk, "test_connection", mid=mid, confirmed=True)
    (request,) = desk.sent
    assert str(request.url) == "https://a.example/v1/chat/completions"
    assert request.headers["authorization"] == "Bearer " + KEY
    body = json.loads(request.content)
    assert body["messages"] == [{"role": "user", "content": "Call ping once."}]
    assert body["model"] == MODEL and model_identity(MODEL) == MODEL
    assert ("thinking" in body) == (wire == "deepseek")
    if wire == "reasoning":
        assert body["reasoning_effort"] == "low"
        assert body["max_completion_tokens"] == 512 and "max_tokens" not in body
    if wire == "compatible":
        assert "reasoning_effort" not in body and body["max_tokens"] == 512
    assert not desk.service.policy.permissions_default.cloud_processing


def test_invalid_profiles_and_inactive_models_never_route_to_another_model(desk):
    active = add(desk)
    disabled = add(desk, "B", enabled=False)
    no_tools = add(desk, "C", tools=False)
    service = desk.service
    p = service.policy.chat.providers[0]
    for invalid in [{}, {"model": ""}, {"context": 4500}, {"levels": ["max"]}]:
        rpc(desk, "save_model", mid="", pid=p.id, spec={**SPEC, **invalid}, error=True)
    with pytest.raises(ChoiceError):
        bind(service.policy, pick(desk, active), False)
    rules(desk)
    for mid, invalid, web in [
        (active, {"effort": "max"}, False),
        (active, {}, True),
        (active, {"calc": True}, False),
        (disabled, {}, False),
        (no_tools, {}, False),
    ]:
        with pytest.raises(ChoiceError):
            bind(service.policy, pick(desk, mid, **invalid), web)
    assert not desk.sent


def test_recipient_change_history_dedup_and_queued_permission_check(desk):
    first = add(desk)
    second = add(desk, "B")
    rules(desk)
    service = desk.service
    queue, calls = [], []

    def run(conn, **kwargs):
        calls.append((kwargs["policy"].llm.base_url, kwargs["history_json"], kwargs["effort"]))
        return SimpleNamespace(
            answer_md="ok", history_json='{"fixture":1}', sources=[], tool_calls=1
        )

    runner = SimpleNamespace(submit=lambda job, event: queue.append(job))
    manager = AgentManager(service, runner, model=object(), run_function=run)

    def submit(number, mid, session=None, **options):
        bound = bind(service.policy, pick(desk, mid, **options), False)
        return manager.submit(
            question="same",
            request_id="question-" + str(number),
            scope={},
            scope_label="全部",
            web_research=False,
            session_id=session,
            bound=bound,
        )

    with pytest.raises(ChoiceError):
        submit(1, first, confirmed=False)
    sid = submit(1, first)["session_id"]
    assert submit(1, first)["session_id"] == sid and len(queue) == 1
    with pytest.raises(ValueError):
        submit(1, second)
    rpc(desk, "select_default", mid=second, background=False)
    queue.pop()()
    submit(2, first, sid, confirmed=False)
    queue.pop()()
    with pytest.raises(ChoiceError):
        submit(3, second, sid, confirmed=False)
    submit(3, second, sid)
    queue.pop()()
    assert calls == [
        ("https://a.example/v1", None, "high"),
        ("https://a.example/v1", '{"fixture":1}', "high"),
        ("https://b.example/v1", None, "high"),
    ]
    pending = submit(4, second, sid, notes=True)
    rules(desk, notes=False)
    queue.pop()()
    assert len(calls) == 3
    with service.catalog_connection() as conn:
        payload = store.payload(conn, sid)
        assert store.run(conn, pending["run_id"])["state"] == "failed"
        assert [m["model_name"] for m in payload["messages"] if m["role"] == "assistant"] == [
            "A · Research Pro",
            "A · Research Pro",
            "B · Research Pro",
        ]
        assert KEY not in str(payload) and not desk.sent


def test_legacy_settings_only_materialize_on_save(desk):
    from siftark.application.settings import edit_policy

    root = Path.home() / ".secrets"
    root.mkdir()
    original = root / "legacy"
    original.write_text(KEY)
    with edit_policy(desk.service) as doc:
        doc["permissions_default"]["cloud_processing"] = True
        doc["llm"] = dict(
            provider="deepseek",
            model="deepseek-v4-pro",
            base_url="https://legacy.example/v1/",
            key_ref=str(original),
            options={"max_input_tokens": 64000},
        )
    policy = desk.service.policy
    before = desk.service.cfg.policy_path.read_bytes()
    public = summary(policy)
    assert public["default"] == "original" and public["providers"][0]["has_key"]
    bound = bind(policy, pick(desk, "original", confirmed=False), False)
    assert bound.original and bound.policy.llm.options.max_input_tokens == 64000
    assert desk.service.cfg.policy_path.read_bytes() == before
    rpc(
        desk,
        "save_provider",
        pid="original",
        name="New",
        url="https://new.example/v1",
        enabled=True,
        key="synthetic-other-key",
    )
    assert desk.service.policy.llm == policy.llm and original.read_text() == KEY
    assert not bind(desk.service.policy, pick(desk, "original"), False).original
    with pytest.raises(ChoiceError):
        bound.check(desk.service.policy)
    assert not desk.sent


@pytest.mark.parametrize(("code", "expected"), [(401, "密钥"), (404, "未找到"), (200, "工具")])
def test_provider_failures_are_distinct_and_redacted(desk, code, expected):
    mid = add(desk)
    seen = []

    def failure(req):
        seen.append(req)
        return httpx.Response(code, json={"choices": [{"message": {"content": KEY}}]})

    desk.service.transport = httpx.MockTransport(failure)
    msg = rpc(desk, "test_connection", mid=mid, confirmed=True, error=True)
    assert expected in msg and len(seen) == 1


def test_probe_and_persistent_changes_blocked_in_demo(desk):
    mid = add(desk)
    desk.sample = True
    before = desk.service.cfg.policy_path.read_bytes()
    rpc(desk, "test_connection", mid=mid, confirmed=True, error=True)
    rpc(desk, "save_rules", cloud=True, web=True, notes=True, calc=True, error=True)
    assert before == desk.service.cfg.policy_path.read_bytes() and not desk.sent
