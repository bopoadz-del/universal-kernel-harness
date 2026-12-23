"""Replayed conversation history keeps the data classes of the turns it came from."""

import pytest

from kharness.history import ConversationStore

from .conftest import make_harness
from .test_end_to_end import HR, SCOPE_OK, tool_results


def _salary_answer(msgs):
    row = tool_results(msgs, "read_rows")[-1]["rows"][0]
    return f"Employee A earns {row['salary']['value']} [[src:{row['salary']['pointer']}]] per year."


def _carries(call: dict, text: str) -> bool:
    return any(text in (m.content or "") for m in call["messages"])


@pytest.mark.parametrize(
    "follow_up",
    ["What does that figure mean for the year?", "Summarise the last answer in one sentence."],
)
def test_restricted_text_in_history_never_reaches_a_cloud_model(deployment, follow_up):
    script = [
        SCOPE_OK,
        [("read_rows", {"file_id": HR})],
        _salary_answer,
        SCOPE_OK,
        "That is the annual salary of Employee A.",
    ]
    h, main, _ = make_harness(deployment, script)
    omar = h.settings.users["omar"]
    first = h.ask(omar, "Show the salary file", "c1")
    assert "50000" in first.answer
    second = h.ask(omar, follow_up, "c1")
    assert second.models[-1] == "orchestrator:local-main"
    replayed = [c for c in main.seen if _carries(c, "50000")]
    assert replayed, "turn 2 must replay turn 1"
    assert {c["model"] for c in replayed} == {"open-model"}, [
        (c["model"], [m.role for m in c["messages"]]) for c in replayed
    ]


def test_a_new_conversation_starts_without_inherited_classes(deployment):
    script = [SCOPE_OK, [("read_rows", {"file_id": HR})], "Employee A earns 50000 per year.", SCOPE_OK, "Hello."]
    h, _main, _ = make_harness(deployment, script)
    omar = h.settings.users["omar"]
    h.ask(omar, "Show the salary file", "c1")
    other = h.ask(omar, "Say hello", "c2")
    assert other.models[-1] == "orchestrator:cloud-main"


@pytest.mark.parametrize(
    ("turns", "expected"),
    [
        ([{"public"}, {"restricted"}], {"public", "restricted"}),
        ([{"internal"}, {"confidential"}, set()], {"internal", "confidential"}),
    ],
)
def test_store_returns_the_union_of_recorded_turn_classes(tmp_path, turns, expected):
    s = ConversationStore(tmp_path, max_turns=10, max_conversations=5, ttl_seconds=100)
    for i, classes in enumerate(turns):
        s.record("u", "c", f"q{i}", f"a{i}", classes)
    messages, classes, _, _ = s.context("u", "c")
    assert classes == expected and len(messages) == 2 * len(turns)


def test_classes_leave_with_the_turns_that_fall_out_of_the_window(tmp_path):
    s = ConversationStore(tmp_path, max_turns=1, max_conversations=5, ttl_seconds=100)
    s.record("u", "c", "q0", "a0", {"restricted"})
    s.record("u", "c", "q1", "a1", {"public"})
    assert s.context("u", "c") == ([s.history("u", "c")[0], s.history("u", "c")[1]], {"public"}, set(), set())
