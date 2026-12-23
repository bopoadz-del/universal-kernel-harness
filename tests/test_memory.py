"""Conversation memory: where an item comes from, how long it stays, what taint it carries, and that it is no source."""

import json
from dataclasses import replace

import pytest

from kharness.contract import DENIED, INVALID, OK
from kharness.formulas import CallRecord
from kharness.harness import Limits
from kharness.memory import PROVENANCE

from .conftest import SALES_CSV, make_harness
from .services import Clock, connect, incoming, messaging_config, text_message
from .test_conformance import REVENUE, returned
from .test_doors_contract import run, session, traces
from .test_end_to_end import FID, HR, SCOPE_OK


def write(s, text, provenance="user_stated", **more):
    return run(s, "write_memory", text=text, provenance=provenance, **{"retention": "chat"} | more)


def read(s):
    return run(s, "read_memory")


def texts(out):
    return [i["text"] for i in out["items"]]


# ---------- never a source of figures ----------
@pytest.mark.parametrize(
    "text",
    [
        "North made 1,200,000 USD",
        "North made 1200000 [[src:nowhere]]",
        "North made 1,300,000 [[src:{revenue}]] USD",
        "Revenue doubled",
        "About twelve thousand",
        "Margin is 25% [[calc:{calc}]]",
        "Choose 5 [[note:note_1]]",
        "It was 5 [[memory:mem_1]]",
        "See [[calc:{calc}]]",
    ],
)
@pytest.mark.parametrize("provenance", PROVENANCE)
def test_a_figure_is_kept_only_with_the_pointer_of_the_file_that_says_it(deployment, text, provenance):
    h, _, _ = make_harness(deployment, [])
    s = session(h)
    run(s, "read_rows", file_id=FID)
    margin = {"revenue": {"value": 1200000, "unit": "USD"}, "cost": {"value": 900000, "unit": "USD"}}
    calc = run(s, "call_formula", name="enterprise.net_margin", inputs=margin)["call_id"]
    out = write(s, text.format(revenue=REVENUE, calc=calc), provenance)
    assert out["status"] == DENIED
    assert read(s)["items"] == []


def test_also_a_figure_the_user_just_stated_needs_its_file(deployment):
    h, _, _ = make_harness(deployment, [])
    s = session(h)
    s.question = "Our budget is 5,000 USD"
    assert write(s, "The budget is 5,000 USD")["status"] == DENIED


def test_provenance_and_pointer_go_together(deployment):
    h, _, _ = make_harness(deployment, [])
    s = session(h)
    run(s, "read_rows", file_id=FID)
    cited = f"North made 1,200,000 [[src:{REVENUE}]] USD"
    assert write(s, cited, "user_stated")["status"] == INVALID
    assert write(s, cited, "model_inference")["status"] == INVALID
    assert write(s, "North comes first", "from_source")["status"] == INVALID
    assert write(s, cited, "from_source")["item"]["provenance"] == "from_source"
    assert write(s, "North comes first", "model_inference")["item"]["provenance"] == "model_inference"


def test_a_pointer_outside_the_files_is_not_kept(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    connect(h, monkeypatch)
    s = session(h)
    cell = run(s, "read_sheet", sheet="register")["spans"][1]
    out = write(s, f"Steel is {cell['value']} [[src:{cell['pointer']}]]", "from_source")
    assert out["status"] == DENIED
    assert "only a pointer into a file" in out["reason"]


ANSWERS = [
    ("North made 1,200,000 USD.", "North made [figure removed] USD."),
    ("North made 1,200,000 [[memory:{id}]] USD.", "North made [figure removed]"),
    ("North made 1,200,000 [[src:{id}]] USD.", "North made [figure removed]"),
]


@pytest.mark.parametrize(("answer", "shown"), ANSWERS)
def test_an_answer_cannot_take_a_figure_from_a_memory(deployment, answer, shown):
    h, model, _ = make_harness(deployment, [])
    sara = h.settings.users["sara"]
    keep = {"text": "North did well", "provenance": "model_inference", "retention": "chat"}
    model.script += [SCOPE_OK, [("write_memory", keep)], "Kept."]
    h.ask(sara, "Keep it", "c1")
    say = lambda m: answer.format(id=returned(m, "read_memory")["items"][0]["id"])  # noqa: E731
    model.script += [SCOPE_OK, [("read_memory", {})], say]
    r = h.ask(sara, "What about North?", "c1")
    assert r.answer.startswith(shown)
    assert len(r.removed) == 1
    assert r.sources == []


def test_a_kept_figure_is_cited_to_its_file_in_a_later_turn(deployment):
    h, model, _ = make_harness(deployment, [])
    sara = h.settings.users["sara"]
    text = f"North made 1,200,000 [[src:{REVENUE}]] USD"
    model.script += [
        SCOPE_OK,
        [("read_rows", {"file_id": FID})],
        [("write_memory", {"text": text, "provenance": "from_source", "retention": "chat"})],
        "Kept.",
    ]
    h.ask(sara, "Keep North's revenue", "c1")
    model.script += [SCOPE_OK, [("read_memory", {})], lambda m: returned(m, "read_memory")["items"][0]["text"]]
    r = h.ask(sara, "What was it?", "c1")
    assert r.answer == "North made 1,200,000 [1] USD"
    assert (r.sources[0]["kind"], r.sources[0]["path"]) == ("file", "finance/sales.csv")


@pytest.mark.parametrize("change", ["other value", "other version"])
def test_a_kept_figure_is_withheld_once_its_file_says_otherwise(deployment, change):
    h, _, _ = make_harness(deployment, [])
    s = session(h)
    run(s, "read_rows", file_id=FID)
    assert write(s, f"North made 1,200,000 [[src:{REVENUE}]] USD", "from_source")["status"] == OK
    path = deployment / "files" / "finance" / "sales.csv"
    if change == "other value":
        path.write_text(SALES_CSV.replace("1200000", "1300000"))
    else:
        path.write_text(SALES_CSV + "East,2026-10,1,1\n")
    h.catalogue.ingest(path)
    out = read(session(h))
    assert out["items"][0]["text"] is None
    assert "read the file again" in out["items"][0]["withheld"]
    assert "1,200,000" not in json.dumps(out)


# ---------- taint ----------
def test_what_was_read_under_protection_stays_protected_in_every_turn_that_loads_it(deployment):
    h, model, _ = make_harness(deployment, [])
    omar = h.settings.users["omar"]
    model.script += [
        SCOPE_OK,
        [("read_rows", {"file_id": HR})],
        [("write_memory", {"text": "Salaries are by employee", "provenance": "model_inference", "retention": "chat"})],
        "Kept.",
    ]
    h.ask(omar, "Keep how salaries are listed", "c1")
    (item,) = h.memory.items("omar", "c1")
    assert set(item.data_classes) == {"internal", "restricted"}
    assert item.files == [HR]

    s = session(h, "omar")
    assert s.data_classes() == {"internal"}
    out = read(s)
    assert out["items"][0]["taint"] == ["internal", "restricted"]
    assert s.data_classes() == {"internal", "restricted"}  # every later model call of this session is routed by it
    assert HR in s.files()

    second = write(s, "They are sorted by name", "model_inference")  # and what this turn writes carries it on
    assert second["item"]["taint"] == ["internal", "restricted"]
    third = session(h, "omar")
    read(third)
    assert "restricted" in third.data_classes()


def test_a_model_not_allowed_the_class_never_gets_the_item(deployment):
    """The loop: the turn that loads the item moves to the local model, the only one allowed restricted data."""
    h, model, _ = make_harness(deployment, [])
    omar = h.settings.users["omar"]
    keep = {"text": "Salaries are by employee", "provenance": "model_inference", "retention": "chat"}
    model.script += [SCOPE_OK, [("read_rows", {"file_id": HR})], [("write_memory", keep)], "Kept."]
    h.ask(omar, "Keep it", "c1")
    model.seen.clear()
    h.conversations._users.clear()  # nothing of the first turn is replayed: only the memory carries the class
    model.script += [SCOPE_OK, [("read_memory", {})], "By employee."]
    h.ask(omar, "How are they listed?", "c1")
    asked, loaded = model.seen[1], model.seen[2]
    assert asked["model"] == "big-model"
    assert "Salaries" not in json.dumps([m.content for m in asked["messages"]])
    assert loaded["model"] == "open-model"
    assert "Salaries" in json.dumps([m.content for m in loaded["messages"]])


def test_an_item_nobody_here_may_receive_is_left_out(deployment):
    h, _, _ = make_harness(deployment, [])
    s = session(h, "omar")
    run(s, "read_rows", file_id=HR)
    write(s, "Salaries are by employee", "model_inference")
    h.router.profiles["local-main"].data_classes = {"public", "internal"}
    later = session(h, "omar")
    out = read(later)
    assert (out["items"], out["left_out"]) == ([], 1)
    assert later.data_classes() == {"internal"}


def test_a_file_made_stricter_or_taken_away_takes_its_items_along(deployment):
    h, _, _ = make_harness(deployment, [])
    s = session(h)
    run(s, "read_rows", file_id=FID)
    write(s, "Listed by region", "model_inference")
    h.catalogue.entries[FID].data_class = "restricted"
    later = session(h)
    assert texts(read(later)) == ["Listed by region"]
    assert "restricted" in later.data_classes()
    h.catalogue.entries[FID].readers = ["group:board"]
    assert read(session(h))["left_out"] == 1


def test_the_class_of_a_sheet_and_of_a_message_goes_into_memory(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    connect(h, monkeypatch)
    h.sheets.sheets["register"] = type(h.sheets.sheets["register"])(
        **vars(h.sheets.sheets["register"]) | {"data_class": "restricted"}
    )
    h.messaging.inbound_class = "restricted"
    h.receive(*incoming(text_message("m1", "Bring sand")))
    for tool, arguments in (("read_sheet", {"sheet": "register"}), ("read_messages", {})):
        s = session(h, conversation=tool)
        assert run(s, tool, **arguments)["status"] == OK
        write(s, "Sand is needed", "model_inference")
        later = session(h, conversation=tool)
        read(later)
        assert "restricted" in later.data_classes()


# ---------- scope and retention ----------
def test_a_memory_belongs_to_one_user_and_one_chat(deployment):
    h, _, _ = make_harness(deployment, [])
    write(session(h), "North first")
    assert texts(read(session(h))) == ["North first"]
    assert read(session(h, conversation="c2"))["items"] == []
    assert read(session(h, "omar"))["items"] == []
    out = write(h.session(h.settings.users["sara"], None), "x")
    assert (out["status"], "no chat" in out["reason"]) == (DENIED, True)


def test_an_item_goes_at_its_date_and_from_the_disk_as_well(deployment):
    h, _, _ = make_harness(deployment, [])
    clock = h.now = Clock()
    out = write(session(h), "Crane is out", retention="until", until=clock.after(hours=2))
    assert out["item"]["until"] == clock.after(hours=2)
    write(session(h), "North first")
    clock.move(hours=1, minutes=59)
    assert len(read(session(h))["items"]) == 2
    clock.move(minutes=1)
    assert texts(read(session(h))) == ["North first"]
    assert "Crane" not in "".join(p.read_text() for p in (h.state_dir / "memory").glob("*.json"))


@pytest.mark.parametrize(
    ("more", "says"),
    [
        ({"retention": "until"}, "give until"),
        ({"retention": "chat", "until": "2030-01-01T00:00:00+00:00"}, "give until"),
        ({"retention": "until", "until": "soon"}, "ISO 8601"),
        ({"retention": "until", "until": "2030-01-01T00:00:00"}, "offset"),
        ({"retention": "until", "until": "2020-01-01T00:00:00+00:00"}, "past"),
    ],
)
def test_a_retention_that_makes_no_sense_is_refused(deployment, more, says):
    h, _, _ = make_harness(deployment, [])
    out = write(session(h), "x", **more)
    assert (out["status"], says in out["reason"]) == (INVALID, True)


def test_the_memory_ends_with_its_chat_and_at_boot_when_the_chat_is_gone(deployment):
    h, model, _ = make_harness(deployment, [])
    sara = h.settings.users["sara"]
    keep = [("write_memory", {"text": "North first", "provenance": "user_stated", "retention": "chat"})]
    for chat in ("c1", "c2"):
        model.script += [SCOPE_OK, keep, "Kept."]
        h.ask(sara, "Keep it", chat)
    folder = h.state_dir / "memory"
    assert len(list(folder.glob("*.json"))) == 2
    h.end_conversation(sara, "c1")
    assert len(list(folder.glob("*.json"))) == 1
    again, _, _ = make_harness(deployment, [])
    assert texts(read(session(again, conversation="c2"))) == ["North first"]
    write(session(again, conversation="never-kept"), "x")
    third, _, _ = make_harness(deployment, [])
    assert len(list(folder.glob("*.json"))) == 1
    assert third.audit.tail(20)[-1]["record"] == {"cause": "boot", "count": 1}


def test_the_memory_is_bounded(deployment):
    h, _, _ = make_harness(deployment, [], limits=Limits(memory_max_items=2, memory_max_chars=30))
    assert write(session(h), "a" * 20)["status"] == OK
    out = write(session(h), "b" * 11)
    assert (out["status"], "30 characters" in out["reason"]) == (DENIED, True)
    assert write(session(h), "b" * 10)["status"] == OK
    assert "full (2 items)" in write(session(h), "c")["reason"]
    assert write(session(h), "")["status"] == INVALID
    assert write(session(h), "d" * 2001)["status"] == INVALID


def test_every_write_and_read_is_traced(deployment):
    h, _, _ = make_harness(deployment, [])
    s = session(h)
    write(s, "North first")
    write(s, "It was 5,000 USD")
    read(s)
    assert [(t["tool"], t["status"]) for t in traces(h)] == [
        ("write_memory", OK),
        ("write_memory", DENIED),
        ("read_memory", OK),
    ]


def test_a_memory_tag_verifies_nothing_even_with_the_id_of_a_real_call(deployment):
    h, _, _ = make_harness(deployment, [])
    s = session(h)
    s.call_records["calc_1"] = CallRecord("calc_1", "enterprise.x", 1, {}, 5.0, "USD")
    assert s._check("It is 5 [[calc:calc_1]] USD", "").passed
    assert not s._check("It is 5 [[memory:calc_1]] USD", "").passed


def test_an_item_changed_on_the_disk_is_checked_against_its_file_again(deployment):
    h, _, _ = make_harness(deployment, [])
    s = session(h)
    run(s, "read_rows", file_id=FID)
    assert write(s, f"North made 1,200,000 [[src:{REVENUE}]] USD", "from_source")["status"] == OK
    (path,) = h.memory.root.glob("*.json")
    path.write_text(path.read_text().replace("1,200,000", "9,200,000"))
    (item,) = read(session(h))["items"]
    assert (item["text"], "says something else" in item["withheld"]) == (None, True)


def test_the_class_of_a_file_behind_a_note_goes_into_memory_as_it_is_now(deployment):
    h, _, _ = make_harness(deployment, [])
    s = session(h)
    s.noted_files.add(FID)  # as a turn that was shown a note resting on that file
    write(s, "Listed by region", "model_inference")
    h.catalogue.entries[FID].data_class = "restricted"
    h.router.profiles["local-main"].data_classes = {"public", "internal"}
    out = read(session(h))
    assert (out["items"], out["left_out"]) == ([], 1)


@pytest.mark.parametrize("change", ["group lost", "class raised"])
def test_a_sheet_taken_away_or_made_stricter_takes_along_what_rests_on_it(deployment, monkeypatch, change):
    h, model, _ = make_harness(deployment, [])
    connect(h, monkeypatch)
    sara = h.settings.users["sara"]
    keep = {"text": "Steel comes first", "provenance": "model_inference", "retention": "chat"}
    model.script += [SCOPE_OK, [("read_sheet", {"sheet": "register"})], [("write_memory", keep)], "Steel comes first."]
    h.ask(sara, "What comes first?", "c1")
    if change == "group lost":
        sara.groups.clear()
        assert read(session(h))["left_out"] == 1
        assert h.transcript(sara, "c1")["turns"][0]["hidden"] is True
    else:
        sheet = h.sheets.sheets["register"]
        h.sheets.sheets["register"] = replace(sheet, data_class="restricted")
        later = session(h)
        assert texts(read(later)) == ["Steel comes first"]
        assert "restricted" in later.data_classes()


@pytest.mark.parametrize("read", ["read_messages", "read_memory", "list_actions"])
def test_what_was_kept_under_a_stricter_class_still_counts_with_it(deployment, monkeypatch, read):
    h, _, _ = make_harness(deployment, [])
    services, clock = connect(h, monkeypatch, messaging_config(inbound_data_class="restricted"))
    h.receive(*incoming(text_message("m1", "The gate word is tulip")))
    first = session(h)
    run(first, "read_messages")
    run(first, "write_memory", text="Gate word: tulip", provenance="model_inference", retention="chat")
    run(first, "schedule_step", at=clock.after(hours=1), tool="remind", arguments={"text": "Tulip"})
    h.messaging.inbound_class = "internal"
    later = session(h)
    assert run(later, read)["status"] == "OK"
    assert "restricted" in later.data_classes()
    assert run(later, "send_message", to="crew", text="The gate word is tulip")["status"] == "DENIED"
    assert services.sent == []
