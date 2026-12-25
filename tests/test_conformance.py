"""The conformance gate: a declared tool without a proven round trip does not ship.

Every tool the model can be offered has a script here. The scripted model calls it inside the real loop, gets its
result back, and writes its answer from that result alone; the exit check then lets the answer through. A tool added to
the registry without one fails `test_every_declared_tool_has_a_round_trip`, so every later build inherits the gate.
"""

import hashlib
import json

import pytest

from kharness.catalogue import Catalogue
from kharness.contract import BY_MODEL, OK, SPAN_KINDS, STATUSES, TRACE_FIELDS
from kharness.doors import DOORS
from kharness.orchestrator import ORCHESTRATOR_TOOLS, TOOL_SPECS, validate_arguments

from .conftest import SALES_CSV, make_harness
from .services import connect, incoming, text_message
from .test_end_to_end import FID, SCOPE_OK

# the pointer of North's revenue in the test deployment: file, version, sheet and cell
REVENUE = f"{FID}@{hashlib.sha256(SALES_CSV.encode()).hexdigest()[:8]}:Sheet1!C2"
MEMO = Catalogue.file_id_for("finance/memo.txt")


def returned(messages, tool):
    """The newest result of a tool, as the model was given it."""
    return json.loads([m.content for m in messages if m.role == "tool" and m.tool_name == tool][-1])


def call(tool, /, **arguments):
    return [(tool, arguments)]


def say(tool, words):
    """An answer written from a tool's result alone."""
    return lambda messages: words(returned(messages, tool))


READ = call("read_rows", file_id=FID, where={"region": "North"})
MARGIN = {"revenue": {"value": 1200000, "unit": "USD"}, "cost": {"value": 900000, "unit": "USD"}}
KERNEL = {
    "name": "my_margin",
    "purpose": "margin by region",
    "when_to_use": "margin questions",
    "steps": ["read the row", "call the formula"],
    "examples": [
        {"formula": "enterprise.net_margin", "inputs": {"revenue": 100, "cost": 75}, "expected": 0.25},
    ],
}
FORMULA = {
    "name": "gross_profit",
    "quantity": "gross_profit",
    "unit": "USD",
    "inputs": [{"name": "revenue", "unit": "USD", "min": 0}, {"name": "cost", "unit": "USD", "min": 0}],
    "expression": "revenue - cost",
    "tests": [{"inputs": {"revenue": 100, "cost": 75}, "expected": 25}],
}
NOTE = {"scope": "chat", "type": "preference", "content": {"preference": "short answers"}}


def first_cell(result):
    return result["rows"][0]["revenue"]


def cite(value, pointer):
    return f"{value} [[src:{pointer}]]"


def approve(h):
    (action,) = [a for a in h.actions_view(h.settings.users["sara"]) if a["state"] == "waiting"]
    outcome = h.egress.decide(h.settings.users["sara"], action["id"], True)
    assert outcome.status == OK


WRITE = call(
    "write_sheet",
    sheet="register",
    cells=[
        {"column": "item", "text": "North revenue"},
        {"column": "amount", "number": 1200000, "source": f"src:{REVENUE}"},
    ],
)

# tool -> (the model's moves, question by question; what happens before each question but the first; what to find)
# a move that is a function gets the messages the model was sent
ROUND_TRIPS = {
    "catalogue_query": (
        [[call("catalogue_query", text="revenue"), say("catalogue_query", lambda r: "In " + r[0]["path"])]],
        "In finance/sales.csv",
    ),
    "list_files": ([[call("list_files"), say("list_files", lambda r: "In " + r[1]["path"])]], "In finance/sales.csv"),
    "grep": (
        [[call("grep", pattern="1200000"), say("grep", lambda r: "It is " + cite(r[0]["value"], r[0]["pointer"]))]],
        "It is 1200000 [1]",
    ),
    "read_rows": (
        [[READ, say("read_rows", lambda r: "It is " + cite(first_cell(r)["value"], first_cell(r)["pointer"]))]],
        "It is 1200000 [1]",
    ),
    "read_span": (
        [[call("read_span", file_id=MEMO), say("read_span", lambda r: "It says: " + r["paragraphs"][0]["text"])]],
        "It says: Prices hold until spring",
    ),
    "call_formula": (
        [
            [
                call("call_formula", name="enterprise.net_margin", inputs=MARGIN),
                say("call_formula", lambda r: f"It is {r['output']} [[calc:{r['call_id']}]]"),
            ]
        ],
        "It is 0.25 [1]",
    ),
    "work_out": (
        [
            [
                READ,
                call(
                    "work_out",
                    expression="revenue / 1000",
                    inputs={"revenue": {"value": 1200000, "unit": "USD", "source": f"src:{REVENUE}"}},
                    unit="thousand USD",
                ),
                say("work_out", lambda r: f"It is {r['output']} [[own:{r['id']}]]"),
            ]
        ],
        "It is 1200.0 [1] (own working)",
    ),
    "assume": (
        [
            [
                call("assume", what="usual waste on site", value=5, unit="%", reason="common practice"),
                say("assume", lambda r: f"Usually {r['value']}% [[assume:{r['id']}]]"),
            ]
        ],
        "Usually 5% [1] (assumed)",
    ),
    "load_kernel": (
        [[call("load_kernel", name="regional_margin"), say("load_kernel", lambda r: "I will " + r["steps"][0])]],
        "I will read revenue and cost for the region",
    ),
    "propose_kernel": (
        [[call("propose_kernel", **KERNEL), say("propose_kernel", lambda r: r["name"] + ": " + r["status"])]],
        "my_margin: draft saved; waiting for the user's approval",
    ),
    "propose_formula": (
        [[call("propose_formula", **FORMULA), say("propose_formula", lambda r: r["status"])]],
        "draft staged; waiting for the user's approval",
    ),
    "save_note": (
        [[call("save_note", **NOTE), say("save_note", lambda r: "Kept: " + r["note"]["content"]["preference"])]],
        "Kept: short answers",
    ),
    "list_notes": (
        [
            [
                call("save_note", **NOTE),
                call("list_notes", scope="chat"),
                say("list_notes", lambda r: "I keep: " + r["notes"][0]["content"]["preference"]),
            ]
        ],
        "I keep: short answers",
    ),
    "update_note": (
        [
            [
                call("save_note", **NOTE),
                lambda m: call(
                    "update_note",
                    **NOTE | {"id": returned(m, "save_note")["note"]["id"], "content": {"preference": "long answers"}},
                ),
                say("update_note", lambda r: "Now: " + r["note"]["content"]["preference"]),
            ]
        ],
        "Now: long answers",
    ),
    "delete_note": (
        [
            [
                call("save_note", **NOTE),
                lambda m: call("delete_note", scope="chat", id=returned(m, "save_note")["note"]["id"]),
                say("delete_note", lambda r: "It is done: " + r["status"]),
            ]
        ],
        "It is done: note deleted",
    ),
    "spawn_workers": (
        [
            [
                call("spawn_workers", tasks=[{"task": "read North's revenue", "file_ids": [FID]}]),
                say(
                    "spawn_workers",
                    lambda r: "It is " + cite(*(r["results"][0]["values"][0][k] for k in ("value", "pointer"))),
                ),
            ]
        ],
        "It is 1200000 [1]",
    ),
    "write_memory": (
        [
            [
                call("write_memory", text="Wants North first", provenance="user_stated", retention="chat"),
                say("write_memory", lambda r: "Kept for this chat: " + r["item"]["text"]),
            ]
        ],
        "Kept for this chat: Wants North first",
    ),
    "read_memory": (
        [
            [
                READ,
                call(
                    "write_memory",
                    text=f"North's revenue is 1200000 [[src:{REVENUE}]]",
                    provenance="from_source",
                    retention="chat",
                ),
                "Kept.",
            ],
            [call("read_memory"), say("read_memory", lambda r: "You had: " + r["items"][0]["text"])],
        ],
        "You had: North's revenue is 1200000 [1]",
    ),
    "schedule_step": (
        [
            [
                call("schedule_step", at="2026-11-02T12:00:00+00:00", tool="remind", arguments={"text": "Call back"}),
                say("schedule_step", lambda r: f"It is {r['action']['state']}: {r['action']['shown']['text']}"),
            ]
        ],
        "It is ready: Call back",
    ),
    "list_actions": (
        [
            [READ, WRITE, "Please approve it."],
            [
                call("list_actions"),
                say("list_actions", lambda r: "Written: " + cite(r["spans"][1]["value"], r["spans"][1]["pointer"])),
            ],
        ],
        "Written: 1200000 [1]",
    ),
    "cancel_action": (
        [
            [
                call("schedule_step", at="2026-11-02T12:00:00+00:00", tool="remind", arguments={"text": "Call back"}),
                lambda m: call("cancel_action", id=returned(m, "schedule_step")["action"]["id"]),
                say("cancel_action", lambda r: "It is " + r["action"]["state"]),
            ]
        ],
        "It is cancelled",
    ),
    "read_messages": (
        [
            [
                call("read_messages"),
                say("read_messages", lambda r: "They need " + cite("40", r["spans"][0]["pointer"]) + " units"),
            ]
        ],
        "They need 40 [1] units",
    ),
    "send_message": (
        [
            [
                READ,
                call("send_message", to="crew", text=f"North made 1200000 [[src:{REVENUE}]] USD."),
                say("send_message", lambda r: "Sent as " + r["message_id"].split(".")[0]),
            ]
        ],
        "Sent as wamid",
    ),
    "read_sheet": (
        [
            [
                call("read_sheet", sheet="register"),
                say("read_sheet", lambda r: "Steel is " + cite(r["spans"][1]["value"], r["spans"][1]["pointer"])),
            ]
        ],
        "Steel is 4500 [1]",
    ),
    "write_sheet": (
        [
            [
                READ,
                WRITE,
                say(
                    "write_sheet",
                    lambda r: f"{r['status']}: {r['action']['shown']['changes'][0]['after']} waits for your approval",
                ),
            ],
            [
                call("list_actions"),
                say("list_actions", lambda r: f"It is {r['actions'][0]['state']}: " + r["spans"][0]["value"]),
            ],
        ],
        "It is done: North revenue",
    ),
}
WORKER = [
    READ,
    json.dumps({"values": [{"label": "revenue", "value": 1200000, "pointer": REVENUE}], "missing": []}),
]


def test_every_declared_tool_has_a_round_trip():
    assert set(ROUND_TRIPS) == set(TOOL_SPECS) == set(ORCHESTRATOR_TOOLS)
    assert set(DOORS) <= set(TOOL_SPECS)


@pytest.mark.parametrize("tool", list(ROUND_TRIPS))
def test_the_tool_is_called_run_returned_and_used_in_the_answer(deployment, monkeypatch, tool):
    turns, found = ROUND_TRIPS[tool]
    (deployment / "files" / "finance" / "memo.txt").write_text("Prices hold until spring")
    h, model, _ = make_harness(deployment, [], worker_script=list(WORKER))
    services, _ = connect(h, monkeypatch)
    if tool == "read_messages":
        assert h.receive(*incoming(text_message("m1", "We need 40 units"))) == {
            "received": 1,
            "repeated": 0,
            "refused": 0,
        }
    traced = []
    for n, moves in enumerate(turns):
        if n and DOORS.get(tool) and services.sent == [] and h.actions_view(h.settings.users["sara"]):
            approve(h)
        model.script += [SCOPE_OK, *moves]
        result = h.ask(h.settings.users["sara"], f"Question {'one' if not n else 'two'}?", "c1")
        traced += result.trace
        assert model.script == []
    assert result.answer == found
    assert result.removed == []
    assert not result.declined
    events = [t for t in traced if t["tool"] == tool]
    assert events
    assert tool in model.seen[1]["tools"]
    if tool in DOORS:
        for event in events:
            assert set(TRACE_FIELDS) <= set(event)
            assert event["by"] == BY_MODEL
        assert_contract(tool, json.loads(events[-1]["result"]))


def assert_contract(tool, result):
    assert validate_arguments(DOORS[tool].result_schema(), result, "result") == []
    assert result["status"] in STATUSES
    assert bool(result["spans"]) != bool(result.get("no_span"))
    assert all(s["kind"] in SPAN_KINDS and s["pointer"] for s in result["spans"])
