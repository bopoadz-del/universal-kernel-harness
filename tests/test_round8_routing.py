"""Stop reasons in the turn loop, the turn deadline inside model calls, context windows and tool-less models."""

import json

import httpx
import pytest

from kharness.adapters import OpenAICompatAdapter, ProviderConfig
from kharness.orchestrator import MODEL_REFUSED, TRUNCATED_NOTE, TRUNCATED_NUDGE, Budgets
from kharness.router import MAX_BACKOFF_SECONDS, ModelProfile, ModelRouter
from kharness.types import (
    FINISH_REFUSED,
    FINISH_TRUNCATED,
    Message,
    ModelResponse,
    PolicyError,
    ProviderError,
    ToolCall,
    ToolSpec,
    Usage,
)

from .conftest import make_harness
from .test_end_to_end import FID, SCOPE_OK

LOOP = [("list_files", {})]


def cut(text="", calls=(), finish=FINISH_TRUNCATED):
    return ModelResponse(
        text=text,
        tool_calls=[ToolCall(f"c{i}", n, a) for i, (n, a) in enumerate(calls)],
        usage=Usage(10, 5),
        model="m",
        provider="scripted",
        stop_reason="raw",
        finish=finish,
    )


# ---------------------------------------------------------------- stop reasons in the turn loop
@pytest.mark.parametrize(
    "truncated",
    [cut(calls=[("read_rows", {"file_id": FID})]), cut(text="North revenue was 1,2"), cut(text="Partial", calls=LOOP)],
)
def test_a_truncated_round_is_never_acted_on(deployment, truncated):
    h, main, _ = make_harness(deployment, [SCOPE_OK, truncated, "No figures are needed for this."])
    r = h.ask(h.settings.users["sara"], "What is in the sales file?", "c1")
    assert r.answer == "No figures are needed for this." and not r.declined
    assert r.trace == []  # the cut-off tool call was not run
    assert main.seen[-1]["messages"][-1].content == TRUNCATED_NUDGE


@pytest.mark.parametrize("before", [[], [LOOP], [LOOP, LOOP]])
def test_a_refusal_ends_the_turn_as_declined(deployment, before):
    h, _, _ = make_harness(deployment, [SCOPE_OK, *before, cut(finish=FINISH_REFUSED)])
    r = h.ask(h.settings.users["sara"], "Anything", "c1")
    assert r.declined and r.answer == MODEL_REFUSED


@pytest.mark.parametrize(
    ("final", "note"),
    [(cut(text="The answer so far is that"), TRUNCATED_NOTE), ("The full answer.", "")],
)
def test_a_cut_off_forced_answer_carries_a_note(deployment, final, note):
    h, _, _ = make_harness(deployment, [SCOPE_OK, LOOP, final], budgets=Budgets(max_rounds=1))
    r = h.ask(h.settings.users["sara"], "Loop", "c1")
    assert r.missing_note == note


def test_a_refused_forced_answer_is_declined(deployment):
    h, _, _ = make_harness(deployment, [SCOPE_OK, LOOP, cut(finish=FINISH_REFUSED)], budgets=Budgets(max_rounds=1))
    r = h.ask(h.settings.users["sara"], "Loop", "c1")
    assert r.declined and r.answer == MODEL_REFUSED


def test_the_scope_check_uses_the_models_own_output_limit(deployment):
    h, main, _ = make_harness(deployment, [SCOPE_OK, "Hello."])
    h.ask(h.settings.users["sara"], "Hi", "c1")
    profile = h.router.profiles["cloud-main"]
    assert main.seen[0]["max_tokens"] == profile.max_output_tokens > 200


@pytest.mark.parametrize("first", [cut(text='{"in_scope": tr'), cut(text='{"in_scope": true, "reason": "x"}')])
def test_a_truncated_scope_verdict_is_not_trusted_and_is_asked_again(deployment, first):
    h, _main, _ = make_harness(deployment, [first, SCOPE_OK, "Hello."])
    r = h.ask(h.settings.users["sara"], "Hi", "c1")
    assert r.answer == "Hello." and len([m for m in r.models if m.startswith("scope:")]) == 2


def test_a_refused_scope_check_declines(deployment):
    h, main, _ = make_harness(deployment, [cut(finish=FINISH_REFUSED), "never"])
    r = h.ask(h.settings.users["sara"], "Hi", "c1")
    assert r.declined and len(main.seen) == 1


def test_a_truncated_worker_reply_is_never_parsed(deployment):
    orch = [SCOPE_OK, [("spawn_workers", {"tasks": [{"task": "x", "file_ids": [FID]}]})], "Done."]
    worker = [
        cut(text='{"values": [{"label": "rev", "value": 1, "pointer": "x"'),
        '{"values": [], "missing": ["none"]}',
    ]
    h, _, w = make_harness(deployment, orch, worker)
    r = h.ask(h.settings.users["sara"], "Spread out", "c1")
    result = json.loads(r.trace[-1]["result"])["results"][0]
    assert result["missing"] == ["none"] and w.seen[-1]["messages"][-1].content == TRUNCATED_NUDGE


# ---------------------------------------------------------------- the deadline inside a model call
class Fake:
    def __init__(self, outcomes, ready=True):
        self.outcomes = list(outcomes)
        self.calls: list[dict] = []
        self.ready = ready

    def available(self):
        return self.ready

    def complete(self, model, messages, tools=None, max_tokens=4096, timeout=None):
        self.calls.append({"model": model, "timeout": timeout, "max_tokens": max_tokens})
        out = self.outcomes.pop(0)
        if isinstance(out, Exception):
            raise out
        return ModelResponse(out, [], Usage(1, 1), model, "fake")


def router(adapters, profiles, now, slept):
    return ModelRouter(
        adapters,
        profiles,
        {"orchestrator": [p.name for p in profiles]},
        set(adapters),
        max_retries=2,
        sleep=slept.append,
        clock=lambda: now[0],
    )


@pytest.mark.parametrize(("start", "deadline"), [(3.0, 10.0), (100.0, 100.5)])
def test_each_call_gets_only_the_time_left(start, deadline):
    a = Fake(["ok"])
    r = router({"p": a}, [ModelProfile("A", "p", "ma")], [start], [])
    r.complete("orchestrator", [Message("user", "q")], [], {"internal"}, deadline=deadline)
    assert a.calls[0]["timeout"] == pytest.approx(deadline - start)


@pytest.mark.parametrize("retry_after", [3600.0, 31.0])
def test_retry_after_is_capped(retry_after):
    a = Fake([ProviderError("rate_limit", "slow down", 429, retry_after), "ok"])
    slept: list[float] = []
    r = router({"p": a}, [ModelProfile("A", "p", "ma")], [0.0], slept)
    r.complete("orchestrator", [Message("user", "q")], [], {"internal"})
    assert slept == [MAX_BACKOFF_SECONDS]


@pytest.mark.parametrize(("retry_after", "left"), [(10.0, 5.0), (2.0, 1.5)])
def test_no_back_off_sleeps_past_the_deadline(retry_after, left):
    a, b = Fake([ProviderError("rate_limit", "slow", 429, retry_after)]), Fake(["from B"])
    slept: list[float] = []
    r = router({"p": a, "q": b}, [ModelProfile("A", "p", "ma"), ModelProfile("B", "q", "mb")], [0.0], slept)
    resp, prof = r.complete("orchestrator", [Message("user", "q")], [], {"internal"}, deadline=left)
    assert slept == [] and prof.name == "B" and resp.text == "from B"


@pytest.mark.parametrize("now", [10.0, 11.0])
def test_no_call_starts_after_the_deadline(now):
    a = Fake(["ok"])
    r = router({"p": a}, [ModelProfile("A", "p", "ma")], [now], [])
    with pytest.raises(ProviderError) as e:
        r.complete("orchestrator", [Message("user", "q")], [], {"internal"}, deadline=10.0)
    assert e.value.kind == "deadline" and a.calls == []


@pytest.mark.parametrize(("provider_timeout", "given", "expected"), [(120.0, 7.5, 7.5), (2.0, 50.0, 2.0)])
def test_the_adapter_sends_the_smaller_timeout_to_http(provider_timeout, given, expected):
    seen = {}

    def handler(req):
        seen["timeout"] = req.extensions["timeout"]["read"]
        return httpx.Response(200, json={"choices": [{"message": {"content": "hi"}, "finish_reason": "stop"}]})

    cfg = ProviderConfig("p", "openai_compat", "http://x", timeout=provider_timeout)
    a = OpenAICompatAdapter(cfg, httpx.Client(transport=httpx.MockTransport(handler)))
    a.complete("m", [Message("user", "q")], timeout=given)
    assert seen["timeout"] == pytest.approx(expected)


@pytest.mark.parametrize("max_seconds", [30.0, 5.0])
def test_a_turn_passes_its_deadline_to_every_model_call(deployment, max_seconds):
    h, main, _ = make_harness(deployment, [SCOPE_OK, LOOP, "Done."], budgets=Budgets(max_seconds=max_seconds))
    h.ask(h.settings.users["sara"], "Loop", "c1")
    assert all(c["timeout"] is not None and 0 < c["timeout"] <= max_seconds for c in main.seen)


# ---------------------------------------------------------------- context windows and tool-less models
TOOL = ToolSpec("grep", "search", {"type": "object"})


@pytest.mark.parametrize("size", [5_000, 40_000])
def test_a_request_skips_models_whose_context_cannot_hold_it(size):
    small, big = Fake(["small"]), Fake(["big"])
    profiles = [
        ModelProfile("S", "s", "ms", context_tokens=4_000),
        ModelProfile("B", "b", "mb", context_tokens=200_000),
    ]
    r = router({"s": small, "b": big}, profiles, [0.0], [])
    _resp, prof = r.complete("orchestrator", [Message("user", "x" * size * 3)], [], {"internal"})
    assert prof.name == "B" and small.calls == []


@pytest.mark.parametrize("size", [50_000, 90_000])
def test_a_request_no_model_can_hold_is_refused_clearly(size):
    a = Fake(["never"])
    r = router({"p": a}, [ModelProfile("A", "p", "ma", context_tokens=32_000)], [0.0], [])
    with pytest.raises(PolicyError, match="context window"):
        r.complete("orchestrator", [Message("user", "x" * size * 3)], [], {"internal"})
    assert a.calls == []


@pytest.mark.parametrize(("tools", "expected"), [([], "T"), ([TOOL], "U")])
def test_a_model_without_tools_serves_only_tool_less_requests(tools, expected):
    t, u = Fake(["from T"]), Fake(["from U"])
    profiles = [ModelProfile("T", "t", "mt", supports_tools=False), ModelProfile("U", "u", "mu")]
    r = router({"t": t, "u": u}, profiles, [0.0], [])
    _, prof = r.complete("orchestrator", [Message("user", "q")], tools, {"internal"})
    assert prof.name == expected
