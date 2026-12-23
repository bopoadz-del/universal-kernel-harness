"""The contract of the doors: schemas in and out, spans or the reason there is none, the trace, and every refusal."""

import json
import re
from pathlib import Path

import pytest

from kharness.config import ConfigError, MessagingSpec, ScheduleSpec, SpreadsheetSpec
from kharness.contract import (
    DENIED,
    FAILED,
    INVALID,
    OK,
    STATUSES,
    TRACE_FIELDS,
    UNKNOWN,
    UNSUPPORTED,
    Outcome,
    Refusal,
    Span,
)
from kharness.doors import DOORS
from kharness.harness import build_messaging, build_sheets
from kharness.orchestrator import TOOL_SPECS, Session, validate_arguments
from kharness.types import ToolCall

from .conftest import make_harness
from .services import SECRETS, connect, messaging_config, sheets_config
from .test_end_to_end import FID, SCOPE_OK


def session(h, user="sara", conversation="c1"):
    return h.session(h.settings.users[user], conversation)


def run(s: Session, tool, /, **arguments):
    """One call through the loop's own way of running a tool: what the model would be given back."""
    return json.loads(s.run_tool(ToolCall("call-1", tool, arguments), list(TOOL_SPECS)))


def traces(h):
    return [e["record"] for e in h.audit.tail(1000) if e["kind"] == "trace"]


def rows(h, kind):
    return [e["record"] for e in h.audit.tail(1000) if e["kind"] == kind]


# ---------- schemas ----------
@pytest.mark.parametrize("tool", list(DOORS))
def test_what_the_model_is_given_is_generated_from_the_one_declaration(tool):
    door = DOORS[tool]
    spec = TOOL_SPECS[tool]
    assert spec == door.spec()
    assert spec.parameters["type"] == "object"
    assert list(spec.parameters["properties"]) == [f.name for f in door.arguments]
    assert spec.parameters["required"] == [f.name for f in door.arguments if f.required]
    out = door.result_schema()
    assert {"status", "spans"} <= set(out["required"])
    assert out["properties"]["status"]["enum"] == list(STATUSES)
    assert "no_span" in out["properties"]


def test_the_schemas_do_not_depend_on_what_is_connected_or_asked(deployment, monkeypatch):
    before = json.dumps({n: s.parameters for n, s in TOOL_SPECS.items()})
    h, _, _ = make_harness(deployment, [])
    connect(h, monkeypatch)
    s = session(h)
    s.question = "anything at all"
    assert json.dumps({n: s.parameters for n, s in TOOL_SPECS.items()}) == before


def test_no_word_of_a_provider_is_in_a_schema_a_result_a_trace_or_a_stored_record(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    connect(h, monkeypatch)
    s = session(h)
    run(s, "send_message", to="crew", text="On our way")
    run(s, "read_sheet", sheet="register")
    run(s, "write_sheet", sheet="register", cells=[{"column": "item", "text": "sand"}])
    run(s, "list_actions")
    seen = json.dumps({n: [s.description, s.parameters] for n, s in TOOL_SPECS.items()}) + json.dumps(s.trace)
    seen += (h.state_dir / "audit.jsonl").read_text()
    seen += "".join(p.read_text() for p in (h.state_dir / "actions").rglob("*.json"))
    for word in ("whatsapp", "google", "phone_number", "spreadsheet_id", "book1", "valueInput", "messaging_product"):
        assert word not in seen
    for secret in SECRETS.values():
        assert secret not in seen


@pytest.mark.parametrize(
    ("tool", "arguments", "says"),
    [
        ("write_memory", {"text": "x", "provenance": "guess", "retention": "chat"}, "provenance must be one of"),
        ("write_memory", {"text": "x", "provenance": "user_stated", "retention": "ever"}, "retention must be one of"),
        ("write_memory", {"text": "x"}, "provenance is required"),
        ("read_memory", {"scope": "all"}, "scope is not a known argument"),
        ("schedule_step", {"at": "x", "tool": "delete_note", "arguments": {}}, "tool must be one of"),
        ("cancel_action", {}, "id is required"),
        ("read_messages", {"limit": "5"}, "limit must be a JSON integer"),
        ("send_message", {"to": "crew", "text": "x", "message_id": "m9"}, "message_id is not a known argument"),
        ("read_sheet", {"sheet": 1}, "sheet must be a JSON string"),
        ("write_sheet", {"sheet": "register", "cells": [{"text": "x"}]}, "column is required"),
        ("write_sheet", {"sheet": "register", "cells": "steel, 5"}, "cells must be a JSON array"),
        ("list_actions", {"all": True}, "all is not a known argument"),
    ],
)
def test_arguments_outside_the_schema_are_refused_and_nothing_is_done(deployment, monkeypatch, tool, arguments, says):
    h, _, _ = make_harness(deployment, [])
    services, _ = connect(h, monkeypatch)
    out = run(session(h), tool, **arguments)
    assert out["status"] == INVALID
    assert says in out["reason"]
    assert out["spans"] == []
    assert out["no_span"]
    assert services.requests == []


def test_a_result_has_spans_or_a_reason_and_never_neither_or_both():
    span = Span("p", "row", 1, {})
    assert Outcome(OK, spans=[span]).result()["spans"]
    assert Outcome(OK, no_span="why").result()["no_span"] == "why"
    with pytest.raises(ValueError, match="never both"):
        Outcome(OK).result()
    with pytest.raises(ValueError, match="never both"):
        Outcome(OK, spans=[span], no_span="why").result()
    with pytest.raises(ValueError, match="no status"):
        Outcome("DONE", no_span="why").result()


def test_a_tool_that_breaks_its_own_contract_is_an_error_not_an_answer(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    s = session(h)
    monkeypatch.setattr(s, "_d_read_memory", lambda: Outcome(OK, {"secret_field": 1}, no_span="x"), raising=False)
    with pytest.raises(RuntimeError, match="secret_field is not a known argument"):
        run(s, "read_memory")


# ---------- the trace ----------
def test_every_execution_leaves_one_trace_event_with_all_its_fields(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    connect(h, monkeypatch)
    s = session(h)
    calls = [
        ("write_memory", {"text": "short", "provenance": "user_stated", "retention": "chat"}, OK),
        ("read_memory", {}, OK),
        ("schedule_step", {"at": h.now.after(hours=1), "tool": "remind", "arguments": {"text": "x"}}, OK),
        ("list_actions", {}, OK),
        ("cancel_action", {"id": "act_none"}, INVALID),
        ("read_messages", {}, OK),
        ("send_message", {"to": "crew", "text": "Hello"}, OK),
        ("send_message", {"to": "+15550109999", "text": "Hello"}, DENIED),
        ("read_sheet", {"sheet": "register"}, OK),
        ("write_sheet", {"sheet": "register", "cells": [{"column": "item", "text": "sand"}]}, DENIED),
    ]
    for tool, arguments, status in calls:
        assert run(s, tool, **arguments)["status"] == status
    kept = traces(h)
    assert [(t["tool"], t["arguments"], t["status"]) for t in kept] == calls
    for event in kept:
        assert set(TRACE_FIELDS) <= set(event)
        assert (event["user"], event["conversation"], event["turn"]) == ("sara", "c1", s.turn_id)
        assert event["at"] == h.now.at.isoformat()
        assert event["seconds"] >= 0
        assert json.loads(event["result"])["status"] == event["status"]
        assert event["consent"]["decision"]
    decisions = [t["consent"]["decision"] for t in kept]
    assert decisions == [
        "not_applicable",
        "not_applicable",
        "not_required",
        "not_applicable",
        "not_applicable",
        "not_applicable",
        "not_required",
        "denied",
        "not_applicable",
        "missing",
    ]
    assert h.audit.verify()[0]


# ---------- fail closed ----------
CONNECTED_ONLY = {
    "read_messages": {},
    "send_message": {"to": "crew", "text": "Hello"},
    "read_sheet": {"sheet": "register"},
    "write_sheet": {"sheet": "register", "cells": [{"column": "item", "text": "sand"}]},
}


@pytest.mark.parametrize("tool", list(CONNECTED_ONLY))
def test_without_a_service_the_tool_is_not_offered_and_says_which_setting_is_missing(deployment, tool):
    h, _, _ = make_harness(deployment, [])
    s = session(h)
    assert tool not in s.offered()
    out = run(s, tool, **CONNECTED_ONLY[tool])
    assert out["status"] == UNSUPPORTED
    assert repr(DOORS[tool].capability) in out["reason"]
    assert out["spans"] == []


@pytest.mark.parametrize("tool", list(CONNECTED_ONLY))
def test_a_secret_that_went_missing_is_named_and_nothing_is_sent(deployment, monkeypatch, tool):
    h, _, _ = make_harness(deployment, [])
    services, _ = connect(h, monkeypatch)
    name = "MSG_TOKEN" if DOORS[tool].capability == "messaging" else "SHEET_REFRESH"
    monkeypatch.delenv(name)
    assert tool in session(h).offered()
    out = run(session(h), tool, **CONNECTED_ONLY[tool])
    assert out["status"] == UNSUPPORTED
    assert name in out["reason"]
    assert services.requests == []


@pytest.mark.parametrize(
    ("build", "spec", "config", "says"),
    [
        (build_messaging, MessagingSpec, messaging_config(provider="carrier_pigeon"), "UNSUPPORTED: 'carrier_pigeon'"),
        (build_sheets, SpreadsheetSpec, sheets_config(provider="abacus"), "UNSUPPORTED: 'abacus'"),
        (build_messaging, MessagingSpec, messaging_config(settings={}), "messaging.settings.base_url"),
        (build_sheets, SpreadsheetSpec, sheets_config(settings={}), "spreadsheet.settings.token_url"),
    ],
)
def test_an_unknown_provider_or_a_missing_setting_stops_the_boot_by_name(monkeypatch, build, spec, config, says):
    for name, value in SECRETS.items():
        monkeypatch.setenv(name, value)
    args = (["sara"],) if build is build_messaging else ()
    with pytest.raises(ConfigError, match=says):
        build(spec.model_validate(config), *args)


@pytest.mark.parametrize("name", ["MSG_TOKEN", "MSG_SECRET", "MSG_VERIFY", "SHEET_ID", "SHEET_SECRET", "SHEET_REFRESH"])
def test_a_secret_missing_at_boot_is_named(monkeypatch, name):
    for n, value in SECRETS.items():
        monkeypatch.setenv(n, value)
    monkeypatch.setenv(name, "")
    messaging, sheets = (
        MessagingSpec.model_validate(messaging_config()),
        SpreadsheetSpec.model_validate(sheets_config()),
    )
    build = (lambda: build_messaging(messaging, ["sara"])) if name.startswith("MSG") else (lambda: build_sheets(sheets))
    with pytest.raises(ConfigError, match=f"not set: {name}"):
        build()


def test_a_scope_nobody_declared_is_refused(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    services, _ = connect(h, monkeypatch)
    for user, sheet in (("sara", "ledger"), ("omar", "register")):  # unknown, and one of a group he is not in
        out = run(session(h, user), "read_sheet", sheet=sheet)
        assert (out["status"], "not an allowed sheet" in out["reason"]) == (DENIED, True)
        out = run(session(h, user), "write_sheet", sheet=sheet, cells=[{"column": "item", "text": "x"}])
        assert (out["status"], "not an allowed sheet" in out["reason"]) == (DENIED, True)
    assert services.requests == []
    with pytest.raises(Refusal, match="no outward action"):
        h.door_for("read_rows")


@pytest.mark.parametrize(
    ("status", "state"), [(400, FAILED), (403, FAILED), (429, FAILED), (500, UNKNOWN), (503, UNKNOWN), (408, UNKNOWN)]
)
def test_a_send_that_did_not_succeed_is_never_reported_as_one_and_never_repeated(
    deployment, monkeypatch, status, state
):
    h, _, _ = make_harness(deployment, [])
    services, _ = connect(h, monkeypatch)
    services.break_next(status, on="/messages$")
    s = session(h)
    out = run(s, "send_message", to="crew", text="Hello")
    assert out["status"] == state
    assert "message_id" not in out
    assert services.sent == []
    assert len(services.requests) == 1
    assert run(s, "read_rows", file_id=FID)["rows"]  # the turn goes on


def test_an_accepted_message_without_an_id_is_unknown_and_no_id_is_made_up(deployment, monkeypatch):
    import httpx

    h, _, _ = make_harness(deployment, [])
    services, _ = connect(h, monkeypatch)
    for answer in ({}, {"messages": []}, {"messages": [{"id": ""}]}, {"messages": [{"id": 7}]}):
        services.break_next(httpx.Response(200, json=answer))
        out = run(session(h), "send_message", to="crew", text="Hello")
        assert out["status"] == UNKNOWN
        assert "message_id" not in out


def test_validate_arguments_checks_a_declared_list_of_values():
    schema = {"type": "object", "properties": {"a": {"type": "string", "enum": ["x", "y"]}}, "required": []}
    assert validate_arguments(schema, {"a": "x"}) == []
    assert validate_arguments(schema, {"a": "z"}) == ["arguments.a must be one of x, y; got 'z'"]


def test_the_readmes_example_is_a_config_both_services_accept(monkeypatch):
    blocks = re.findall(r"```json\n(.*?)```", Path("README.md").read_text(encoding="utf-8"), re.S)
    example = json.loads("{" + next(b for b in blocks if b.startswith('"messaging"')) + "}")
    assert set(example) == {"messaging", "spreadsheet", "schedule"}
    for name in re.findall(r'_env": "(\w+)"', json.dumps(example)):
        monkeypatch.setenv(name, "value")
    door = build_messaging(MessagingSpec.model_validate(example["messaging"]), ["admin"])
    assert [d.name for d in door.destinations] == ["site-team"]
    assert list(build_sheets(SpreadsheetSpec.model_validate(example["spreadsheet"])).sheets) == ["register"]
    ScheduleSpec.model_validate_json(json.dumps(example["schedule"]))


def test_a_turns_model_is_offered_only_what_something_stands_behind(deployment, monkeypatch):
    h, model, _ = make_harness(deployment, [])
    needs = {t: d.capability for t, d in DOORS.items() if d.capability in ("messaging", "spreadsheet")}
    assert set(needs.values()) == {"messaging", "spreadsheet"}
    sara = h.settings.users["sara"]
    for connected in (False, True):
        if connected:
            connect(h, monkeypatch)
        model.script += [SCOPE_OK, "Hello."]
        h.ask(sara, "Hello", "c1")
        offered = set(model.seen[-1]["tools"])
        assert set(DOORS) - set(needs) <= offered
        assert set(needs) & offered == (set(needs) if connected else set())
