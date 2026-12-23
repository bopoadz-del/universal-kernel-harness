"""Servers in the OpenAI format that think: their reasoning goes back to them, and only to them, with every turn."""

import json
from pathlib import Path

import httpx
import pytest

from kharness.adapters.base import ProviderConfig, build_adapter, merge_fields
from kharness.config import HARNESS_FIELDS, ConfigError, parse_config, read_config
from kharness.harness import build_router, load_config
from kharness.router import ModelProfile, ModelRouter, estimate_tokens
from kharness.types import FINISH_COMPLETE, Message, ProviderError

from .conftest import make_harness
from .test_adapters import TOOLS

SCOPE = json.dumps({"in_scope": True, "reason": "work"})


class ThinkingServer:
    """Answers like a server that thinks and refuses a tool request whose assistant turns lost their reasoning."""

    def __init__(self, moves, field="reasoning_content", strict=True):
        self.moves, self.field, self.strict, self.bodies, self.sent = list(moves), field, strict, [], []

    def __call__(self, request):
        body = json.loads(request.content)
        self.bodies.append(body)
        turns = [m for m in body["messages"] if m["role"] == "assistant"]
        if self.strict and body.get("tools") and any(self.field not in m for m in turns):
            return httpx.Response(400, json={"error": f"the `{self.field}` must be passed back"})
        move = self.moves.pop(0)
        if callable(move):
            move = move(body["messages"])
        self.sent.append(f"thought {len(self.bodies)}")
        msg = {"role": "assistant", "content": None, self.field: self.sent[-1]}
        if isinstance(move, str):
            msg["content"] = move
        else:
            name, args = move
            msg["tool_calls"] = [{"id": "c1", "function": {"name": name, "arguments": json.dumps(args)}}]
        stop = "stop" if isinstance(move, str) else "tool_calls"
        return httpx.Response(200, json={"choices": [{"message": msg, "finish_reason": stop}], "usage": {}})


def adapter(server, name="thinker", **config):
    client = httpx.Client(transport=httpx.MockTransport(server))
    return build_adapter(
        ProviderConfig(name=name, kind="openai_compat", base_url="https://t.example", **config), client
    )


def router(**servers):
    adapters = {n: adapter(s, n) for n, s in servers.items()}
    names = list(adapters)
    profiles = [ModelProfile(n, n, f"{n}-model") for n in names]
    return ModelRouter(adapters, profiles, {"orchestrator": names, "worker": names}, set(names), sleep=lambda s: None)


def revenue(messages):
    row = json.loads(messages[-1]["content"])["rows"][0]
    return f"Revenue is 1,200,000 [[src:{row['revenue']['pointer']}]], or 5,555 by my own guess."


@pytest.mark.parametrize("field", ["reasoning_content", "reasoning"])
def test_a_tool_question_and_the_next_one_work_on_a_server_that_thinks(deployment, field):
    h, _, _ = make_harness(deployment, [])
    fid = h.catalogue.file_id_for("finance/sales.csv")
    server = ThinkingServer(
        [SCOPE, ("list_files", {}), ("read_rows", {"file_id": fid}), revenue, SCOPE, "That was the revenue."], field
    )
    h.router = router(thinker=server)
    sara = h.settings.users["sara"]
    first = h.ask(sara, "What is the revenue?", "c1")
    assert "1,200,000" in first.answer and "5,555" not in first.answer
    second = h.ask(sara, "What was that?", "c1")
    assert second.answer == "That was the revenue."
    # within a question every earlier round's own reasoning is there, in order
    rounds = [m[field] for m in server.bodies[3]["messages"] if m["role"] == "assistant"]
    assert rounds == server.sent[1:3]
    # the next question replays the answer as it was shown (the removed figure stays removed) with its reasoning
    replayed = next(m for m in server.bodies[5]["messages"] if m["role"] == "assistant")
    assert replayed["content"] == first.answer and replayed[field] == server.sent[3]


@pytest.mark.parametrize("other_thinks", [True, False])
@pytest.mark.parametrize("field", ["reasoning_content", "reasoning"])
def test_reasoning_never_goes_to_another_provider(field, other_thinks):
    a, b = ThinkingServer(["hello"], field), ThinkingServer(["hi", "ho"], field, strict=other_thinks)
    wrote, other = adapter(a, "one"), adapter(b, "two")
    turn = wrote.complete("m", [Message("user", "q")]).as_message()
    turn.replay[field] = "the first provider's thought"
    if other_thinks:  # it has asked for its own reasoning back before
        other.complete("m", [Message("user", "warm up")])
    other.complete("m", [Message("user", "q"), turn, Message("user", "again")], TOOLS)
    replayed = b.bodies[-1]["messages"][1]
    assert replayed == {"role": "assistant", "content": "hello"} | ({field: ""} if other_thinks else {})


@pytest.mark.parametrize("field", ["reasoning_content", "reasoning"])
def test_reasoning_goes_back_even_when_the_adapter_is_new(field):
    first, second = ThinkingServer(["hello"], field), ThinkingServer(["hi"], field)
    turn = adapter(first).complete("m", [Message("user", "q")]).as_message()
    adapter(second).complete("m", [Message("user", "q"), turn, Message("user", "again")], TOOLS)  # after a restart
    assert second.bodies[0]["messages"][1] == {"role": "assistant", "content": "hello", field: "thought 1"}


@pytest.mark.parametrize(("field", "empty"), [("reasoning_content", ""), ("reasoning", ""), ("reasoning_details", [])])
@pytest.mark.parametrize("declared", [True, False])
def test_a_turn_the_thinking_provider_did_not_write_goes_with_empty_reasoning(field, empty, declared):
    server = ThinkingServer(["one", "two"], field)
    a = adapter(server, reasoning_field=field if declared else None)
    if not declared:
        a.complete("m", [Message("user", "q")])  # from its reply the adapter learns that this model sends reasoning
    a.complete("m", [Message("user", "q"), Message("assistant", "from another model"), Message("user", "r")], TOOLS)
    want = {"role": "assistant", "content": "from another model", field: empty}
    assert server.bodies[-1]["messages"][1] == want


def test_a_reasoning_field_is_only_for_a_provider_in_the_openai_format():
    cfg = _config()
    cfg["providers"][0]["reasoning_field"] = "reasoning"
    assert build_router(parse_config(cfg)).adapters["p"].config.reasoning_field == "reasoning"
    cfg["providers"][0]["kind"] = "gemini"
    with pytest.raises(ConfigError, match="reasoning_field is only for kind openai_compat"):
        parse_config(cfg)


def test_a_server_that_does_not_think_gets_no_reasoning_field():
    def plain(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "x"}, "finish_reason": "stop"}]})

    bodies = []
    a = adapter(plain)
    turn = a.complete("m", [Message("user", "q")]).as_message()
    a.complete("m", [Message("user", "q"), turn, Message("user", "r")], TOOLS)
    assert bodies[1]["messages"][1] == {"role": "assistant", "content": "x"}


def test_a_cut_off_reply_keeps_its_reasoning_when_the_model_is_asked_to_finish(deployment):
    h, _, _ = make_harness(deployment, [])
    server = ThinkingServer([SCOPE, "half an ans", "A short answer."])
    real = server.__call__

    def cut(request):
        r = real(request)
        if len(server.bodies) == 2:
            data = r.json()
            data["choices"][0]["finish_reason"] = "length"
            return httpx.Response(200, json=data)
        return r

    h.router = router(thinker=cut)
    assert h.ask(h.settings.users["sara"], "Explain", "c1").answer == "A short answer."
    assert [m["reasoning_content"] for m in server.bodies[2]["messages"] if m["role"] == "assistant"] == ["thought 2"]


@pytest.mark.parametrize("reason", ["insufficient_system_resource", "abort", "aborted", "error"])
def test_a_reply_the_server_gave_up_on_is_a_failure_and_the_next_model_answers(reason):
    def gives_up(request):
        msg = {"content": "The total is 5"}
        return httpx.Response(200, json={"choices": [{"message": msg, "finish_reason": reason}]})

    with pytest.raises(ProviderError) as exc:
        adapter(gives_up).complete("m", [Message("user", "q")])
    assert exc.value.kind == "server" and exc.value.retryable and reason in exc.value.message
    good = ThinkingServer(["fine"])
    resp, profile = router(bad=gives_up, good=good).complete("orchestrator", [Message("user", "q")], [], {"internal"})
    assert (resp.text, resp.finish, profile.name) == ("fine", FINISH_COMPLETE, "good")


def test_replayed_reasoning_counts_towards_the_context_window():
    plain = [Message("assistant", "x")]
    for size in (300, 3000):
        thought = [Message("assistant", "x", provider="p", replay={"reasoning_content": "t" * size})]
        assert estimate_tokens(thought, []) - estimate_tokens(plain, []) >= size // 3


# ---------------------------------------------------------------- request_fields
@pytest.mark.parametrize(
    ("fields", "want"),
    [
        ({"thinking": {"type": "disabled"}}, {"max_tokens": 50, "thinking": {"type": "disabled"}}),
        ({"max_tokens": None, "max_completion_tokens": 9}, {"max_completion_tokens": 9}),
    ],
)
def test_a_profile_adds_what_its_model_needs_to_every_request(fields, want):
    server = ThinkingServer(["x"])
    r = router(thinker=server)
    r.profiles["thinker"].request_fields = fields
    r.complete("orchestrator", [Message("user", "q")], [], {"internal"}, max_tokens=50)
    body = server.bodies[0]
    assert {k: v for k, v in body.items() if k not in ("model", "messages")} == want


def test_merge_fields_merges_objects_and_leaves_the_request_it_was_given_alone():
    body = {"generationConfig": {"maxOutputTokens": 5}, "a": 1}
    out = merge_fields(body, {"generationConfig": {"thinkingConfig": {"thinkingBudget": 0}}, "a": 2})
    assert out == {"generationConfig": {"maxOutputTokens": 5, "thinkingConfig": {"thinkingBudget": 0}}, "a": 2}
    assert body == {"generationConfig": {"maxOutputTokens": 5}, "a": 1}


def _config(**fields):
    cfg = json.loads(json.dumps(CONFIG))
    cfg["models"][0]["request_fields"] = fields
    return cfg


CONFIG = {
    "enterprise_name": "E",
    "scope": "work",
    "data_dir": "data",
    "providers": [{"name": "p", "kind": "openai_compat", "base_url": "http://127.0.0.1:1/v1"}],
    "allowed_providers": ["p"],
    "models": [{"name": "m", "provider": "p", "model": "x"}],
    "roles": {"orchestrator": ["m"], "worker": ["m"]},
    "users": [{"id": "a", "admin": True, "token_sha256": "0" * 64}],
}


@pytest.mark.parametrize("name", sorted(HARNESS_FIELDS))
def test_a_profile_may_not_replace_what_the_harness_writes(name):
    with pytest.raises(ConfigError, match=name):
        parse_config(_config(**{name: []}))


@pytest.mark.parametrize("fields", [{"reasoning_effort": "low"}, {"thinking": {"type": "disabled"}}])
def test_request_fields_reach_the_profile_from_the_config(fields):
    assert build_router(parse_config(_config(**fields))).profiles["m"].request_fields == fields


@pytest.mark.parametrize("name", ["systemInstruction", "system_instruction", "toolConfig", "functions", "messages"])
def test_no_way_to_write_the_conversation_or_the_tools_is_missing_from_the_refused_fields(name):
    assert name in HARNESS_FIELDS


DEPLOY = Path(__file__).parent.parent / "deploy" / "harness.json"


@pytest.fixture
def deploy_env(monkeypatch, tmp_path):
    for p in read_config(DEPLOY).providers:
        monkeypatch.delenv(p.api_key_env, raising=False)
    monkeypatch.setenv("KHARNESS_ADMIN_TOKEN_SHA256", "0" * 64)
    monkeypatch.setenv("KHARNESS_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("DEEPSEEK_API_KEY", "not-a-real-key")
    return monkeypatch


def _claude(block):
    stop = "tool_use" if block["type"] == "tool_use" else "end_turn"
    return httpx.Response(200, json={"content": [block], "stop_reason": stop, "usage": {}})


def test_deepseek_finishes_a_question_another_model_began_on_a_server_just_started(deploy_env):
    deploy_env.setenv("ANTHROPIC_API_KEY", "not-a-real-key")
    claude = [
        _claude({"type": "text", "text": SCOPE}),
        _claude({"type": "tool_use", "id": "t1", "name": "list_files", "input": {}}),
    ]
    deepseek = ThinkingServer(["Done by the second model."])

    def respond(request):
        if request.url.host == "api.deepseek.com":
            return deepseek(request)
        return claude.pop(0) if claude else httpx.Response(529, json={"error": "overloaded"})

    h = load_config(DEPLOY, httpx.Client(transport=httpx.MockTransport(respond)))
    h.router.sleep = lambda s: None
    r = h.ask(next(iter(h.settings.users.values())), "What do you hold?", "c")
    assert r.answer == "Done by the second model."
    assert r.models == ["scope:claude", "orchestrator:claude", "orchestrator:deepseek-pro"]
    turn = next(m for m in deepseek.bodies[0]["messages"] if m["role"] == "assistant")
    assert turn["reasoning_content"] == "" and turn["tool_calls"][0]["function"]["name"] == "list_files"


def test_a_worker_asked_to_finish_a_cut_off_reply_keeps_its_reasoning(deployment):
    h, _, _ = make_harness(deployment, [])
    server = ThinkingServer(['{"values": [', '{"values": [], "missing": ["none held"]}'])

    def cut_first(request):
        data = server(request).json()
        if len(server.bodies) == 1:
            data["choices"][0]["finish_reason"] = "length"
        return httpx.Response(200, json=data)

    h.router = router(thinker=cut_first)
    got = h.session(h.settings.users["sara"], "c1")._worker({"task": "find it", "file_ids": []})
    assert got["missing"] == ["none held"]
    assert [m["reasoning_content"] for m in server.bodies[1]["messages"] if m["role"] == "assistant"] == ["thought 1"]


def test_a_shipped_model_that_thinks_has_room_and_time_to_think():
    cfg = read_config(DEPLOY)
    slow = {p.name for p in cfg.providers if p.timeout >= 240}
    roomy = {m.provider for m in cfg.models if m.max_output_tokens >= 16000}
    assert roomy == slow == {"anthropic", "gemini", "deepseek"}


def test_the_shipped_deploy_config_answers_with_a_deepseek_key_alone(deploy_env):
    server = ThinkingServer([SCOPE, "No figures here."])
    seen = []

    def record(request):
        seen.append((str(request.url), request.headers["authorization"]))
        return server(request)

    h = load_config(DEPLOY, httpx.Client(transport=httpx.MockTransport(record)))
    r = h.ask(next(iter(h.settings.users.values())), "What do you hold?", "c")
    assert r.answer == "No figures here." and r.models == ["scope:deepseek-pro", "orchestrator:deepseek-pro"]
    assert set(seen) == {("https://api.deepseek.com/chat/completions", "Bearer not-a-real-key")}
