"""A file that becomes more restricted takes everything written from it along: no stored text reaches a model not allowed
the class the file has now, whether it is kept in a chat, in a note, or in the turn that is still being answered."""

import json

import pytest

from kharness.notebook import Notebook
from kharness.types import PolicyError, ProviderError

from .conftest import ScriptedAdapter, make_harness
from .test_end_to_end import margin_script
from .test_thinking_providers import SCOPE

QUESTION = "What was North's net margin in October?"
PLAN = b"region,revenue\nNorth,1200\n"
CLOUD, LOCAL = (
    "big-model",
    "open-model",
)  # allowed public and internal; those and restricted. None is allowed confidential


def reclassify(deployment, data_class):
    """The admin edits permissions.json and restarts the service."""
    path = deployment / "permissions.json"
    rules = json.loads(path.read_text())
    rules["finance/*"]["data_class"] = data_class
    path.write_text(json.dumps(rules))


def ask(h, question, chat="c1"):
    return h.ask(h.settings.users["sara"], question, chat)


def got(adapter, text):
    """The models that were sent this text."""
    return {call["model"] for call in adapter.seen if any(text in (m.content or "") for m in call["messages"])}


def note(scope, kind="preference", **content):
    return [("save_note", {"scope": scope, "type": kind, "content": content or {"preference": "margins as percent"}})]


def read_plan(fid):
    return [("read_rows", {"file_id": fid})]


@pytest.mark.parametrize("between", [0, 2])  # turns that read nothing themselves and only pass the text on
def test_an_old_answer_goes_only_to_a_model_allowed_the_class_its_file_has_now(deployment, between):
    h, main, _ = make_harness(deployment, [*margin_script(), *[SCOPE, "As above."] * between])
    first = ask(h, QUESTION)
    for _ in range(between):
        ask(h, "Go on")
    assert {m.split(":")[1] for m in first.models} == {"cloud-main"} and "25%" in first.answer
    reclassify(deployment, "restricted")
    h, main, _ = make_harness(deployment, [SCOPE, "Again.", SCOPE, "And again."])
    ask(h, "And then?")
    assert got(main, first.answer) == {LOCAL}
    reclassify(deployment, "internal")  # the turn just answered was itself given restricted text: it stays with it
    h, main, _ = make_harness(deployment, [SCOPE, "Once more."])
    ask(h, "And now?")
    assert got(main, first.answer) == {LOCAL}


def test_an_old_chat_is_refused_when_no_model_may_receive_it_and_a_new_one_works(deployment):
    h, _, _ = make_harness(deployment, [*margin_script(), SCOPE, note("permanent"), "Saved."])
    first = ask(h, QUESTION)
    ask(h, "Remember that I want percent")
    reclassify(deployment, "confidential")
    h, main, _ = make_harness(deployment, [SCOPE, SCOPE, [("list_notes", {"scope": "permanent"})], "Hello."])
    with pytest.raises(PolicyError, match="confidential"):
        ask(h, "And then?")
    r = ask(h, "Hello", "c2")  # the note, written after that answer was read, is left out instead of stopping the chat
    assert r.answer == "Hello." and "1 more note(s) are left out" in main.seen[-2]["messages"][1].content
    assert json.loads(r.trace[0]["result"]) == {"notes": [], "left_out": "1: no model here may receive them"}
    assert got(main, first.answer) == got(main, "margins as percent") == set()


@pytest.mark.parametrize(("scope", "chat"), [("permanent", "c2"), ("chat", "c1")])
@pytest.mark.parametrize("updated", [False, True])
def test_a_note_goes_only_to_a_model_allowed_the_class_its_file_has_now(deployment, scope, chat, updated):
    h, _, _ = make_harness(deployment, [])
    fid = h.catalogue.file_id_for("finance/sales.csv")
    h.router.adapters["cloud"].script += [SCOPE, read_plan(fid), note(scope), "Saved."]
    ask(h, "Read and remember")
    if updated:  # by a turn that read nothing; in another chat for a permanent note
        saved = h.notes("sara", "c1", (scope,))[0]
        change = {
            "scope": scope,
            "id": saved.id,
            "type": "preference",
            "content": {"preference": "margins as percent!"},
        }
        h.router.adapters["cloud"].script += [SCOPE, [("update_note", change)], "Changed."]
        ask(h, "Add a mark", chat)
    reclassify(deployment, "restricted")
    h, main, _ = make_harness(deployment, [SCOPE, "Ok."])
    alone = h.session(h.settings.users["sara"], chat)  # the note by itself, with no turn replayed beside it
    assert "margins as percent" in alone.notebook_message().content and "restricted" in alone.data_classes()
    ask(h, "Anything?", chat)
    assert got(main, "margins as percent") == {LOCAL}


@pytest.mark.parametrize("scope", ["permanent", "chat"])
def test_a_note_keeps_the_class_it_was_written_under_when_the_file_is_opened_up_or_gone(deployment, scope):
    reclassify(deployment, "restricted")
    h, main, _ = make_harness(deployment, [])
    fid = h.catalogue.file_id_for("finance/sales.csv")
    main.script += [SCOPE, read_plan(fid), note(scope), "Saved."]
    ask(h, "Read and remember")
    for change in (lambda: reclassify(deployment, "internal"), (deployment / "files/finance/sales.csv").unlink):
        change()
        h, _, _ = make_harness(deployment, [])
        alone = h.session(h.settings.users["sara"], "c1")
        assert "margins as percent" in alone.notebook_message().content and "restricted" in alone.data_classes()


@pytest.mark.parametrize("stopped", ["no key", "not allowed", "no tools"])
def test_a_note_is_left_out_while_the_only_model_allowed_it_cannot_be_called(deployment, stopped):
    h, _, _ = make_harness(deployment, [])
    fid = h.catalogue.file_id_for("finance/sales.csv")
    h.router.adapters["cloud"].script += [SCOPE, read_plan(fid), note("permanent"), "Saved."]
    ask(h, "Read and remember")
    reclassify(deployment, "restricted")
    h, main, _ = make_harness(deployment, [SCOPE, "Hello.", SCOPE, "Hello again."])
    if stopped == "no key":
        h.router.adapters["local"] = ScriptedAdapter([])
        h.router.adapters["local"].ready = False
    elif stopped == "no tools":
        h.router.profiles["local-main"].supports_tools = False
    else:
        h.router.allowed_providers.discard("local")
    assert ask(h, "Hello", "c2").answer == "Hello." and got(main, "margins as percent") == set()
    h.router.adapters["local"] = main
    h.router.allowed_providers.add("local")
    h.router.profiles["local-main"].supports_tools = True
    ask(h, "Hello", "c3")  # back again once it can be
    assert got(main, "margins as percent") == {LOCAL}


def test_a_note_is_left_out_when_no_model_may_receive_it_together_with_what_was_read(deployment):
    """A model for each class is not enough: one of them has to be allowed both, or the note would stop the turn."""
    h, _, _ = make_harness(deployment, [])
    sara = h.settings.users["sara"]
    public = h.upload(sara, "prices.csv", PLAN, [], "public")[0].file_id
    private = h.upload(sara, "plan.csv", PLAN, [], "restricted")[0].file_id
    h.router.profiles["local-main"].data_classes = {"restricted"}
    session = h.session(sara, "c1")
    session.inherited_classes |= {"restricted"}
    h.notebook.save(
        "sara",
        "c1",
        "permanent",
        "preference",
        {"preference": "from a restricted file"},
        "t1",
        {"restricted"},
        lambda ref: None,
        files={private},
    )
    h.notebook.save(
        "sara",
        "c1",
        "permanent",
        "preference",
        {"preference": "from a public file"},
        "t1",
        {"public"},
        lambda ref: None,
        files={public},
    )
    shown = session.notebook_message().content
    assert "from a restricted file" in shown and "from a public file" not in shown and "1 more note(s)" in shown


@pytest.mark.parametrize("why", ["no model may", "its model cannot be called"])
@pytest.mark.parametrize("scope", ["permanent", "chat"])
def test_a_note_this_model_may_not_receive_can_be_deleted_without_its_text(deployment, scope, why):
    """The user reads the note's id on their own notebook and asks for it to be deleted."""
    h, _, _ = make_harness(deployment, [SCOPE, "Hello."])
    ask(h, "Hello")  # the chat is on disk, and its notebook with it
    fid = h.catalogue.file_id_for("finance/sales.csv")
    # what was read stays out of the chat's history, so that only the note can carry the class
    h.notebook.save(
        "sara",
        "c1",
        scope,
        "preference",
        {"preference": "margins as percent"},
        "t1",
        {"internal"},
        lambda ref: None,
        files={fid},
    )
    [kept] = h.notes("sara", "c1", (scope,))
    reclassify(deployment, "confidential" if why == "no model may" else "restricted")
    h, main, _ = make_harness(deployment, [SCOPE, [("delete_note", {"scope": scope, "id": kept.id})], "Deleted."])
    h.router.adapters["local"] = ScriptedAdapter([])
    h.router.adapters["local"].ready = why == "no model may"
    assert [n.id for n in h.notes("sara", "c1", (scope,))] == [kept.id]
    assert ask(h, f"Delete my note {kept.id}").answer == "Deleted."
    assert got(main, "margins as percent") == set() and got(main, kept.id) == {CLOUD}
    assert h.notes("sara", "c1", (scope,)) == []


def test_a_note_changed_by_another_chat_meanwhile_is_deleted_without_its_new_text(deployment):
    h, main, _ = make_harness(deployment, [])
    sara = h.settings.users["sara"]
    fid = h.upload(sara, "plan.csv", PLAN, [], "restricted")[0].file_id
    kept = h.notebook.save(
        "sara", "c1", "permanent", "preference", {"preference": "short"}, "t1", set(), lambda r: None
    )

    def changed_meanwhile(_messages):
        h.notebook.update(
            "sara",
            "c2",
            "permanent",
            kept.id,
            "preference",
            {"preference": "from the plan"},
            "t2",
            {"restricted"},
            lambda ref: None,
            files={fid},
        )
        return [("delete_note", {"scope": "permanent", "id": kept.id})]

    main.script += [SCOPE, changed_meanwhile, "Deleted."]
    ask(h, "Delete my note")
    assert got(main, "short") == {CLOUD} and got(main, "from the plan") == set() and h.notes("sara", None) == []


def test_a_changed_note_keeps_the_files_it_was_first_written_from(tmp_path):
    book = Notebook(tmp_path, "p")
    text = {"preference": "short"}
    first = book.save("u", "c", "chat", "preference", text, "t1", ["internal"], str, files=["f_b", "f_a"])
    book.update("u", "c", "chat", first.id, "preference", text, "t2", ["public"], str, files=["f_c"])
    [kept] = book.notes("u", "c")
    assert (kept.files, kept.data_classes) == (["f_a", "f_b", "f_c"], ["internal", "public"])


def test_a_note_of_an_earlier_release_follows_the_document_it_names(deployment):
    fact = {"fact": "revenue is by region", "document": "finance/sales.csv"}
    h, _, _ = make_harness(deployment, [SCOPE, note("permanent", "verified_fact", **fact), "Saved."])
    ask(h, "Remember")
    path = next((h.state_dir / "notebook" / "permanent").glob("*.json"))
    doc = json.loads(path.read_text())
    for record in doc["items"]["records"]:
        del record["files"]
    path.write_text(json.dumps(doc))
    reclassify(deployment, "restricted")
    h, main, _ = make_harness(deployment, [SCOPE, "Ok."])
    ask(h, "Anything?", "c2")
    assert got(main, "revenue is by region") == {LOCAL}


def test_an_answer_written_from_a_note_follows_the_file_behind_the_note(deployment):
    h, _, _ = make_harness(deployment, [])
    fid = h.catalogue.file_id_for("finance/sales.csv")
    h.router.adapters["cloud"].script += [
        SCOPE,
        read_plan(fid),
        note("permanent"),
        "Saved.",
        SCOPE,
        "You like percent.",
    ]
    ask(h, "Read and remember")
    ask(h, "What do I like?", "c2")
    sara = h.settings.users["sara"]
    h.notebook.delete("sara", None, "permanent", h.notes("sara", None, ("permanent",))[0].id, "t")
    reclassify(deployment, "restricted")
    h, main, _ = make_harness(deployment, [SCOPE, "Ok."])
    ask(h, "And then?", "c2")
    assert got(main, "You like percent.") == {LOCAL}
    # losing the right to read a file hides the answers that read it, not every answer that was shown a note
    sara.groups.clear()
    assert [t["hidden"] for t in h.transcript(sara, "c1")["turns"]] == [True]
    assert [t["hidden"] for t in h.transcript(sara, "c2")["turns"]] == [False, False]


@pytest.mark.parametrize("then", ["the next call", "a worker"])
def test_a_file_reclassified_during_a_turn_stops_the_text_already_read(deployment, then):
    h, main, workers = make_harness(deployment, [])
    sara = h.settings.users["sara"]
    fid = h.upload(sara, "plan.csv", PLAN, [], "internal")[0].file_id
    task = {"tasks": [{"task": "sum 1200", "file_ids": [fid]}]}

    def upload_again(messages):
        h.upload(sara, "plan.csv", PLAN, [], "restricted")
        return main.script.pop(0)

    more = [("spawn_workers", task)] if then == "a worker" else [("list_files", {})]
    main.script += [SCOPE, read_plan(fid), upload_again, more, "Done."]
    r = ask(h, "Read the plan")
    # the call that was running when the class changed had been sent already; nothing after it goes to the cloud
    assert [c["model"] for c in main.seen] == [CLOUD, CLOUD, CLOUD, LOCAL] and workers.seen == []
    assert r.trace[-1]["ok"] is (then != "a worker")


@pytest.mark.parametrize("retryable", [True, False])
def test_neither_a_retry_nor_a_fallback_sends_text_whose_class_went_up_meanwhile(deployment, retryable):
    h, main, _ = make_harness(deployment, [], cloud_classes=("public", "internal"))
    sara = h.settings.users["sara"]
    h.router.roles["orchestrator"] = ["cloud-main", "cloud-worker", "local-main"]
    h.router.adapters["cloudw"] = main
    fid = h.upload(sara, "plan.csv", PLAN, [], "internal")[0].file_id

    def upload_again_and_fail(messages):
        h.upload(sara, "plan.csv", PLAN, [], "restricted")
        raise ProviderError("overloaded" if retryable else "bad_request", "no", 503 if retryable else 400)

    main.script += [SCOPE, read_plan(fid), upload_again_and_fail, "From the local one."]
    r = ask(h, "Read the plan")
    assert [c["model"] for c in main.seen] == [CLOUD, CLOUD, CLOUD, LOCAL] and r.answer == "From the local one."
