"""The scheduler: a step is carried out by code, once, when it is due; what is retried is looking, never doing."""

import json
import shutil
import threading
import time

import pytest
from fastapi.testclient import TestClient

from kharness.api import create_app
from kharness.backup import restore_backup, write_backup
from kharness.contract import DENIED, FAILED, INVALID, OK, UNKNOWN
from kharness.scheduler import Scheduler, ScheduleRules

from .conftest import make_harness
from .services import CREW, connect, messaging_config
from .test_doors_contract import run, session, traces
from .test_end_to_end import FID, SCOPE_OK

HELLO = {"to": "crew", "text": "On our way"}


def schedule(s, at, tool="send_message", arguments=HELLO):
    return run(s, "schedule_step", at=at, tool=tool, arguments=arguments)


def executions(h, action_id):
    return [t for t in traces(h) if t["call"] == action_id]


def test_a_step_runs_when_it_is_due_once_and_without_a_model(deployment, monkeypatch):
    h, model, _ = make_harness(deployment, [])
    services, clock = connect(h, monkeypatch)
    out = schedule(session(h), clock.after(hours=1))
    action = out["action"]["id"]
    assert (out["status"], out["action"]["state"], out["action"]["due"]) == (OK, "ready", clock.after(hours=1))
    assert h.scheduler.run_due() == []
    clock.move(minutes=59, seconds=59)
    assert h.scheduler.run_due() == []
    assert services.sent == []
    clock.move(seconds=1)
    assert h.scheduler.run_due() == [action]
    for _ in range(3):
        clock.move(hours=1)
        assert h.scheduler.run_due() == []
    assert [m["to"] for m in services.sent] == [CREW]
    assert model.seen == []  # no model call anywhere on the way
    (event,) = executions(h, action)
    assert (event["tool"], event["by"], event["status"]) == ("send_message", "schedule", OK)
    assert event["arguments"] == {"to": CREW, "text": "On our way"}


def test_a_restored_backup_repeats_nothing_that_ran_after_it_was_made(deployment, monkeypatch, tmp_path):
    h, _, _ = make_harness(deployment, [])
    services, clock = connect(h, monkeypatch)
    action = schedule(session(h), clock.after(hours=1))["action"]["id"]
    write_backup(h.state_dir, tmp_path / "b.tar.gz", "Enterprise")
    clock.move(hours=1)
    assert h.scheduler.run_due() == [action]
    shutil.rmtree(h.state_dir)
    assert restore_backup(tmp_path / "b.tar.gz", h.state_dir, "Enterprise")["actions_ended"] == 1
    again, _, _ = make_harness(deployment, [])
    restored, _ = connect(again, monkeypatch)
    again.now = clock
    assert again.scheduler.run_due() == []
    ended = again.egress.store.get(action)
    assert (ended.state, ended.result["status"]) == ("unknown", UNKNOWN)
    assert "restored from a backup" in ended.result["reason"]
    assert (len(services.sent), restored.sent) == (1, [])


def test_the_same_step_asked_for_again_is_one_step(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    services, clock = connect(h, monkeypatch)
    at, same_time = clock.after(hours=1), "2026-11-02T20:00:00+10:00"
    ids = {schedule(session(h), when)["action"]["id"] for when in (at, at, same_time)}
    assert len(ids) == 1
    assert schedule(session(h), clock.after(hours=2))["action"]["id"] not in ids
    assert schedule(session(h, conversation="c2"), at)["action"]["id"] not in ids
    clock.move(hours=1)
    h.scheduler.run_due()
    assert len(services.sent) == 2  # this chat's one, and the other chat's


def test_many_servers_at_once_carry_a_step_out_once(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    services, clock = connect(h, monkeypatch)
    action = schedule(session(h), clock.after(hours=1))["action"]["id"]
    clock.move(hours=1)
    start = threading.Barrier(6)

    def go():
        start.wait()
        Scheduler(h.egress, h.scheduler.rules, h.now).run_due()

    threads = [threading.Thread(target=go) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(services.sent) == 1
    assert len(executions(h, action)) == 1


def test_a_step_outlives_a_restart(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    _, clock = connect(h, monkeypatch)
    action = schedule(session(h), clock.after(hours=1))["action"]["id"]
    again, _, _ = make_harness(deployment, [])
    services, clock = connect(again, monkeypatch)
    clock.move(hours=1)
    assert again.scheduler.run_due() == [action]
    assert len(services.sent) == 1


def write_step(row=2):
    return {"sheet": "register", "row": row, "cells": [{"column": "item", "text": "sand"}]}


def approved_write(h, clock):
    out = schedule(session(h), clock.after(hours=1), "write_sheet", write_step())
    assert out["status"] == DENIED  # a change is always shown first, also one for later
    action = out["action"]["id"]
    assert h.egress.decide(h.settings.users["sara"], action, True) is None
    return action


def test_a_check_that_fails_is_tried_again_and_the_write_is_done_once(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    services, clock = connect(h, monkeypatch)
    action = approved_write(h, clock)
    clock.move(hours=1)
    services.break_next(503, 503, 503)  # one look is itself tried three times
    assert h.scheduler.run_due() == []
    assert h.egress.store.get(action).state == "ready"
    assert executions(h, action) == []
    assert h.scheduler.run_due() == []  # not before its time
    clock.move(seconds=61)
    assert h.scheduler.run_due() == [action]
    assert services.writes == 1
    assert services.grid[1][0] == "sand"
    (event,) = executions(h, action)
    assert event["status"] == OK
    assert event["consent"]["decision"] == "granted"


def test_the_tries_are_bounded_and_further_apart(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    services, clock = connect(h, monkeypatch, rules=ScheduleRules(max_attempts=3, retry_seconds=60))
    action = approved_write(h, clock)
    clock.move(hours=1)
    services.break_next(*[503] * 50)
    h.scheduler.run_due()
    clock.move(seconds=60)
    h.scheduler.run_due()
    clock.move(seconds=60)
    assert h.scheduler.run_due() == []  # the second wait is twice the first
    clock.move(seconds=60)
    assert h.scheduler.run_due() == [action]
    clock.move(hours=1)
    services.break_next()
    assert h.scheduler.run_due() == []
    assert services.writes == 0
    (event,) = executions(h, action)
    assert event["status"] == FAILED
    assert "after 3 tries" in json.loads(event["result"])["reason"]


@pytest.mark.parametrize("status", [400, 500])
def test_a_write_that_failed_or_may_have_happened_is_never_tried_again(deployment, monkeypatch, status):
    h, _, _ = make_harness(deployment, [])
    services, clock = connect(h, monkeypatch)
    action = schedule(session(h), clock.after(hours=1))["action"]["id"]
    clock.move(hours=1)
    services.break_next(status)
    assert h.scheduler.run_due() == [action]
    for _ in range(5):
        clock.move(hours=1)
        assert h.scheduler.run_due() == []
    assert len(services.requests) == 1
    assert len(executions(h, action)) == 1


def test_a_step_the_server_slept_through_is_late_and_then_missed(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    services, clock = connect(h, monkeypatch, rules=ScheduleRules(max_late_seconds=3600))
    late = schedule(session(h), clock.after(hours=2))["action"]["id"]
    missed = schedule(session(h), clock.after(minutes=30))["action"]["id"]
    clock.move(hours=2, minutes=30)
    assert h.scheduler.run_due() == [missed, late]
    assert len(services.sent) == 1
    assert h.egress.store.get(missed).state == "missed"
    assert executions(h, missed)[0]["status"] == FAILED


def test_an_approval_that_never_came_is_no_execution(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    services, clock = connect(h, monkeypatch, messaging_config(consent="user"))
    action = schedule(session(h), clock.after(hours=1))["action"]["id"]
    clock.move(hours=1)
    assert h.scheduler.run_due() == []
    assert h.egress.store.get(action).state == "expired"
    assert services.sent == []
    assert executions(h, action) == []


def test_a_cancelled_step_does_not_run_and_may_be_asked_for_again(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    services, clock = connect(h, monkeypatch)
    at = clock.after(hours=1)
    action = schedule(session(h), at)["action"]["id"]
    assert run(session(h, conversation="c2"), "cancel_action", id=action)["status"] == INVALID  # another chat
    assert run(session(h, "omar"), "cancel_action", id=action)["status"] == INVALID
    assert run(session(h), "cancel_action", id=action)["action"]["state"] == "cancelled"
    assert run(session(h), "cancel_action", id=action)["status"] == DENIED
    clock.move(minutes=30)
    assert schedule(session(h), at)["action"] | {"due": 0} == {
        "id": action,
        "tool": "send_message",
        "state": "ready",
        "due": 0,
        "shown": {"to": f"crew ({CREW})", "text": "On our way"},
    }
    clock.move(minutes=30)
    assert h.scheduler.run_due() == [action]
    assert len(services.sent) == 1
    assert run(session(h), "cancel_action", id=action)["status"] == DENIED


@pytest.mark.parametrize(
    ("at", "says"),
    [
        ("tomorrow", "ISO 8601"),
        ("2026-11-02T12:00:00", "offset"),
        ("2026-11-02T08:59:59+00:00", "in the past"),
        ("2026-11-02T18:00:00+10:00", "in the past"),
    ],
)
def test_a_time_that_is_none_or_past_is_refused(deployment, monkeypatch, at, says):
    h, _, _ = make_harness(deployment, [])
    connect(h, monkeypatch)
    out = schedule(session(h), at)
    assert (out["status"], says in out["reason"]) == (INVALID, True)
    assert h.egress.store.open_actions() == []


def test_a_steps_own_arguments_are_checked_when_it_is_asked_for(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    _, clock = connect(h, monkeypatch)
    at = clock.after(hours=1)
    for tool, arguments, status in (
        ("send_message", {"to": "crew"}, INVALID),
        ("send_message", {"to": "+15550109999", "text": "x"}, DENIED),
        ("remind", {"text": "Revenue is 5,000 USD"}, DENIED),
        ("remind", {"text": " "}, INVALID),
        ("write_sheet", {"sheet": "register", "cells": []}, INVALID),
    ):
        assert schedule(session(h), at, tool, arguments)["status"] == status
    assert h.egress.store.open_actions() == []


# ---------- reminders ----------
def test_a_reminder_needs_no_service_and_shows_on_its_users_page(deployment):
    h, model, _ = make_harness(deployment, [])
    s = session(h)
    cell = run(s, "read_rows", file_id=FID, where={"region": "South"})["rows"][0]["revenue"]
    from .services import Clock

    clock = h.now = Clock()
    text = f"South made 800,000 [[src:{cell['pointer']}]] USD"
    action = schedule(s, clock.after(days=1), "remind", {"text": text})["action"]["id"]
    clock.move(days=1)
    assert h.scheduler.run_due() == [action]
    web = TestClient(create_app(h))
    (shown,) = web.get("/api/actions", headers={"Authorization": "Bearer sara-token"}).json()
    assert (shown["state"], shown["shown"]["text"]) == ("done", "South made 800,000 USD")
    assert model.seen == []


def test_the_model_can_schedule_from_the_loop_and_the_answer_says_so(deployment, monkeypatch):
    call = [("schedule_step", {"at": "2026-11-02T12:00:00+00:00", "tool": "send_message", "arguments": HELLO})]
    h, _, _ = make_harness(deployment, [SCOPE_OK, call, "It goes out at noon."])
    services, clock = connect(h, monkeypatch)
    r = h.ask(h.settings.users["sara"], "Tell the crew at noon that we are on our way", "c1")
    assert r.answer == "It goes out at noon."
    h.end_conversation(h.settings.users["sara"], "c1")
    clock.move(hours=3)
    h.scheduler.run_due()
    assert len(services.sent) == 1  # a promise made in a chat outlives the chat


# ---------- the running server ----------
def test_a_running_server_carries_steps_out_by_itself_and_stops_cleanly(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    services, clock = connect(h, monkeypatch, rules=ScheduleRules(poll_seconds=0.01))
    schedule(session(h), clock.after(seconds=30))
    done = threading.Event()
    real = h.egress.store.save

    def seen(action, afresh=False):
        real(action, afresh)
        if action.state == "done":
            done.set()

    monkeypatch.setattr(h.egress.store, "save", seen)
    with TestClient(create_app(h)):
        clock.move(minutes=1)
        assert done.wait(10)
    assert not [t for t in threading.enumerate() if t.name == "kharness-scheduler"]
    assert len(services.sent) == 1


def test_one_bad_round_does_not_stop_the_clock(deployment, monkeypatch, caplog):
    h, _, _ = make_harness(deployment, [])
    connect(h, monkeypatch, rules=ScheduleRules(poll_seconds=0.01))
    rounds = []
    twice = threading.Event()

    def broken():
        rounds.append(1)
        if len(rounds) > 1:
            twice.set()
        raise OSError("disk")

    monkeypatch.setattr(h.scheduler, "run_due", broken)
    h.scheduler.start()
    with pytest.raises(RuntimeError, match="already runs"):
        h.scheduler.start()
    assert twice.wait(10)
    h.scheduler.stop()
    assert "a round of the scheduler failed" in caplog.text


def test_a_step_that_ran_is_not_taken_on_again(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    services, clock = connect(h, monkeypatch)
    at = clock.after(hours=1)
    schedule(session(h), at)
    clock.move(hours=1)
    h.scheduler.run_due()
    clock.move(seconds=-1)  # another server whose clock is a little behind
    out = schedule(session(h), at)
    assert (out["status"], out["action"]["state"]) == (DENIED, "done")
    clock.move(hours=1)
    assert h.scheduler.run_due() == []
    assert len(services.sent) == 1


def test_servers_that_share_only_the_disk_carry_a_step_out_once(deployment, monkeypatch):
    """Each has its own locks in memory; what keeps them apart is the lock on the state directory."""
    first, _, _ = make_harness(deployment, [])
    _, clock = connect(first, monkeypatch)
    schedule(session(first), clock.after(hours=1))
    servers = []
    for _ in range(4):
        h, _, _ = make_harness(deployment, [])
        services, own_clock = connect(h, monkeypatch)
        own_clock.move(hours=1)
        real = h.egress.store.save

        def slow(action, afresh=False, real=real):
            time.sleep(0.05)  # between looking and writing, where another server would get in
            real(action, afresh)

        monkeypatch.setattr(h.egress.store, "save", slow)
        servers.append((h, services))
    start = threading.Barrier(len(servers))

    def go(h):
        start.wait()
        h.scheduler.run_due()

    threads = [threading.Thread(target=go, args=(h,)) for h, _ in servers]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(len(services.sent) for _, services in servers) == 1


@pytest.mark.parametrize("at", ["9999-12-31T23:59:59-05:00", "0001-01-01T00:00:00+05:00"])
def test_a_time_that_cannot_be_shown_again_is_refused(deployment, monkeypatch, at):
    h, _, _ = make_harness(deployment, [])
    connect(h, monkeypatch)
    s = session(h)
    assert schedule(s, at)["status"] == INVALID
    kept = run(s, "write_memory", text="x", provenance="user_stated", retention="until", until=at)
    assert kept["status"] == INVALID
    assert run(s, "list_actions")["actions"] == []
    assert h.actions_view(h.settings.users["sara"]) == []


def test_after_a_restore_a_step_can_be_asked_for_again(deployment, monkeypatch, tmp_path):
    h, _, _ = make_harness(deployment, [])
    _, clock = connect(h, monkeypatch)
    at = clock.after(hours=5)
    action = schedule(session(h), at)["action"]["id"]
    write_backup(h.state_dir, tmp_path / "b.tar.gz", "Enterprise")
    shutil.rmtree(h.state_dir)
    restore_backup(tmp_path / "b.tar.gz", h.state_dir, "Enterprise")
    again, _, _ = make_harness(deployment, [])
    services, clock = connect(again, monkeypatch)
    out = schedule(session(again), at)
    assert (out["status"], out["action"]["id"], out["action"]["state"]) == (OK, action, "ready")
    clock.move(hours=5)
    assert again.scheduler.run_due() == [action]
    assert len(services.sent) == 1


@pytest.mark.parametrize("kept_in", ["a memory", "an earlier action"])
def test_the_file_behind_a_note_behind_what_was_read_again_still_counts_when_the_step_is_due(
    deployment, monkeypatch, kept_in
):
    """A note rests on a file; a memory or action carries that on; so does the step a later turn schedules from it."""
    h, _, _ = make_harness(deployment, [])
    services, clock = connect(h, monkeypatch)
    first = session(h)
    first.noted_files.add(FID)  # as a turn that was shown a note resting on that file
    if kept_in == "a memory":
        run(first, "write_memory", text="Listed by region", provenance="model_inference", retention="chat")
    else:
        schedule(first, clock.after(hours=5), "remind", {"text": "Look at the regions"})
    later = session(h)
    run(later, "read_memory" if kept_in == "a memory" else "list_actions")
    assert later.noted_files == {FID}
    action = schedule(later, clock.after(hours=1))["action"]["id"]
    h.catalogue.entries[FID].data_class = "restricted"
    clock.move(hours=1)
    assert h.scheduler.run_due() == [action]
    (event,) = executions(h, action)
    assert (event["status"], "restricted" in event["result"], services.sent) == (DENIED, True, [])


def test_one_step_that_cannot_be_looked_at_does_not_hold_up_the_others(deployment, monkeypatch, caplog):
    h, _, _ = make_harness(deployment, [])
    services, clock = connect(h, monkeypatch, rules=ScheduleRules(max_attempts=2, retry_seconds=60))
    bad = schedule(session(h), clock.after(hours=1), arguments=HELLO | {"text": "First"})["action"]["id"]
    good = schedule(session(h), clock.after(hours=2))["action"]["id"]
    real = h.egress._recheck

    def recheck(action):
        if action.id == bad:
            raise RuntimeError("odd")
        return real(action)

    monkeypatch.setattr(h.egress, "_recheck", recheck)
    clock.move(hours=2)
    assert h.scheduler.run_due() == [good]
    assert [m["text"]["body"] for m in services.sent] == ["On our way"]
    assert h.egress.store.get(bad).state == "ready"
    clock.move(minutes=2)
    assert h.scheduler.run_due() == [bad]
    ended = h.egress.store.get(bad)
    assert (ended.state, "RuntimeError" in ended.result["reason"]) == ("failed", True)
    assert "nobody expected" in caplog.text
    assert len(services.sent) == 1
