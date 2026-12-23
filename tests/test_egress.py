"""The egress gate: allowlist and consent before anything goes out, at most once, and every refusal on record."""

import json
import logging
import threading

import httpx
import pytest
from fastapi.testclient import TestClient

from kharness import egress
from kharness.api import create_app
from kharness.config import ConfigError, HarnessConfig, UserSpec, check_device_key
from kharness.contract import DENIED, FAILED, OK, UNKNOWN, Refusal
from kharness.egress import device_proof
from kharness.harness import Limits
from kharness.logs import configure_logging
from kharness.people import hash_token
from kharness.state import read_or_set_aside

from .conftest import make_harness
from .services import CREW, SECRETS, connect, document_message, incoming, messaging_config, sheets_config
from .test_conformance import REVENUE
from .test_doors_contract import rows, run, session, traces
from .test_end_to_end import FID, HR

HELLO = {"to": "crew", "text": "On our way"}


def with_consent(level):
    return messaging_config(consent=level)


def give_device(h, user="sara", env="DEVICE_KEY"):
    h.settings.users[user].device_key_env = env


def waiting(h, user="sara"):
    return [a for a in h.actions_view(h.settings.users[user]) if a["state"] == "waiting"]


# ---------- the allowlist ----------
@pytest.mark.parametrize("to", ["+15550100009", "somebody", "", "office", "+15550100002", "crew "])
def test_a_destination_that_is_not_allowed_is_denied_before_anything_is_sent(deployment, monkeypatch, to):
    h, _, _ = make_harness(deployment, [])
    services, _ = connect(h, monkeypatch)
    out = run(session(h), "send_message", to=to, text="Hello")  # "office" is only for another group
    assert out["status"] == DENIED
    assert "allowed: crew" in out["reason"]
    assert services.requests == []
    (row,) = rows(h, "egress_denied")
    assert (row["user"], row["tool"], row["status"], row["reason"]) == ("sara", "send_message", DENIED, out["reason"])
    (event,) = traces(h)
    assert event["consent"] == {"decision": "denied", "reason": out["reason"]}


@pytest.mark.parametrize("to", ["crew", CREW, "+1 (555) 010-0001", "0015550100001"])
def test_an_allowed_destination_gets_exactly_the_text(deployment, monkeypatch, to):
    h, _, _ = make_harness(deployment, [])
    services, _ = connect(h, monkeypatch)
    out = run(session(h), "send_message", to=to, text="On our way")
    assert (out["status"], out["message_id"]) == (OK, "wamid.1")
    (sent,) = services.sent
    assert (sent["to"], sent["text"]["body"]) == (CREW, "On our way")
    assert traces(h)[0]["consent"] == {"decision": "not_required", "policy": "none"}


# ---------- what goes out ----------
@pytest.mark.parametrize("text", ["Revenue is 1,200,001 USD", "It doubled", "Pay 5 [[src:nowhere]]", "5 [[memory:m]]"])
def test_a_figure_without_a_verified_source_does_not_go_out(deployment, monkeypatch, text):
    h, _, _ = make_harness(deployment, [])
    services, _ = connect(h, monkeypatch)
    out = run(session(h), "send_message", to="crew", text=text)
    assert out["status"] == DENIED
    assert "no verified source" in out["reason"]
    assert services.requests == []


def test_a_verified_figure_goes_out_without_its_tag_and_one_the_user_stated_needs_none(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    services, _ = connect(h, monkeypatch)
    s = session(h)
    s.question = "Tell the crew we need 12 days"
    cell = run(s, "read_rows", file_id=FID, where={"region": "South"})["rows"][0]["revenue"]
    text = f"South made 800,000 [[src:{cell['pointer']}]] USD, and we need 12 days."
    assert run(s, "send_message", to="crew", text=text)["status"] == OK
    assert services.sent[0]["text"]["body"] == "South made 800,000 USD, and we need 12 days."


def test_text_over_the_services_limit_is_refused(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    services, _ = connect(h, monkeypatch)
    assert run(session(h), "send_message", to="crew", text="a" * 4097)["status"] == "INVALID"
    assert run(session(h), "send_message", to="crew", text="a" * 4096)["status"] == OK
    assert len(services.sent) == 1


def test_what_rests_on_data_the_service_may_not_receive_stays_inside(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    services, _ = connect(h, monkeypatch)
    s = session(h, "omar")
    run(s, "read_rows", file_id=HR)  # restricted
    out = run(s, "send_message", to="crew", text="The salaries are ready")
    assert out["status"] == DENIED
    assert "restricted" in out["reason"]
    assert services.sent == []
    assert run(session(h, "omar"), "send_message", to="crew", text="The salaries are ready")["status"] == OK


def test_nobody_is_asked_to_approve_what_the_service_may_not_receive(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    connect(h, monkeypatch, with_consent("user"))
    s = session(h, "omar")
    run(s, "read_rows", file_id=HR)
    out = run(s, "send_message", to="crew", text="The salaries are ready")
    assert (out["status"], "restricted" in out["reason"], "action" in out) == (DENIED, True, False)
    assert waiting(h, "omar") == []


# ---------- consent ----------
def test_missing_consent_blocks_the_call_shows_the_action_and_writes_a_row(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    services, clock = connect(h, monkeypatch, with_consent("user"))
    out = run(session(h), "send_message", **HELLO)
    assert out["status"] == DENIED
    assert out["action"]["state"] == "waiting"
    assert out["action"]["shown"] == {"to": f"crew ({CREW})", "text": "On our way"}
    assert services.requests == []
    (row,) = rows(h, "egress_denied")
    assert row["action"] == out["action"]["id"]
    assert traces(h)[0]["consent"] == {"decision": "missing", "policy": "user"}

    outcome = h.egress.decide(h.settings.users["sara"], out["action"]["id"], True)
    assert outcome.status == OK
    assert len(services.sent) == 1
    event = traces(h)[-1]
    assert (event["call"], event["by"], event["status"]) == (out["action"]["id"], "approval", OK)
    consent = event["consent"]
    assert (consent["decision"], consent["policy"], consent["by"], consent["channel"]) == (
        "granted",
        "user",
        "sara",
        "remote",
    )
    assert consent["at"] == clock.at.isoformat()
    assert len(rows(h, "action_approved")) == 1


def test_asking_again_while_it_waits_is_the_same_action(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    connect(h, monkeypatch, with_consent("user"))
    first = run(session(h), "send_message", **HELLO)["action"]["id"]
    assert run(session(h), "send_message", **HELLO)["action"]["id"] == first
    assert run(session(h), "send_message", to="crew", text="Late")["action"]["id"] != first
    assert run(session(h, conversation="c2"), "send_message", **HELLO)["action"]["id"] != first


def test_an_approval_counts_once_for_its_owner_and_only_in_time(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    services, clock = connect(h, monkeypatch, with_consent("user"))
    sara, omar = h.settings.users["sara"], h.settings.users["omar"]
    one, two = (
        run(session(h), "send_message", to="crew", text=t)["action"]["id"] for t in ("On our way", "Almost there")
    )
    with pytest.raises(LookupError, match="no such action"):
        h.egress.decide(omar, one, True)
    assert h.egress.decide(sara, one, True).status == OK
    with pytest.raises(LookupError, match="it is done"):
        h.egress.decide(sara, one, True)
    clock.move(days=1, seconds=1)
    with pytest.raises(LookupError, match="waited too long"):
        h.egress.decide(sara, two, True)
    assert len(services.sent) == 1


def test_a_declined_action_is_never_sent(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    services, _ = connect(h, monkeypatch, with_consent("user"))
    action = run(session(h), "send_message", **HELLO)["action"]["id"]
    outcome = h.egress.decide(h.settings.users["sara"], action, False)
    assert (outcome.status, outcome.consent["decision"]) == (DENIED, "declined")
    with pytest.raises(LookupError, match="it is declined"):
        h.egress.decide(h.settings.users["sara"], action, True)
    assert h.egress.fire(action, "approval") is None
    assert services.sent == []
    assert run(session(h), "send_message", **HELLO)["action"]["id"] != action  # it may be asked for again


def test_where_the_policy_asks_for_the_device_a_remote_approval_is_rejected(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    services, _ = connect(h, monkeypatch, with_consent("device"))
    give_device(h)
    sara = h.settings.users["sara"]
    run(session(h), "send_message", **HELLO)
    (action,) = waiting(h)
    other = device_proof("another device's key", action["id"], action["digest"])
    of_another_action = device_proof(SECRETS["DEVICE_KEY"], "act_other", action["digest"])
    for proof in (None, "", "yes", other, of_another_action):
        with pytest.raises(Refusal, match="only be approved from the user's own device"):
            h.egress.decide(sara, action["id"], True, proof)
    assert services.sent == []
    assert [r["channel"] for r in rows(h, "approval_rejected")] == ["remote"] * 5
    proof = device_proof(SECRETS["DEVICE_KEY"], action["id"], action["digest"])
    assert h.egress.decide(sara, action["id"], True, proof).status == OK
    assert traces(h)[-1]["consent"]["channel"] == "device"
    assert len(services.sent) == 1
    assert SECRETS["DEVICE_KEY"] not in (h.state_dir / "audit.jsonl").read_text()


def test_a_user_without_a_device_key_can_never_approve_and_the_setting_is_named(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    connect(h, monkeypatch, with_consent("device"))
    run(session(h), "send_message", **HELLO)
    (action,) = waiting(h)
    with pytest.raises(Refusal, match="device_key_env"):
        h.egress.decide(h.settings.users["sara"], action["id"], True, device_proof("", action["id"], action["digest"]))


def test_the_approval_through_the_api_is_remote_unless_the_device_signed_it(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    services, _ = connect(h, monkeypatch, with_consent("device"))
    give_device(h)
    web = TestClient(create_app(h))
    auth = {"Authorization": "Bearer sara-token"}
    run(session(h), "send_message", **HELLO)
    (action,) = web.get("/api/actions", headers=auth).json()
    assert web.get("/api/actions", headers={"Authorization": "Bearer omar-token"}).json() == []
    path = f"/api/actions/{action['id']}/decide"
    refused = web.post(path, headers=auth, json={"approve": True})
    assert (refused.status_code, refused.json()["detail"]["status"]) == (403, DENIED)
    assert web.post(path, json={"approve": True}).status_code == 401
    assert web.post(path, headers={"Authorization": "Bearer omar-token"}, json={"approve": True}).status_code == 404
    proof = device_proof(SECRETS["DEVICE_KEY"], action["id"], action["digest"])
    done = web.post(path, headers=auth, json={"approve": True, "device_proof": proof}).json()
    assert (done["approved"], done["outcome"]["status"]) == (True, OK)
    assert web.post(path, headers=auth, json={"approve": True, "device_proof": proof}).status_code == 404
    assert len(services.sent) == 1


def test_an_action_can_be_cancelled_through_the_api_while_it_waits(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    connect(h, monkeypatch, with_consent("user"))
    web = TestClient(create_app(h))
    auth = {"Authorization": "Bearer sara-token"}
    action = run(session(h), "send_message", **HELLO)["action"]["id"]
    assert web.post(f"/api/actions/{action}/cancel", headers=auth).json() == {"id": action, "state": "cancelled"}
    assert web.post(f"/api/actions/{action}/cancel", headers=auth).status_code == 404
    assert web.post(f"/api/actions/{action}/decide", headers=auth, json={"approve": True}).status_code == 404


# ---------- between the approval and the act ----------
def approve(h, action_id):
    return h.egress.decide(h.settings.users["sara"], action_id, True)


@pytest.mark.parametrize("change", ["destination gone", "class raised", "file gone", "stricter policy", "tampered"])
def test_everything_that_may_have_changed_is_checked_again(deployment, monkeypatch, change):
    h, _, _ = make_harness(deployment, [])
    services, _ = connect(h, monkeypatch, with_consent("user"))
    give_device(h)
    s = session(h)
    run(s, "read_rows", file_id=FID)
    action = run(s, "send_message", **HELLO)["action"]["id"]
    if change == "destination gone":
        h.messaging.destinations = [d for d in h.messaging.destinations if d.name != "crew"]
    elif change == "class raised":
        monkeypatch.setattr(h.catalogue.entries[FID], "data_class", "restricted")
    elif change == "file gone":
        h.settings.users["sara"].groups.clear()
    elif change == "stricter policy":
        h.messaging.consent = "device"
    else:
        store, real = h.egress.store, h.egress.store.get

        def other_digest(action_id):
            a = real(action_id)
            if a is not None and a.state == "ready":
                a.consent = a.consent | {"digest": "of something else"}
            return a

        monkeypatch.setattr(store, "get", other_digest)
    outcome = approve(h, action)
    assert outcome.status == DENIED
    assert outcome.fields["reason"]
    assert services.sent == []
    assert rows(h, "egress_denied")[-1]["reason"] == outcome.fields["reason"]
    assert traces(h)[-1]["status"] == DENIED


def test_an_outcome_nobody_knows_is_kept_as_that_and_not_repeated(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    services, _ = connect(h, monkeypatch, with_consent("user"))
    for error, status in (
        (httpx.ReadTimeout("slow"), UNKNOWN),
        (httpx.RemoteProtocolError("cut"), UNKNOWN),
        (httpx.ConnectError("no route"), FAILED),
    ):
        action = run(session(h), "send_message", **HELLO)["action"]["id"]
        services.break_next(error)
        before = len(services.requests)
        assert approve(h, action).status == status
        assert len(services.requests) == before + 1
        assert h.egress.fire(action, "approval") is None
    assert services.sent == []


def test_a_crash_in_the_middle_ends_unknown_and_is_not_repeated(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    services, clock = connect(h, monkeypatch, with_consent("user"))
    action = run(session(h), "send_message", **HELLO)["action"]["id"]
    services.break_next(KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        approve(h, action)
    assert h.egress.store.get(action).state == "unknown"

    # the same, but the process was gone at once: the next one finds the action started
    action = run(session(h), "send_message", **HELLO)["action"]["id"]
    monkeypatch.setattr(h.egress, "_finish", lambda *_: None)
    approve(h, action)
    monkeypatch.undo()
    for name, value in SECRETS.items():
        monkeypatch.setenv(name, value)
    assert h.egress.store.get(action).state == "started"
    h.scheduler.run_due()
    assert h.egress.store.get(action).state == "started"  # it may still be under way
    clock.move(minutes=16)
    h.scheduler.run_due()
    assert h.egress.store.get(action).state == "unknown"
    assert traces(h)[-1]["status"] == UNKNOWN
    assert len(services.sent) == 1


def test_an_action_no_server_got_to_ends_failed(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    services, clock = connect(h, monkeypatch, with_consent("user"))
    action = run(session(h), "send_message", **HELLO)["action"]["id"]
    monkeypatch.setattr(h.egress, "carry_out", lambda *_: None)
    approve(h, action)
    clock.move(minutes=16)
    h.egress.settle()
    assert (h.egress.store.get(action).state, traces(h)[-1]["status"]) == ("failed", FAILED)
    assert services.sent == []


def test_two_at_once_send_once(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    services, _ = connect(h, monkeypatch, with_consent("user"))
    action = run(session(h), "send_message", **HELLO)["action"]["id"]
    monkeypatch.setattr(h.egress, "carry_out", lambda *_: None)
    approve(h, action)
    start = threading.Barrier(8)
    outcomes = []

    def go():
        start.wait()
        outcomes.append(h.egress.fire(action, "approval"))

    threads = [threading.Thread(target=go) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(services.sent) == 1
    assert [o.status for o in outcomes if o is not None] == [OK]


# ---------- the store ----------
def test_a_user_can_only_have_so_many_open_actions(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [], limits=Limits(max_open_actions=2))
    connect(h, monkeypatch, with_consent("user"))
    for text in ("a", "b"):
        assert run(session(h), "send_message", to="crew", text=text)["action"]
    out = run(session(h), "send_message", to="crew", text="c")
    assert out["status"] == DENIED
    assert "the most one user may have" in out["reason"]
    assert run(session(h, "omar"), "send_message", to="crew", text="c")["action"]


def test_ended_actions_go_after_their_time_and_an_unreadable_one_is_moved_aside(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    _, clock = connect(h, monkeypatch)
    run(session(h), "send_message", **HELLO)
    assert [a["state"] for a in h.actions_view(h.settings.users["sara"])] == ["done"]
    h.egress.settle()
    clock.move(days=91)
    h.egress.settle()
    assert h.actions_view(h.settings.users["sara"]) == []
    connect(h, monkeypatch, with_consent("user"))
    run(session(h), "send_message", **HELLO)
    path = next((h.state_dir / "actions" / "open").glob("*.json"))
    path.write_text("{ torn")
    assert waiting(h) == []
    assert [p.suffix for p in (h.state_dir / "actions" / "open").iterdir()] == [".corrupt"]


def test_what_an_action_holds_is_hidden_once_its_user_may_not_read_the_file_behind_it(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    connect(h, monkeypatch)
    s = session(h)
    run(s, "read_rows", file_id=FID)
    run(s, "send_message", **HELLO)
    sara = h.settings.users["sara"]
    assert h.actions_view(sara)[0]["shown"]["text"] == "On our way"
    sara.groups.clear()
    (hidden,) = h.actions_view(sara)
    assert (hidden["hidden"], hidden["shown"], "result" in hidden) == (True, {}, False)
    out = run(session(h), "list_actions")
    assert (out["actions"], out["left_out"]) == ([], 1)


# ---------- the policy in the config ----------
def test_a_device_key_must_be_set_and_long(monkeypatch):
    u = UserSpec(id="sara", token_sha256=hash_token("t"), device_key_env="DEVICE_KEY")
    for value in ("", "short"):
        monkeypatch.setenv("DEVICE_KEY", value)
        with pytest.raises(ConfigError, match="DEVICE_KEY must hold a device key"):
            check_device_key(u)
    monkeypatch.setenv("DEVICE_KEY", SECRETS["DEVICE_KEY"])
    check_device_key(u)


def test_device_consent_without_any_device_and_a_sheet_without_consent_are_refused():
    base = {
        "enterprise_name": "E",
        "scope": "s",
        "data_dir": "d",
        "providers": [{"name": "p", "kind": "openai_compat", "base_url": "https://x.test"}],
        "allowed_providers": ["p"],
        "models": [{"name": "m", "provider": "p", "model": "m"}],
        "roles": {"orchestrator": ["m"], "worker": ["m"]},
        "users": [{"id": "a", "admin": True, "token_sha256": hash_token("t")}],
    }
    HarnessConfig.model_validate(base | {"messaging": messaging_config(consent="user")})
    with pytest.raises(ValueError, match="nobody could ever approve"):
        HarnessConfig.model_validate(base | {"messaging": messaging_config(consent="device")})
    with pytest.raises(ValueError, match="consent"):
        HarnessConfig.model_validate(base | {"spreadsheet": sheets_config(consent="none")})


def test_the_page_and_the_command_make_the_same_proof(monkeypatch, capsys):
    from kharness.cli import main

    monkeypatch.setenv("DEVICE_KEY", SECRETS["DEVICE_KEY"])
    main(["device-proof", "--key-env", "DEVICE_KEY", "--action", "act_1", "--digest", "d1"])
    assert capsys.readouterr().out.strip() == device_proof(SECRETS["DEVICE_KEY"], "act_1", "d1")
    with pytest.raises(SystemExit):
        main(["device-proof", "--key-env", "NOT_SET", "--action", "act_1", "--digest", "d1"])
    assert "NOT_SET is not set" in capsys.readouterr().err


def test_a_disabled_user_is_out_of_every_action(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    services, clock = connect(h, monkeypatch)
    at = clock.after(hours=1)
    run(session(h), "schedule_step", at=at, tool="send_message", arguments=HELLO)
    h.settings.users.pop("sara")
    clock.move(hours=2)
    h.scheduler.run_due()
    assert services.sent == []
    assert "may no longer sign in" in json.loads(traces(h)[-1]["result"])["reason"]


def test_only_its_own_user_can_cancel_an_action(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    connect(h, monkeypatch, with_consent("user"))
    action = run(session(h), "send_message", **HELLO)["action"]["id"]
    with pytest.raises(LookupError, match="no such action"):
        h.egress.cancel(h.settings.users["omar"], action)
    assert h.egress.store.get(action).state == "waiting"
    assert h.egress.cancel(h.settings.users["sara"], action).state == "cancelled"


def test_cancelling_does_not_show_the_model_what_was_going_out(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    connect(h, monkeypatch, with_consent("user"))
    action = run(session(h), "send_message", **HELLO)["action"]["id"]
    out = run(session(h), "cancel_action", id=action)
    assert (out["action"]["state"], out["action"]["shown"]) == ("cancelled", {})
    assert HELLO["text"] not in json.dumps(out)


def test_a_file_behind_a_note_made_stricter_stops_what_its_turn_asked_for(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    services, _ = connect(h, monkeypatch, with_consent("user"))
    s = session(h)
    s.noted_files.add(FID)  # as a turn that was shown a note resting on that file
    action = run(s, "send_message", **HELLO)["action"]["id"]
    h.catalogue.entries[FID].data_class = "restricted"
    outcome = approve(h, action)
    assert (outcome.status, "restricted" in outcome.fields["reason"], services.sent) == (DENIED, True, [])


@pytest.mark.parametrize("trouble", [RuntimeError("odd"), KeyboardInterrupt()])
def test_whatever_breaks_an_execution_leaves_one_trace_event(deployment, monkeypatch, trouble):
    h, _, _ = make_harness(deployment, [])
    connect(h, monkeypatch, with_consent("user"))
    action = run(session(h), "send_message", **HELLO)["action"]["id"]

    def broken(arguments):
        raise trouble

    monkeypatch.setattr(h.messaging, "execute", broken)
    if isinstance(trouble, Exception):
        assert approve(h, action).status == UNKNOWN
    else:
        with pytest.raises(KeyboardInterrupt):
            approve(h, action)
    (event,) = [t for t in traces(h) if t["call"] == action]
    assert (event["status"], event["consent"]["decision"]) == (UNKNOWN, "granted")
    assert type(trouble).__name__ in event["result"]
    assert h.egress.store.get(action).state == "unknown"


def test_a_tool_that_breaks_is_no_success_and_is_traced(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    connect(h, monkeypatch)

    def broken(*_, **__):
        raise RuntimeError("odd")

    monkeypatch.setattr(h.egress, "submit", broken)
    monkeypatch.setattr(h.inbox, "of_user", broken)
    assert run(session(h), "send_message", **HELLO)["status"] == UNKNOWN
    assert run(session(h), "read_messages")["status"] == FAILED
    assert [t["status"] for t in traces(h)] == [UNKNOWN, FAILED]


def test_the_audit_view_hides_what_rests_on_a_file_or_sheet_its_user_lost(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    connect(h, monkeypatch)
    s = session(h)
    run(s, "read_rows", file_id=FID)
    run(s, "write_memory", text=f"1,200,000 [[src:{REVENUE}]] USD", provenance="from_source", retention="chat")
    run(s, "send_message", to="crew", text=f"1,200,000 [[src:{REVENUE}]] USD")
    run(s, "send_message", to="nobody", text="1,200,000")
    run(session(h), "read_sheet", sheet="register")
    sara = h.settings.users["sara"]
    seen = json.dumps(h.audit_view(sara))
    assert "1,200,000" in seen
    assert "4500" in seen
    sara.groups.clear()
    view = h.audit_view(sara)
    assert [e["record"] for e in view if e["kind"] in ("trace", "egress_denied")]
    assert all(e["record"]["hidden"] for e in view if e["kind"] in ("trace", "egress_denied"))
    seen = json.dumps(view)
    assert "1,200,000" not in seen
    assert "4500" not in seen


def test_the_audit_view_hides_an_approved_action_once_its_file_is_lost(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    connect(h, monkeypatch, with_consent("user"))
    s = session(h)
    run(s, "read_rows", file_id=FID)
    approve(h, run(s, "send_message", **HELLO)["action"]["id"])
    sara = h.settings.users["sara"]
    assert HELLO["text"] in json.dumps(h.audit_view(sara)[-1])
    sara.groups.clear()
    assert HELLO["text"] not in json.dumps(h.audit_view(sara))


def test_a_download_address_is_not_logged(deployment, monkeypatch, capsys):
    """The address of an attachment is a key to it for as long as it lasts."""
    h, _, _ = make_harness(deployment, [])
    services, _ = connect(h, monkeypatch)
    services.media["900"] = b"a,b\n1,2\n"
    root, level = logging.getLogger(), logging.getLogger("httpx").level
    before = (root.handlers, root.level)
    try:
        configure_logging("INFO")
        h.receive(*incoming(document_message("m1", "900", "a.csv")))
        logging.getLogger("kharness").info("still logged")
    finally:
        root.handlers, root.level = before
        logging.getLogger("httpx").setLevel(level)
    err = capsys.readouterr().err
    assert "still logged" in err
    assert "media.test" not in err


@pytest.mark.parametrize("level", ["none", "user"])
@pytest.mark.parametrize(
    "change", [{"arguments": {"to": CREW, "text": "Pay now"}}, {"due": -60.0}, {"tool": "write_sheet"}]
)
def test_a_record_changed_on_the_disk_is_not_carried_out(deployment, monkeypatch, level, change):
    h, _, _ = make_harness(deployment, [])
    services, clock = connect(h, monkeypatch, with_consent(level))
    step = {"at": clock.after(hours=1), "tool": "send_message", "arguments": HELLO}
    action = run(session(h), "schedule_step", **step)["action"]["id"]
    if level == "user":
        approve(h, action)
    (path,) = (h.state_dir / "actions" / "open").glob("*.json")
    saved = json.loads(path.read_text())
    record = next(v for v in saved.values() if isinstance(v, dict))
    record.update(change | ({"due": record["due"] + change["due"]} if "due" in change else {}))
    path.write_text(json.dumps(saved))
    clock.move(hours=1)
    assert h.scheduler.run_due() == [action]
    ended = h.egress.store.get(action)
    assert (ended.state, services.requests) == ("refused", [])
    assert "changed after it was asked for" in ended.result["reason"]


def test_the_device_proof_is_the_one_every_client_makes():
    """RFC 2104 over "<action>:<digest>", worked out with another tool (openssl dgst -sha256 -hmac)."""
    assert (
        device_proof("device-key", "act_1", "d1") == "11d42a9b76bc93a7b4dac4ee7592315936d72d045c8a7e896adb766d74077822"
    )
    assert (
        device_proof("device-key", "act_1", "d2") == "ea436cb155d8e500746628ca6920536f9293be98137b90a7c2ab8b8a937640ef"
    )


def test_a_users_actions_are_found_without_reading_anybody_elses(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    _, clock = connect(h, monkeypatch)
    for n in range(4):
        for user in ("sara", "omar"):
            clock.move(seconds=1)
            run(session(h, user), "send_message", to="crew", text=f"{user} {'x' * n}")
    run(session(h), "schedule_step", at=clock.after(hours=1), tool="remind", arguments={"text": "Call"})
    read = []
    monkeypatch.setattr(
        egress, "read_or_set_aside", lambda p, *a, real=read_or_set_aside: read.append(p) or real(p, *a)
    )
    sara = h.settings.users["sara"]
    shown = h.actions_view(sara)
    assert [a["state"] for a in shown] == ["ready"] + ["done"] * 4
    assert [a["shown"].get("text") for a in shown[1:]] == ["sara xxx", "sara xx", "sara x", "sara "[:-1]]
    assert len(read) == 5
    assert [a["shown"].get("text") for a in h.actions_view(sara, newest=2)] == ["Call", "sara xxx", "sara xx"]


def test_the_class_an_action_was_asked_under_counts_when_it_is_carried_out(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    services, clock = connect(h, monkeypatch)
    step = {"at": clock.after(hours=1), "tool": "send_message", "arguments": HELLO}
    action = run(session(h), "schedule_step", **step)["action"]["id"]
    h.messaging.data_classes = frozenset({"public"})
    clock.move(hours=1)
    assert h.scheduler.run_due() == [action]
    assert (h.egress.store.get(action).state, services.sent) == ("refused", [])
