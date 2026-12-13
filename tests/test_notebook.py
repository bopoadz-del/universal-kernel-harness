"""The model's notebook: four checked tools, two scopes, and what reaches the model."""

import json

import pytest
from fastapi.testclient import TestClient

from kharness.api import create_app
from kharness.harness import Limits
from kharness.notebook import CHAT, PERMANENT, Note, Notebook, NotebookError, _parse_document, check_content, render

from .conftest import make_harness
from .test_end_to_end import FID, HR, SCOPE_OK, tool_results

SALES = "finance/sales.csv"


def notebook_text(messages):
    """The text of the notebook message a model was sent (the system message after the fixed instructions)."""
    texts = [m.content for m in messages if m.role == "system" and m.content.startswith("Your notebook")]
    assert len(texts) == 1
    return texts[0]


def notebook_records(messages):
    lines = notebook_text(messages).splitlines()[1:]
    return [json.loads(line) for line in lines]


def choice(subject, chosen, over):
    return {
        "subject": subject,
        "chosen": chosen,
        "chosen_source": "the user, in chat",
        "over": [{"value": v, "source": SALES} for v in over],
    }


def save(scope, note_type, content):
    return [("save_note", {"scope": scope, "type": note_type, "content": content})]


def ask(h, user, question, conversation):
    return h.ask(h.settings.users[user], question, conversation)


def last_result(r):
    return json.loads(r.trace[-1]["result"])


# ---------- 1. figures are refused where a note records where or what ----------
@pytest.mark.parametrize(
    ("note_type", "content", "field"),
    [
        ("source_note", {"figure_kind": "regional revenue", "document": SALES, "location": "row 2"}, "location"),
        ("source_note", {"figure_kind": "cost for Q3", "document": SALES, "location": "cost column"}, "figure_kind"),
        ("verified_fact", {"fact": "the file has 2 regions", "document": SALES}, "fact"),
        ("verified_fact", {"fact": "revenue is reported in thousands of USD ٣", "document": SALES}, "fact"),
        ("user_correction", {"correction": "use the 2026 sheet"}, "correction"),
        ("user_correction", {"correction": "never round to 10"}, "correction"),
    ],
)
def test_a_digit_is_refused_in_notes_that_record_words(deployment, note_type, content, field):
    h, _, _ = make_harness(deployment, [SCOPE_OK, save(PERMANENT, note_type, content), "Not saved."])
    r = ask(h, "sara", "Remember this", "c1")
    error = last_result(r)["error"]
    assert "never a figure" in error and field in error
    assert h.notebook.notes("sara", "c1") == []
    assert h.audit.tail(2)[0]["record"]["action"] == "saved_refused"


@pytest.mark.parametrize(
    ("note_type", "content"),
    [
        ("preference", {"preference": "show money with 2 decimals"}),
        ("preference", {"preference": "tables of at most 10 rows"}),
        ("user_choice", choice("North revenue", "1,150,000 USD", ["1,200,000 USD"])),
        ("user_choice", choice("South cost", "480,000 USD", ["500,000 USD", "510,000 USD"])),
    ],
)
def test_preferences_and_user_choices_may_hold_figures(deployment, note_type, content):
    h, _, _ = make_harness(deployment, [SCOPE_OK, save(PERMANENT, note_type, content), "Saved."])
    r = ask(h, "sara", "Remember this", "c1")
    saved = last_result(r)["note"]
    assert saved["type"] == note_type and saved["content"]["subject" if note_type == "user_choice" else "preference"]
    assert [n.id for n in h.notebook.notes("sara", "c1")] == [saved["id"]]


@pytest.mark.parametrize("ref", [FID, SALES])
def test_a_document_field_names_a_readable_file_and_is_stored_as_its_path(deployment, ref):
    content = {"figure_kind": "regional revenue", "document": ref, "location": "revenue column, by region"}
    h, _, _ = make_harness(deployment, [SCOPE_OK, save(PERMANENT, "source_note", content), "Saved."])
    r = ask(h, "sara", "Where is revenue kept?", "c1")
    assert last_result(r)["note"]["content"]["document"] == SALES


@pytest.mark.parametrize("ref", [HR, "hr/salaries.csv", "finance/missing.csv"])
def test_a_document_the_user_cannot_read_is_refused(deployment, ref):
    content = {"fact": "salaries are listed by employee", "document": ref}
    h, _, _ = make_harness(deployment, [SCOPE_OK, save(PERMANENT, "verified_fact", content), "Not saved."])
    r = ask(h, "sara", "Remember this", "c1")
    assert "not a file you can read" in last_result(r)["error"]


def test_a_digit_in_a_readable_document_name_is_an_identifier_not_a_figure():
    files = {"plan_2026.xlsx": "plans/plan_2026.xlsx", "Q3 budget.csv": "budgets/Q3 budget.csv"}
    for ref, path in files.items():
        out = check_content(
            "source_note", {"figure_kind": "budget", "document": ref, "location": "totals row"}, files.get
        )
        assert out["document"] == path


@pytest.mark.parametrize(
    ("note_type", "content", "needle"),
    [
        ("source_note", {"figure_kind": "revenue", "document": SALES}, "missing location"),
        ("preference", {"preference": "short", "value": "x"}, "unknown value"),
        ("preference", {"preference": "   "}, "must be a non-empty text"),
        ("preference", ["short answers"], "content must be an object"),
        ("opinion", {"text": "x"}, "type must be one of"),
        ("user_choice", {**choice("North revenue", "1 USD", ["2 USD"]), "over": []}, "non-empty list"),
        ("user_choice", {**choice("North revenue", "1 USD", ["2 USD"]), "over": [{"value": "2"}]}, "exactly value"),
        ("preference", {"preference": "x" * 1001}, "longer than"),
    ],
)
def test_each_type_holds_exactly_its_fields(note_type, content, needle):
    with pytest.raises(NotebookError, match=needle):
        check_content(note_type, content, {SALES: SALES}.get)


@pytest.mark.parametrize("scope", ["global", "Permanent", ""])
def test_an_unknown_scope_is_refused(deployment, scope):
    h, _, _ = make_harness(deployment, [SCOPE_OK, save(scope, "preference", {"preference": "short"}), "No."])
    r = ask(h, "sara", "Remember this", "c1")
    assert "scope must be" in last_result(r)["error"]


# ---------- 2. a permanent user_choice reaches a new chat of the same project and user only ----------
def cite_choice(subject_figure):
    def answer(msgs):
        rec = next(r for r in notebook_records(msgs) if r["type"] == "user_choice")
        return f"From your saved choice: {subject_figure} [[note:{rec['id']}]]."

    return answer


@pytest.mark.parametrize(
    ("chosen", "over"), [("1,150,000 USD", ["1,200,000 USD"]), ("480,000 USD", ["500,000 USD", "510,000 USD"])]
)
def test_a_user_choice_is_applied_in_a_new_chat_of_the_same_project_and_user(deployment, chosen, over):
    script = [
        SCOPE_OK,
        save(PERMANENT, "user_choice", choice("the budget figure", chosen, over)),
        "Saved your choice.",
        SCOPE_OK,
        cite_choice(chosen),
    ]
    h, main, _ = make_harness(deployment, script)
    ask(h, "sara", f"Use {chosen}", "c1")
    r = ask(h, "sara", "What budget figure do we use?", "c2")
    assert chosen in r.answer and r.removed == []
    assert r.sources[0]["kind"] == "user_choice" and r.sources[0]["chosen"] == chosen
    assert [x["content"]["chosen"] for x in notebook_records(main.seen[-1]["messages"])] == [chosen]


@pytest.mark.parametrize(("other_user", "other_project"), [("omar", "Enterprise"), ("sara", "Another deployment")])
def test_a_user_choice_is_not_visible_to_another_user_or_project(deployment, other_user, other_project):
    first = [SCOPE_OK, save(PERMANENT, "user_choice", choice("North revenue", "1,150,000 USD", ["1 USD"])), "Ok."]
    h, _, _ = make_harness(deployment, first)
    ask(h, "sara", "Use 1,150,000 USD", "c1")
    second = [SCOPE_OK, [("list_notes", {"scope": "both"})], "Nothing saved."]
    h2, main2, _ = make_harness(deployment, second, enterprise=other_project)
    r = ask(h2, other_user, "What do you remember?", "c9")
    assert last_result(r) == {"notes": []}
    assert notebook_records(main2.seen[-1]["messages"]) == []
    # the same project and user still has it, on disk
    h3, _, _ = make_harness(deployment, [])
    assert [n.type for n in h3.notebook.notes("sara", None)] == ["user_choice"]


@pytest.mark.parametrize(
    ("note_type", "content"),
    [
        ("preference", {"preference": "budget figure 1,150,000 USD"}),
        ("verified_fact", {"fact": "the budget figure is in the revenue column", "document": SALES}),
    ],
)
def test_only_a_user_choice_is_a_source_for_a_figure(deployment, note_type, content):
    def answer(msgs):
        rec = notebook_records(msgs)[0]
        return f"The budget figure is 1,150,000 USD [[note:{rec['id']}]]."

    script = [SCOPE_OK, save(PERMANENT, note_type, content), "Saved.", SCOPE_OK, answer]
    h, _, _ = make_harness(deployment, script)
    ask(h, "sara", "Remember this", "c1")
    r = ask(h, "sara", "What is the budget figure?", "c2")
    assert "1,150,000" not in r.answer and r.removed[0]["reason"] == "source not verified"


@pytest.mark.parametrize("stated", ["1,200,000 USD", "1,150,001 USD"])
def test_a_user_choice_figure_must_match_the_chosen_value(deployment, stated):
    script = [
        SCOPE_OK,
        save(PERMANENT, "user_choice", choice("North revenue", "1,150,000 USD", ["1,200,000 USD"])),
        "Saved.",
        SCOPE_OK,
        cite_choice(stated),
    ]
    h, _, _ = make_harness(deployment, script)
    ask(h, "sara", "Use the lower figure", "c1")
    r = ask(h, "sara", "North revenue?", "c2")
    assert stated.split()[0] not in r.answer and r.removed[0]["reason"].startswith("does not match")


# ---------- 3. chat notes end with their chat; permanent notes stay ----------
def two_notes():
    return [
        SCOPE_OK,
        save(CHAT, "preference", {"preference": "answer in short lines"})
        + save(PERMANENT, "preference", {"preference": "money in USD"}),
        "Saved both.",
    ]


def test_ending_a_chat_clears_its_chat_notes_and_keeps_permanent_ones(deployment):
    h, _, _ = make_harness(deployment, two_notes())
    ask(h, "sara", "Remember both", "c1")
    assert {n.scope for n in h.notebook.notes("sara", "c1")} == {CHAT, PERMANENT}
    c = TestClient(create_app(h))
    res = c.delete("/api/conversations/c1", headers={"Authorization": "Bearer sara-token"})
    assert res.json() == {"ended": True}
    assert [n.scope for n in h.notebook.notes("sara", "c1")] == [PERMANENT]
    assert h.conversations.history("sara", "c1") == []
    assert {e["kind"] for e in h.audit.tail(3)} >= {"chat_notebook_cleared", "conversation_ended"}


@pytest.mark.parametrize("how", ["expiry", "eviction"])
def test_an_expired_or_evicted_chat_loses_its_chat_notes(deployment, how):
    limits = Limits(max_conversations_per_user=1, conversation_ttl_seconds=60)
    h, _, _ = make_harness(deployment, two_notes(), limits=limits)
    now = [0.0]
    h.conversations.clock = lambda: now[0]
    ask(h, "sara", "Remember both", "c1")
    if how == "expiry":
        now[0] = 61.0
        h.conversations.context("sara", "c2")
    else:
        h.conversations.record("sara", "c2", "q", "a", {"internal"})
    assert [n.scope for n in h.notebook.notes("sara", "c1")] == [PERMANENT]


@pytest.mark.parametrize("restarts", [1, 2])
def test_a_restart_keeps_permanent_notes_and_ends_every_chat(deployment, restarts):
    h, _, _ = make_harness(deployment, two_notes())
    ask(h, "sara", "Remember both", "c1")
    for _ in range(restarts):
        h, _, _ = make_harness(deployment, [])
    notes = h.notebook.notes("sara", "c1")
    assert [(n.scope, n.content) for n in notes] == [(PERMANENT, {"preference": "money in USD"})]
    cleared = [e["record"] for e in h.audit.tail(100) if e["kind"] == "chat_notebooks_cleared"]
    assert cleared == [{"cause": "boot", "count": 1}]  # the first restart cleared the chat; later ones find none


def test_a_turn_with_no_chat_has_no_chat_notebook(deployment):
    h, _, _ = make_harness(deployment, [SCOPE_OK, save(CHAT, "preference", {"preference": "short"}), "No."])
    r = h.session(h.settings.users["sara"]).ask("Remember this")
    assert "belongs to no chat" in json.loads(r.trace[-1]["result"])["error"]


# ---------- 4. size limits ----------
@pytest.mark.parametrize("cap", [1, 2])
def test_a_write_past_the_record_limit_is_refused(deployment, cap):
    writes = [save(PERMANENT, "preference", {"preference": f"rule {i}"})[0] for i in range(cap + 1)]
    h, _, _ = make_harness(deployment, [SCOPE_OK, writes, "Done."], limits=Limits(notebook_max_records=cap))
    r = ask(h, "sara", "Remember these", "c1")
    results = [json.loads(t["result"]) for t in r.trace]
    assert all("note" in x for x in results[:cap])
    assert f"full ({cap} records)" in results[cap]["error"]
    assert len(h.notebook.notes("sara", "c1")) == cap


@pytest.mark.parametrize(("cap", "size"), [(300, 400), (600, 900)])
def test_a_write_past_the_byte_limit_is_refused(deployment, cap, size):
    big = {"preference": "x" * (size // 2)}
    writes = [save(CHAT, "preference", big)[0], save(CHAT, "preference", big)[0]]
    h, _, _ = make_harness(deployment, [SCOPE_OK, writes, "Done."], limits=Limits(notebook_max_bytes=cap))
    r = ask(h, "sara", "Remember these", "c1")
    errors = [json.loads(t["result"]).get("error", "") for t in r.trace]
    assert f"over its {cap}-byte limit" in errors[-1]
    assert len(h.notebook.notes("sara", "c1", (CHAT,))) == (1 if size // 2 < cap - 200 else 0)


def test_deleted_notes_are_purged_past_the_record_limit(tmp_path):
    nb = Notebook(tmp_path, "p", max_records=2)
    ids = []
    for i in range(5):
        n = nb.save("u", None, PERMANENT, "preference", {"preference": f"rule {chr(97 + i)}"}, "t", [], {}.get)
        nb.delete("u", None, PERMANENT, n.id, "t")
        ids.append(n.id)
    stored = json.loads(next((tmp_path / PERMANENT).glob("*.json")).read_text())["items"]["records"]
    assert [r["id"] for r in stored] == ids[-2:] and all(r["deleted"] for r in stored)


# ---------- 5. "what do you remember" returns both scopes ----------
@pytest.mark.parametrize("scope", ["both", PERMANENT, CHAT])
def test_list_notes_returns_the_scopes_asked_for(deployment, scope):
    script = [*two_notes(), SCOPE_OK, [("list_notes", {"scope": scope})], "Here is what I remember."]
    h, _, _ = make_harness(deployment, script)
    ask(h, "sara", "Remember both", "c1")
    r = ask(h, "sara", "What do you remember?", "c1")
    got = {(n["scope"], n["content"]["preference"]) for n in last_result(r)["notes"]}
    want = {(CHAT, "answer in short lines"), (PERMANENT, "money in USD")}
    assert got == {x for x in want if scope in ("both", x[0])}


def test_the_api_shows_both_scopes(deployment):
    h, _, _ = make_harness(deployment, two_notes())
    ask(h, "sara", "Remember both", "c1")
    c = TestClient(create_app(h))
    body = c.get("/api/notebook?conversation_id=c1", headers={"Authorization": "Bearer sara-token"}).json()
    assert [n["content"] for n in body["permanent"]] == [{"preference": "money in USD"}]
    assert [n["content"] for n in body["chat"]] == [{"preference": "answer in short lines"}]
    other = c.get("/api/notebook?conversation_id=c1", headers={"Authorization": "Bearer omar-token"}).json()
    assert other == {"permanent": [], "chat": []}


def test_list_notes_refuses_an_unknown_scope(deployment):
    h, _, _ = make_harness(deployment, [SCOPE_OK, [("list_notes", {"scope": "all"})], "No."])
    assert "scope must be" in last_result(ask(h, "sara", "What do you remember?", "c1"))["error"]


# ---------- 6. a deleted note no longer reaches the model ----------
@pytest.mark.parametrize("scope", [PERMANENT, CHAT])
def test_a_deleted_note_no_longer_reaches_the_model(deployment, scope):
    def delete(msgs):
        note = tool_results(msgs, "save_note")[-1]["note"]
        return [("delete_note", {"scope": scope, "id": note["id"]})]

    script = [
        SCOPE_OK,
        save(scope, "preference", {"preference": "keep a short summary first"})
        + save(scope, "preference", {"preference": "money in USD"}),
        delete,
        "Forgot it.",
        SCOPE_OK,
        "Ok.",
    ]
    h, main, _ = make_harness(deployment, script)
    ask(h, "sara", "Remember two things, then forget the second", "c1")
    ask(h, "sara", "Go on", "c1")
    sent = notebook_text(main.seen[-1]["messages"])
    assert "keep a short summary first" in sent and "money in USD" not in sent
    assert [e["record"]["action"] for e in h.audit.tail(10) if e["kind"] == "notebook"][-1] == "deleted"


@pytest.mark.parametrize("op", ["update_note", "delete_note"])
def test_a_deleted_note_cannot_be_changed_again(deployment, op):
    def again(msgs):
        note = tool_results(msgs, "save_note")[-1]["note"]
        args = {"scope": PERMANENT, "id": note["id"]}
        if op == "update_note":
            args |= {"type": "preference", "content": {"preference": "back"}}
        return [("delete_note", {"scope": PERMANENT, "id": note["id"]}), (op, args)]

    script = [SCOPE_OK, save(PERMANENT, "preference", {"preference": "short"}), again, "Done."]
    h, _, _ = make_harness(deployment, script)
    r = ask(h, "sara", "Forget it", "c1")
    assert "no live note" in last_result(r)["error"] and h.notebook.notes("sara", "c1") == []


# ---------- update, turn ids, and what the model cannot set ----------
@pytest.mark.parametrize(
    ("new_type", "new_content"),
    [
        ("preference", {"preference": "money in EUR"}),
        ("user_correction", {"correction": "the regions are North and South only"}),
    ],
)
def test_update_note_replaces_the_record_in_full(deployment, new_type, new_content):
    def update(msgs):
        note = notebook_records(msgs)[0]  # a new chat: the id comes from the notebook the model is shown
        return [("update_note", {"scope": PERMANENT, "id": note["id"], "type": new_type, "content": new_content})]

    script = [
        SCOPE_OK,
        save(PERMANENT, "preference", {"preference": "money in USD"}),
        "Saved.",
        SCOPE_OK,
        update,
        "Ok.",
    ]
    h, _, _ = make_harness(deployment, script)
    first = ask(h, "sara", "Use USD", "c1")
    created = json.loads(first.trace[-1]["result"])["note"]
    second = ask(h, "sara", "Change it", "c2")
    updated = last_result(second)["note"]
    assert (updated["id"], updated["type"], updated["content"]) == (created["id"], new_type, new_content)
    assert updated["created_turn"] == created["created_turn"] != updated["updated_turn"]
    assert set(updated) == {"id", "scope", "type", "content", "created_turn", "updated_turn"}
    assert len(h.notebook.notes("sara", None)) == 1


@pytest.mark.parametrize(
    "extra", [{"turn": "turn_mine"}, {"user": "omar"}, {"project": "Other"}, {"created_turn": "x"}]
)
def test_the_model_cannot_set_the_turn_user_or_project(deployment, extra):
    call = {"scope": PERMANENT, "type": "preference", "content": {"preference": "short"}, **extra}
    h, _, _ = make_harness(deployment, [SCOPE_OK, [("save_note", call)], "No."])
    r = ask(h, "sara", "Remember this", "c1")
    assert f"arguments.{next(iter(extra))} is not a known argument" in last_result(r)["error"]
    assert h.notebook.notes("sara", "c1") == [] and h.notebook.notes("omar", "c1") == []


def test_the_turn_id_comes_from_the_session(deployment):
    script = [SCOPE_OK, save(PERMANENT, "preference", {"preference": "short"}), "Ok."]
    script += [SCOPE_OK, save(PERMANENT, "preference", {"preference": "tables"}), "Ok."]
    h, _, _ = make_harness(deployment, script)
    turns = [last_result(ask(h, "sara", "Remember", c))["note"]["created_turn"] for c in ("c1", "c2")]
    assert all(t.startswith("turn_") for t in turns) and turns[0] != turns[1]
    entries = [e["record"] for e in h.audit.tail(20) if e["kind"] == "notebook"]
    assert [e["turn"] for e in entries] == turns and {e["user"] for e in entries} == {"sara"}


# ---------- the notebook carries the data classes of what wrote it ----------
@pytest.mark.parametrize(("user", "model"), [("omar", "open-model"), ("sara", "big-model")])
def test_notes_carry_the_data_classes_of_the_turn_that_wrote_them(deployment, user, model):
    fid = HR if user == "omar" else FID
    script = [
        SCOPE_OK,
        [("read_rows", {"file_id": fid})],
        save(PERMANENT, "preference", {"preference": "list people by team"}),
        "Saved.",
        SCOPE_OK,
        "Ok.",
    ]
    h, main, _ = make_harness(deployment, script)
    ask(h, user, "Read and remember", "c1")
    ask(h, user, "Anything new?", "c2")  # a new chat: no history, only the notebook
    assert main.seen[-1]["model"] == model


def test_the_notebook_follows_the_fixed_instructions(deployment):
    h, main, _ = make_harness(deployment, [SCOPE_OK, "Ok."])
    ask(h, "sara", "Hello", "c1")
    msgs = main.seen[-1]["messages"]
    assert msgs[0].role == "system" and "Rules that never change" in msgs[0].content
    assert msgs[1].role == "system" and msgs[1].content == render([]) == "Your notebook: no notes yet."


def test_a_corrupt_notebook_stops_unless_a_reset_is_allowed(deployment):
    h, _, _ = make_harness(deployment, [SCOPE_OK, save(PERMANENT, "preference", {"preference": "short"}), "Ok."])
    ask(h, "sara", "Remember", "c1")
    path = next((h.state_dir / "notebook" / PERMANENT).glob("*.json"))
    path.write_text('{"schema_version": 2, "kind": "notebook", "items": {"project": "Enterprise"}}')
    with pytest.raises(Exception, match="unreadable"):
        h.notebook.notes("sara", None)
    h2, _, _ = make_harness(deployment, [], allow_state_reset=True)
    assert h2.notebook.notes("sara", None) == [] and not path.exists()


def test_notebook_limits_must_be_positive(tmp_path):
    for bad in ({"max_records": 0}, {"max_bytes": 0}):
        with pytest.raises(ValueError, match="positive"):
            Notebook(tmp_path, "p", **bad)


GOOD = {
    "id": "note_x",
    "scope": PERMANENT,
    "type": "preference",
    "content": {"preference": "short"},
    "created_turn": "t",
    "updated_turn": "t",
    "deleted": False,
    "data_classes": [],
}


@pytest.mark.parametrize(
    "record",
    [["not", "an", "object"], {**GOOD, "scope": "global"}, {**GOOD, "type": "opinion"}, {**GOOD, "deleted": "no"}],
)
def test_a_stored_record_is_checked_when_read(record):
    with pytest.raises(ValueError):
        Note.from_dict(record)


@pytest.mark.parametrize("items", [[GOOD], {"project": "p", "user": "u", "records": {"a": GOOD}}])
def test_a_stored_notebook_is_checked_when_read(items):
    with pytest.raises(ValueError):
        _parse_document(items)
