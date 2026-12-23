"""Chats outlive a page refresh and a restart, belong to one user, and never show what that user may no longer read."""

import json
import os
import stat

import pytest
from pydantic import ValidationError

from kharness.config import LimitsSpec
from kharness.harness import Limits
from kharness.history import ConversationStore
from kharness.types import Message

from .conftest import make_harness
from .test_api import OMAR, SARA, client
from .test_end_to_end import margin_script
from .test_thinking_providers import SCOPE, ThinkingServer, router

QUESTION = "What was North's net margin in October?"
FIGURES = ("answer", "sources", "removed", "declined", "models", "audit_hash", "missing_note", "usage")


def ask(c, question, chat="c1", who=SARA):
    r = c.post("/api/ask", headers=who, json={"question": question, "conversation_id": chat})
    assert r.status_code == 200, r.text
    return r.json()


def turns(c, chat="c1", who=SARA):
    return c.get(f"/api/conversations/{chat}", headers=who).json()["turns"]


def sent(main):
    return [m.content for m in main.seen[-1]["messages"] if m.role in ("user", "assistant") and m.content]


def store(folder, **kw):
    now = [1000.0]
    s = ConversationStore(folder, clock=lambda: now[0], **({"ttl_seconds": 100} | kw))
    return s, now


def test_a_chat_is_read_back_as_it_was_shown_and_goes_on_after_a_restart(deployment):
    c, _, _ = client(deployment, [*margin_script(), SCOPE, "A second answer."])
    first, second = ask(c, QUESTION), ask(c, "  And\n then? ")
    c, h, main = client(deployment, [SCOPE, "A third."])  # a restart
    listed = c.get("/api/conversations", headers=SARA).json()
    assert [(x["id"], x["title"], x["turns"]) for x in listed] == [("c1", QUESTION, 2)]
    got = turns(c)
    assert [t["question"] for t in got] == [QUESTION, "  And\n then? "] and not any(t["hidden"] for t in got)
    for turn, answered in zip(got, (first, second), strict=True):
        assert {k: turn[k] for k in FIGURES} == {k: answered[k] for k in FIGURES}
        assert turn["trace"] == [{k: t[k] for k in ("tool", "arguments", "ok")} for t in answered["trace"]]
    assert first["sources"] and first["trace"][0]["result"] not in next(h.state_dir.glob("conversations/*")).read_text()
    ask(c, "And now?")
    assert sent(main) == [QUESTION, first["answer"], "  And\n then? ", "A second answer.", "And now?"]
    assert len(turns(c)) == 3


@pytest.mark.parametrize("chat", ["c1", "budget.review-2"])
def test_a_chat_belongs_to_its_user_alone(deployment, chat):
    c, h, _ = client(deployment, [SCOPE, "For Sara.", SCOPE, "For Omar."])
    ask(c, "Mine?", chat)
    assert c.get("/api/conversations", headers=OMAR).json() == []  # not even for an admin
    assert c.get(f"/api/conversations/{chat}", headers=OMAR).status_code == 404
    assert c.delete(f"/api/conversations/{chat}", headers=OMAR).json() == {"ended": False}
    ask(c, "And mine?", chat, OMAR)  # the same id is another chat
    assert [t["answer"] for t in turns(c, chat)] == ["For Sara."]
    assert [t["answer"] for t in turns(c, chat, OMAR)] == ["For Omar."]
    for path in ("/api/conversations", f"/api/conversations/{chat}"):
        assert c.get(path).status_code == 401
    assert c.delete(f"/api/conversations/{chat}", headers=SARA).json() == {"ended": True}
    assert c.get(f"/api/conversations/{chat}", headers=SARA).status_code == 404
    c, h, _ = client(deployment)
    assert c.get("/api/conversations", headers=SARA).json() == [] and len(h.conversations) == 1
    assert len(list((h.state_dir / "conversations").iterdir())) == 1


@pytest.mark.parametrize("how", ["left the group", "file gone", "rule changed"])
def test_an_answer_is_hidden_and_not_replayed_once_its_file_may_not_be_read(deployment, how):
    c, h, main = client(
        deployment, [*margin_script(), SCOPE, "It follows from that.", SCOPE, "Fresh.", SCOPE, "Again."]
    )
    first = ask(c, QUESTION)
    ask(c, "So what follows?")  # reads nothing itself, but was written from the first answer
    ask(c, "Something else?", "c2")
    sara, fid = h.settings.users["sara"], h.catalogue.file_id_for("finance/sales.csv")
    entry = h.catalogue.entries[fid]
    if how == "left the group":
        sara.groups.discard("finance")
    elif how == "file gone":
        del h.catalogue.entries[fid]
    else:
        entry.readers, before = [], entry.readers
    assert [t["hidden"] for t in turns(c)] == [True, True]
    assert all(set(t) == {"question", "at", "hidden"} for t in turns(c)) and first["answer"] not in str(turns(c))
    assert [t["hidden"] for t in turns(c, "c2")] == [False]
    ask(c, "What now?")
    assert sent(main) == ["What now?"]
    if how == "left the group":  # and it comes back with the access
        sara.groups.add("finance")
    elif how == "file gone":
        h.catalogue.entries[fid] = entry
    else:
        entry.readers = before
    assert [t["hidden"] for t in turns(c)] == [False, False, False] and turns(c)[0]["answer"] == first["answer"]


def test_a_file_the_model_saw_only_in_a_search_result_counts_as_read(deployment):
    c, h, _ = client(deployment, [SCOPE, [("catalogue_query", {"text": "revenue"})], "It has a revenue column."])
    ask(c, "Which file has revenue?")
    h.settings.users["sara"].groups.clear()
    assert [t["hidden"] for t in turns(c)] == [True]


def test_reasoning_goes_back_to_its_provider_after_a_restart(deployment):
    h, _, _ = make_harness(deployment, [])
    h.router = router(thinker=ThinkingServer([SCOPE, "Earlier."]))
    h.ask(h.settings.users["sara"], "First?", "c1")
    h, _, _ = make_harness(deployment, [])
    server = ThinkingServer([SCOPE, "Later."])
    h.router = router(thinker=server)
    assert h.ask(h.settings.users["sara"], "Second?", "c1").answer == "Later."
    replayed = next(m for m in server.bodies[1]["messages"] if m["role"] == "assistant")
    assert replayed["content"] == "Earlier." and replayed["reasoning_content"] == "thought 2"
    assert "thought 2" not in json.dumps(h.transcript(h.settings.users["sara"], "c1"))


@pytest.mark.parametrize("saved", [2, 5])
def test_the_model_is_shown_the_last_turns_and_the_user_can_read_back_more(tmp_path, saved):
    s, _ = store(tmp_path, max_turns=2, max_saved_turns=saved)
    for i in range(8):
        s.record("u", "c", f"q{i}", f"a{i}", {"public"})
    for x in (s, store(tmp_path, max_turns=2, max_saved_turns=saved)[0]):
        assert [m.content for m in x.history("u", "c")] == ["q6", "a6", "q7", "a7"]
        assert [t["question"] for t in x.transcript("u", "c", set())["turns"]] == [f"q{i}" for i in range(8 - saved, 8)]
        assert x.listing("u")[0]["turns"] == saved and x.listing("u")[0]["title"] == "q0"
    with pytest.raises(ValueError, match="at least"):
        ConversationStore(tmp_path, max_turns=5, max_saved_turns=4)


@pytest.mark.parametrize("restart", [False, True])
def test_idle_and_least_used_chats_are_deleted_from_disk(tmp_path, restart):
    dropped = []
    s, now = store(tmp_path, max_conversations=2, on_drop=lambda *x: dropped.append(x))
    for i, chat in enumerate(("a", "b")):
        now[0] = 1000.0 + i * 60
        s.record("u", chat, "q", "x", set())
    if restart:
        s, now = store(tmp_path, max_conversations=2, on_drop=lambda *x: dropped.append(x))
    now[0] = 1070.0
    s.record("u", "c", "q", "x", set())
    assert dropped == [("u", "a")] and [x["id"] for x in s.listing("u")] == ["c", "b"]
    s.transcript("u", "b", set())  # opening a chat to read it does not move it up the list
    assert [x["id"] for x in s.listing("u")] == ["c", "b"]
    now[0] = 1161.0
    s.sweep()
    assert dropped == [("u", "a"), ("u", "b")] and len(list(tmp_path.iterdir())) == 1
    now[0] = 2000.0
    assert s.transcript("u", "c", set()) is None and s.listing("u") == [] and list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("cut", [b'{"question": "la', '{"question": "é'.encode()[:-1], b"\n", b"[]\n"])
def test_a_line_cut_short_by_a_crash_costs_that_turn_only(tmp_path, cut, caplog):
    s, _ = store(tmp_path)
    s.record("u", "c", "q0", "a0", {"public"}, files={"f"})
    path = next(tmp_path.iterdir())
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    with path.open("ab") as fh:
        fh.write(cut)
    s, _ = store(tmp_path)
    s.record("u", "c", "q1", "a1", {"internal"})
    for x in (s, store(tmp_path)[0]):
        messages, classes, files, _ = x.context("u", "c", {"f"})
        assert [m.content for m in messages] == ["q0", "a0", "q1", "a1"]
        assert (classes, files) == ({"public", "internal"}, {"f"})
    assert ("saved turn unreadable" in caplog.text) is (cut != b"\n")


@pytest.mark.parametrize(
    "header",
    [
        b"",
        b"{broken\n",
        b"[]\n",
        b'{"user": "v", "conversation": "c", "title": "t"}\n',
        b"\xff\n",
        b'{"schema_version": 2, "user": "u", "conversation": "d", "title": "t"}\n',
    ],
)
def test_a_file_that_is_no_conversation_is_moved_aside_and_the_rest_load(tmp_path, header):
    s, _ = store(tmp_path)
    s.record("u", "c", "q0", "a0", set())
    s.record("u", "d", "q1", "a1", set())
    bad = s._path("u", "d")
    bad.write_bytes(header + bad.read_bytes().split(b"\n", 1)[1])
    s, _ = store(tmp_path)
    assert [x["id"] for x in s.listing("u")] == ["c"]
    assert not bad.exists() and bad.with_suffix(".corrupt").exists()


@pytest.mark.parametrize("step", ["write", "fsync"])
def test_a_turn_that_cannot_be_saved_leaves_the_chat_as_it_was(tmp_path, monkeypatch, step):
    s, _ = store(tmp_path)
    s.record("u", "c", "q0", "a0", set())
    before = next(tmp_path.iterdir()).read_bytes()
    real = os.write

    def fails(fd, *data):
        if step == "write":
            real(fd, data[0][:5])  # part of it reaches the file before the disk is full
        raise OSError("no space left on device")

    monkeypatch.setattr(os, step, fails)
    with pytest.raises(OSError):
        s.record("u", "c", "q1", "a1", set())
    monkeypatch.undo()
    assert next(tmp_path.iterdir()).read_bytes() == before and s.listing("u")[0]["turns"] == 1
    s.record("u", "c", "q2", "a2", set())
    assert [m.content for m in s.history("u", "c")] == ["q0", "a0", "q2", "a2"]


def test_text_that_cannot_be_encoded_never_makes_a_chat_unreadable(deployment):
    c, _, _ = client(deployment, [SCOPE, "One.", SCOPE, "Two."])
    for q in ('"half \\ud800 one"', '"and \\udfff two"'):
        body = '{"conversation_id": "c1", "question": ' + q + "}"
        c.post("/api/ask", headers=SARA | {"content-type": "application/json"}, content=body)
    listed = c.get("/api/conversations", headers=SARA)
    assert listed.status_code == 200 and listed.json()[0]["title"] == "half ? one"
    assert [t["question"] for t in turns(c)] == ["half ? one", "and ? two"]


@pytest.mark.parametrize("earlier", [0, 1])
def test_a_broken_character_anywhere_in_a_turn_is_saved_as_a_question_mark(tmp_path, earlier):
    s, _ = store(tmp_path)
    for _ in range(earlier):
        s.record("u", "c", "q", "a", set())
    s.record("u", "c", "q", "half \ud800", set(), shown={"trace": [{"arguments": {"text": "\udfff"}}]})
    last = store(tmp_path)[0].transcript("u", "c", set())["turns"][-1]
    assert last["answer"] == "half ?" and last["trace"] == [{"arguments": {"text": "?"}}]


def test_the_turns_kept_are_at_least_the_turns_a_model_is_shown(deployment):
    h, _, _ = make_harness(deployment, [], limits=Limits(max_history_turns=9, max_saved_turns=4))
    assert (h.conversations.max_turns, h.conversations.max_saved_turns) == (9, 9)


def test_a_reply_keeps_its_provider(tmp_path):
    s, _ = store(tmp_path)
    s.record("u", "c", "q", "a", set(), Message("assistant", "raw", provider="p", replay={"reasoning": "r"}))
    got = store(tmp_path)[0].history("u", "c")[1]
    assert (got.content, got.provider, got.replay) == ("a", "p", {"reasoning": "r"})


# ---------- which files stand behind an answer ----------
@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("read_rows", {"where": {"region": "Mars"}}),
        ("read_rows", {"limit": 0}),
        ("read_rows", {"columns": ["no such column"]}),
        ("grep", {"pattern": "Mars"}),
        ("grep", {"pattern": "North"}),
    ],
)
def test_a_file_the_model_opened_counts_even_when_it_gave_no_cell(deployment, tool, arguments):
    c, h, _ = client(deployment)
    fid = h.catalogue.file_id_for("finance/sales.csv")
    named = {"file_ids": [fid]} if tool == "grep" else {"file_id": fid}
    c, h, main = client(deployment, [SCOPE, [(tool, arguments | named)], "It has no such thing.", SCOPE, "Yes."])
    ask(c, "What is in the sales sheet?")
    h.settings.users["sara"].groups.clear()
    assert [t["hidden"] for t in turns(c)] == [True] and "answer" not in turns(c)[0]
    ask(c, "And?")
    assert sent(main) == ["And?"]


@pytest.mark.parametrize(("pattern", "hidden"), [("Mars", False), ("North", True)])
def test_a_search_over_everything_rests_on_the_files_it_found_something_in(deployment, pattern, hidden):
    c, h, _ = client(deployment, [SCOPE, [("grep", {"pattern": pattern})], "Searched."])
    ask(c, "Search.")
    h.settings.users["sara"].groups.clear()
    assert [t["hidden"] for t in turns(c)] == [hidden]


@pytest.mark.parametrize("older_record", [False, True])
def test_the_users_own_audit_view_hides_what_the_chat_hides(deployment, monkeypatch, older_record):
    c, h, _ = client(deployment, margin_script())
    answered = ask(c, QUESTION)

    def answers(who):
        return [e["record"] for e in c.get("/api/audit", headers=who).json() if e["kind"] == "answer"]

    if older_record:  # written before the files behind an answer were in the log
        tail = h.audit.tail
        monkeypatch.setattr(
            h.audit,
            "tail",
            lambda *a: [
                e | {"record": {k: v for k, v in e["record"].items() if k != "files_behind"}} for e in tail(*a)
            ],
        )
    assert [r["answer"] for r in answers(SARA)] == [answered["answer"]]
    h.settings.users["sara"].groups.clear()
    assert answers(SARA) == [{"user": "sara", "question": QUESTION, "hidden": True}]
    assert [r["answer"] for r in answers(OMAR)] == [answered["answer"]]  # the admin's log is whole


def test_the_audit_names_the_files_behind_the_turns_an_answer_was_written_from(deployment):
    c, h, _ = client(deployment, [*margin_script(), SCOPE, "As above."])
    ask(c, QUESTION)
    ask(c, "Say it again.")
    fid = h.catalogue.file_id_for("finance/sales.csv")
    first, second = [e["record"] for e in h.audit.tail(10) if e["kind"] == "answer"]
    assert fid in first["files_read"] and fid in first["files_behind"]
    assert second["files_read"] == [] and fid in second["files_behind"]
    h.settings.users["sara"].groups.clear()
    assert [r["hidden"] for r in (e["record"] for e in c.get("/api/audit", headers=SARA).json())] == [True, True]


# ---------- ending a chat while an answer is on its way ----------
NOTE = ("save_note", {"scope": "chat", "type": "user_correction", "content": {"correction": "North is a region"}})


@pytest.mark.parametrize(("earlier", "fails"), [(0, False), (1, False), (1, True)])
def test_a_chat_deleted_during_an_answer_stays_deleted(deployment, monkeypatch, earlier, fails):
    c, h, _ = client(deployment, [*[SCOPE, "One."] * earlier, SCOPE, [NOTE], "Noted.", SCOPE, "Three."])
    for _ in range(earlier):
        ask(c, "first")
    sara, session = h.settings.users["sara"], h.session

    def ended_meanwhile(user, chat):
        s = session(user, chat)
        h.end_conversation(user, chat)
        if fails:
            finish = s._finish
            monkeypatch.setattr(s, "_finish", lambda *a, **k: (finish(*a, **k), 1 / 0))
        return s

    monkeypatch.setattr(h, "session", ended_meanwhile)
    if fails:
        with pytest.raises(ZeroDivisionError):
            h.ask(sara, "second", "c1")
    else:
        assert h.ask(sara, "second", "c1").answer == "Noted."
    assert h.conversations.listing("sara") == [] and not list(h.conversations.folder.glob("*"))
    assert h.notes("sara", "c1", ("chat",)) == [] and h.conversations._asking == {}
    monkeypatch.setattr(h, "session", session)
    if not fails:
        h.ask(sara, "third", "c1")  # the same id starts anew
        assert [t["question"] for t in h.transcript(sara, "c1")["turns"]] == ["third"]


def test_a_chat_begun_again_during_an_older_answer_keeps_its_own_turn(tmp_path):
    dropped = []
    s, _ = store(tmp_path, on_drop=lambda *who: dropped.append(who))
    with s.asking("u", "c") as old:
        s.end("u", "c")
        with s.asking("u", "c") as new:
            s.record("u", "c", "new", "a", (), asking=new)
        s.record("u", "c", "old", "a", (), asking=old)
    assert [t["question"] for t in s.transcript("u", "c", set())["turns"]] == ["new"] and dropped == [("u", "c")]


# ---------- what a restart and the config do ----------
def test_chats_keep_their_order_and_the_oldest_still_goes_first_after_a_restart(tmp_path):
    s, now = store(tmp_path, max_conversations=3)
    for at, chat in enumerate(["b", "c", "a", "b"]):
        now[0] = 1000.0 + at
        s.record("u", chat, "q", "a", ())
    s, now = store(tmp_path, max_conversations=3)
    assert [x["id"] for x in s.listing("u")] == ["b", "a", "c"]
    s.record("u", "d", "q", "a", ())
    assert {x["id"] for x in s.listing("u")} == {"d", "b", "a"}


def test_a_chat_that_ran_out_while_the_server_was_down_takes_its_notes_along(deployment):
    c, h, _ = client(deployment, [SCOPE, [NOTE], "Noted."])
    ask(c, "Note it.")
    assert len(h.notes("sara", "c1", ("chat",))) == 1
    os.utime(next(h.conversations.folder.iterdir()), (1000, 1000))
    _, h, _ = client(deployment)
    assert not list(h.conversations.folder.iterdir()) and h.notebook.notes("sara", "c1", ("chat",)) == []


def test_fewer_saved_turns_after_a_restart_show_the_newest(tmp_path):
    s, _ = store(tmp_path, max_turns=1)
    for q in ("one", "two", "three"):
        s.record("u", "c", q, "a", ())
    s, _ = store(tmp_path, max_turns=1, max_saved_turns=2)
    assert [t["question"] for t in s.transcript("u", "c", set())["turns"]] == ["two", "three"]


@pytest.mark.parametrize(("field", "most"), [("max_saved_turns", 2000), ("conversation_ttl_seconds", 365 * 86_400)])
def test_the_chat_limits_have_a_ceiling(field, most):
    assert getattr(LimitsSpec(**{field: most}), field) == most
    with pytest.raises(ValidationError):
        LimitsSpec(**{field: most + 1})
