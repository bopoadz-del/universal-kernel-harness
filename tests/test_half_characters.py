"""Half a character (a lone surrogate): JSON can carry one, UTF-8 cannot. Whoever writes it, the model, the user or a
service, nothing that keeps, shows or sends text may break on it."""

import json

import pytest
from fastapi.testclient import TestClient

from kharness.api import create_app
from kharness.contract import INVALID, OK
from kharness.types import ModelResponse, ToolCall, Usage, whole_text

from .conftest import make_harness
from .services import connect, document_message, incoming, messaging_config, sheets_config, text_message
from .test_doors_contract import run, session, traces
from .test_end_to_end import SCOPE_OK

HALF = "\ud83d"
SARA = {"Authorization": "Bearer sara-token"}
OMAR = {"Authorization": "Bearer omar-token"}
PAGES = ["/api/actions", "/api/audit", "/api/conversations", "/api/conversations/c1"]


def everything_shows(h, headers=SARA):
    web = TestClient(create_app(h))
    for page in PAGES:
        got = web.get(page, headers=headers)
        assert got.status_code in (200, 404), page
        json.loads(got.content.decode())
    assert h.audit.verify()[0]
    return web


def test_only_the_half_is_replaced_wherever_it_stands():
    whole = {"a": ["\N{GRINNING FACE} é", 5, None, True], "b": {"c": "x"}}
    assert whole_text(whole) == whole
    assert whole_text({HALF: [f"x{HALF}y", {"k": HALF}], "n": 1.5}) == {"?": ["x?y", {"k": "?"}], "n": 1.5}


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("send_message", {"to": "crew", "text": f"On our way {HALF}"}),
        ("send_message", {"to": f"crew{HALF}", "text": "On our way"}),
        ("write_sheet", {"sheet": "register", "cells": [{"column": "item", "text": f"sand {HALF}"}]}),
        ("write_memory", {"text": f"Likes {HALF}", "provenance": "user_stated", "retention": "chat"}),
        ("schedule_step", {"at": "2026-11-03T09:00:00+00:00", "tool": "remind", "arguments": {"text": f"Call {HALF}"}}),
        ("cancel_action", {"id": f"act_{HALF}"}),
        ("read_messages", {"sender": HALF}),
        ("read_sheet", {"sheet": HALF}),
    ],
)
def test_a_tool_is_not_carried_out_with_one_and_says_why(deployment, monkeypatch, tool, arguments):
    h, _, _ = make_harness(deployment, [])
    services, _ = connect(h, monkeypatch, messaging_config(consent="user"))
    out = run(session(h), tool, **arguments)
    assert out["status"] == INVALID
    assert "half of a character" in out["reason"]
    assert (services.requests, h.actions_view(h.settings.users["sara"])) == ([], [])
    assert h.memory.items("sara", "c1") == []
    (event,) = traces(h)
    assert event["arguments"] == whole_text(arguments)
    everything_shows(h)


def test_a_tool_that_is_no_door_refuses_it_as_well(deployment):
    h, _, _ = make_harness(deployment, [])
    s = session(h)
    assert "half of a character" in run(s, "grep", pattern=HALF)["error"]
    note = {"scope": "chat", "type": "preference", "content": {"text": HALF}}
    assert "error" in run(s, "write_note", **note)
    assert HALF not in json.dumps(s.trace, ensure_ascii=False)


def test_a_turn_full_of_them_is_answered_kept_and_shown(deployment, monkeypatch):
    """In the question, in the tool's name and arguments, in the reply, and in what the provider wants back."""
    h, model, _ = make_harness(deployment, [])
    connect(h, monkeypatch, messaging_config(consent="user"))
    calls = [
        ToolCall(f"c{HALF}", "send_message", {"to": "crew", "text": HALF}),
        ToolCall("c2", f"send{HALF}", {"text": HALF}),
    ]
    asked = ModelResponse(
        f"Sending {HALF}",
        calls,
        Usage(10, 5),
        "big-model",
        "scripted",
        provider_blocks=[{"type": "text", "text": f"Sending {HALF}"}],
        provider_kind="scripted",
        replay={"reasoning": f"hm {HALF}"},
    )
    model.script += [SCOPE_OK, asked, f"Not sent {HALF}."]
    web = TestClient(create_app(h))
    body = json.dumps({"question": f"Tell them {HALF}", "conversation_id": "c1"})  # as \ud83d, which is good JSON
    got = web.post("/api/ask", headers=SARA | {"content-type": "application/json"}, content=body)
    assert (got.status_code, got.json()["answer"]) == (200, "Not sent ?.")
    for call in model.seen:  # every message went to the provider in a form that can be sent
        for m in call["messages"]:
            json.dumps(vars(m), default=vars, ensure_ascii=False).encode()
    web = everything_shows(h)
    turn = web.get("/api/conversations/c1", headers=SARA).json()["turns"][0]
    assert (turn["question"], turn["answer"]) == ("Tell them ?", "Not sent ?.")


@pytest.mark.parametrize("kept", [True, False])
def test_a_question_reaches_the_model_whole_in_a_chat_and_on_its_own(deployment, kept):
    h, model, _ = make_harness(deployment, [SCOPE_OK, f"Hello {HALF}"])
    sara, question = h.settings.users["sara"], f"Hi {HALF}"
    assert (h.ask(sara, question, "c1") if kept else h.ask_once(sara, question)).answer == "Hello ?"
    assert model.seen[1]["messages"][-1].content.endswith("Hi ?")


def test_a_received_message_and_its_attachment_are_kept_and_shown(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    services, _ = connect(h, monkeypatch)
    services.media["900"] = b"a,b\n1,2\n"
    delivery = incoming(text_message(f"m1{HALF}", f"Bring sand {HALF}"), document_message("m2", "900", f"a{HALF}.csv"))
    assert h.receive(*delivery)["received"] == 2
    assert h.receive(*delivery)["repeated"] == 2
    first, second = run(session(h), "read_messages")["messages"]
    assert first["body"] == "Bring sand ?"
    assert second["attachments"][0]["path"].startswith("uploads/sara/a_-")
    everything_shows(h)
    assert TestClient(create_app(h)).get("/api/files", headers=SARA).status_code == 200


def test_a_cell_that_holds_one_is_read_and_may_be_written_over(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    services, _ = connect(h, monkeypatch, sheets=sheets_config())
    services.grid[1][0] = f"steel {HALF}"
    s = session(h)
    assert h.sheets.provider.rows("book1/Tab one", 2, 1, 4) == [["steel ?", 4500, "2026-10-01", False]]
    assert run(s, "read_sheet", sheet="register")["spans"][0]["value"] == "steel ?"
    out = run(s, "write_sheet", sheet="register", row=2, cells=[{"column": "paid", "boolean": True}])
    everything_shows(h)
    assert h.egress.decide(h.settings.users["sara"], out["action"]["id"], True).status == OK
    everything_shows(h)


def test_what_an_admin_or_a_user_types_into_a_form_is_kept_whole(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    connect(h, monkeypatch, messaging_config(consent="user"))
    web = TestClient(create_app(h))
    as_json = {"content-type": "application/json"}
    new = json.dumps({"id": "zoe", "name": f"Zoe {HALF}", "groups": []})
    assert web.post("/api/admin/users", headers=OMAR | as_json, content=new).status_code == 200
    people = web.get("/api/admin/users", headers=OMAR).json()
    assert "Zoe ?" in [p["name"] for p in people]
    wrong = json.dumps({"id": "zoe", "name": {"is": HALF}})
    assert web.post("/api/admin/users", headers=OMAR | as_json, content=wrong).status_code == 422
    action = run(session(h), "send_message", to="crew", text="Hello")["action"]["id"]
    answer = json.dumps({"approve": True, "device_proof": HALF})
    done = web.post(f"/api/actions/{action}/decide", headers=SARA | as_json, content=answer)
    assert done.status_code == 200


def test_a_record_of_an_earlier_release_that_holds_one_is_still_shown(deployment):
    h, _, _ = make_harness(deployment, [])
    h.audit.append("answer", {"user": "sara", "question": HALF})
    web = everything_shows(h)
    assert web.get("/api/audit", headers=SARA).json()[-1]["record"]["question"] == "?"
