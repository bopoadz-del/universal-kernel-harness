"""An answer with figures that have no verified source goes back to the model once, and the exit check has the last word."""

import json

import pytest

from kharness import cli
from kharness.config import ConfigError, parse_config
from kharness.harness import load_config
from kharness.orchestrator import Budgets
from kharness.types import FINISH_REFUSED, FINISH_TRUNCATED, ModelResponse, ProviderError, ToolCall, Usage

from .conftest import make_harness
from .test_config_schema import GOOD
from .test_end_to_end import FID, SCOPE_OK

READ = [("read_rows", {"file_id": FID})]
QUESTION = "How did North do?"


def cells(messages):
    """North's revenue and cost pointers, from what the model was given."""
    row = next(json.loads(m.content)["rows"][0] for m in messages if m.role == "tool")
    return row["revenue"]["pointer"], row["cost"]["pointer"]


def one_missing(messages):
    return f"Revenue 1,200,000 [[src:{cells(messages)[0]}]] and cost 900,000."


def two_missing(messages):
    return "Revenue 1,200,000 and cost 900,000."


def all_tagged(messages):
    revenue, cost = cells(messages)
    return f"Revenue 1,200,000 [[src:{revenue}]] and cost 900,000 [[src:{cost}]]."


def ask(deployment, *steps, **budgets):
    h, model, _ = make_harness(deployment, [SCOPE_OK, READ, *steps], budgets=Budgets(**budgets))
    return h, model, h.ask(h.settings.users["sara"], QUESTION, "c1")


def test_the_model_is_told_which_figures_and_why_and_its_corrected_answer_is_shown(deployment):
    h, model, r = ask(deployment, one_missing, all_tagged)
    assert (r.answer, r.removed) == ("Revenue 1,200,000 [1] and cost 900,000 [2].", [])
    own, told = model.seen[-1]["messages"][-2:]
    assert (own.role, own.content) == ("assistant", one_missing(model.seen[1]["messages"] + model.seen[2]["messages"]))
    assert told.role == "user"
    assert "- 900,000: no source" in told.content
    assert "1,200,000" not in told.content  # that one was fine
    assert model.seen[-1]["tools"]  # it may read or work out what is missing
    record = h.audit.tail(1)[0]["record"]
    assert (record["removed"], [c["figure"] for c in record["corrected"]]) == ([], ["900,000"])


def test_it_may_call_a_formula_for_the_figure_it_had_worked_out_itself(deployment):
    inputs = {"revenue": {"value": 1200000, "unit": "USD"}, "cost": {"value": 900000, "unit": "USD"}}
    call = [("call_formula", {"name": "enterprise.net_margin", "inputs": inputs})]
    ids = []

    def cited(messages):
        ids.append(json.loads(messages[-1].content)["call_id"])
        return f"The margin is 25% [[calc:{ids[0]}]]."

    _, _, r = ask(deployment, "The margin is 25%.", call, cited)
    assert (r.answer, r.sources[0]["call"]) == ("The margin is 25% [1].", ids[0])


@pytest.mark.parametrize(
    ("first", "second", "shown"),
    [
        (one_missing, one_missing, "Revenue 1,200,000 [1] and cost [figure removed]."),
        (two_missing, one_missing, "Revenue 1,200,000 [1] and cost [figure removed]."),
        (one_missing, two_missing, "Revenue 1,200,000 [1] and cost [figure removed]."),
    ],
)
def test_the_check_has_the_last_word_and_the_better_answer_is_kept(deployment, first, second, shown):
    _, model, r = ask(deployment, first, second)
    assert r.answer == shown
    assert [x["figure"] for x in r.removed] == ["900,000"]
    assert model.script == []  # it was asked once more, not twice


def test_the_next_question_replays_the_answer_that_was_kept(deployment):
    h, _, _ = make_harness(deployment, [SCOPE_OK, READ, one_missing, two_missing], budgets=Budgets())
    session = h.session(h.settings.users["sara"], "c1")
    session.ask(QUESTION)
    assert session.reply.content.startswith("Revenue 1,200,000 [[src:")


@pytest.mark.parametrize("budgets", [{"correction_rounds": 0}, {"max_rounds": 2}, {"max_tokens": 44}])
def test_it_stays_within_the_budgets(deployment, budgets):
    _, model, r = ask(deployment, one_missing, **budgets)
    assert r.answer.endswith("cost [figure removed].")
    assert len(model.seen) == 3


def test_a_correction_that_spends_the_budget_leaves_the_first_answer(deployment):
    _, model, r = ask(deployment, one_missing, READ, all_tagged, max_tokens=59)
    assert r.answer == "Revenue 1,200,000 [1] and cost [figure removed]."
    assert len(model.script) == 1  # it was reading for the correction when the tokens were spent


def test_a_correction_that_runs_out_of_rounds_leaves_the_first_answer(deployment):
    _, model, r = ask(deployment, one_missing, READ, READ, max_rounds=4)
    assert r.answer == "Revenue 1,200,000 [1] and cost [figure removed]."
    assert (model.script, r.missing_note) == ([], "")


@pytest.mark.parametrize("second", ["", "  \n", "I cannot answer that.", "Costs were not checked."])
def test_a_correction_that_gives_up_what_was_verified_leaves_the_first_answer(deployment, second):
    h, _, r = ask(deployment, one_missing, second)
    assert r.answer == "Revenue 1,200,000 [1] and cost [figure removed]."
    assert h.audit.tail(1)[0]["record"]["answer"] == r.answer


@pytest.mark.parametrize(
    ("second", "shown"),
    [("", "It was [figure removed]."), (" \n", "It was [figure removed]."), ("Not in the files.", "Not in the files.")],
)
def test_a_first_answer_with_nothing_verified_can_be_taken_back_but_not_blanked(deployment, second, shown):
    _, _, r = ask(deployment, "It was 900,000.", second)
    assert r.answer == shown


def test_of_two_equally_good_answers_the_first_stands(deployment):
    def other(messages):
        return one_missing(messages).replace("Revenue", "Sales")

    _, _, r = ask(deployment, one_missing, other)
    assert r.answer.startswith("Revenue")


def workers_down(deployment):
    call = [("spawn_workers", {"tasks": [{"task": "read the cost", "file_ids": [FID]}]})]
    return make_harness(
        deployment, [SCOPE_OK, READ, one_missing, call], worker_script=[broken] * 20, budgets=Budgets()
    )[0]


def nobody_may_receive_it(deployment):
    def made_stricter(messages):
        h.catalogue.entries[FID].data_class = "restricted"
        return READ

    h, _, _ = make_harness(deployment, [SCOPE_OK, READ, one_missing, made_stricter], budgets=Budgets())
    h.router.profiles["local-main"].data_classes = {"public", "internal"}
    return h


@pytest.mark.parametrize("trouble", [workers_down, nobody_may_receive_it])
def test_what_breaks_the_correction_later_on_leaves_the_first_answer(deployment, trouble):
    h = trouble(deployment)
    r = h.ask(h.settings.users["sara"], QUESTION, "c1")
    assert r.answer == "Revenue 1,200,000 [1] and cost [figure removed]."
    record = h.audit.tail(1)[0]["record"]
    assert (record["answer"], [c["figure"] for c in record["corrected"]]) == (r.answer, ["900,000"])


SHAPES = [
    '{"values": ["900,000"]}',
    '{"values": [900000, null, ["p"]]}',
    '{"values": {"cost": {"value": 900000, "pointer": "p"}}}',
    '{"values": [{"value": 900000, "pointer": ["p"]}]}',
    '{"values": null}',
    '{"values": 900000}',
]


@pytest.mark.parametrize("reply", SHAPES)
def test_a_worker_may_reply_in_any_shape(deployment, reply):
    """What it gives without a pointer that verifies is rejected, and the turn goes on to its corrected answer."""
    call = [("spawn_workers", {"tasks": [{"task": "read the cost", "file_ids": [FID]}]})]
    script = [SCOPE_OK, READ, one_missing, call, all_tagged]
    h, model, _ = make_harness(deployment, script, worker_script=[reply], budgets=Budgets())
    r = h.ask(h.settings.users["sara"], QUESTION, "c1")
    assert r.answer == "Revenue 1,200,000 [1] and cost 900,000 [2]."
    (found,) = json.loads(model.seen[-1]["messages"][-1].content)["results"]
    assert (found["values"], bool(found["rejected"])) == ([], True)


@pytest.mark.parametrize("trouble", [RuntimeError("odd"), RecursionError(), KeyError("x")])
def test_a_fault_nobody_expected_leaves_the_first_answer_and_is_logged(deployment, monkeypatch, caplog, trouble):
    h, model, _ = make_harness(deployment, [SCOPE_OK, READ, one_missing], budgets=Budgets())

    def odd(messages):
        raise trouble

    model.script.append(odd)
    assert h.ask(h.settings.users["sara"], QUESTION, "c1").answer == "Revenue 1,200,000 [1] and cost [figure removed]."
    (logged,) = [r for r in caplog.records if "could not be corrected" in r.message]
    assert type(trouble).__name__ in logged.reason
    assert logged.exc_info[0] is type(trouble)
    model.script += [SCOPE_OK, odd]
    with pytest.raises(type(trouble)):  # with no answer to fall back on, it is still a failure
        h.ask(h.settings.users["sara"], QUESTION, "c2")


def test_half_a_tool_call_is_never_run(deployment):
    def half(messages):
        call = ToolCall("c1", "list_files", {})
        return ModelResponse("", [call], Usage(1, 1), "m", "scripted", finish=FINISH_TRUNCATED)

    _, _, r = ask(deployment, half, all_tagged)
    assert [t["tool"] for t in r.trace] == ["read_rows"]


def test_the_audit_names_only_what_the_model_was_asked_to_correct(deployment):
    h, _, _ = ask(deployment, one_missing, max_rounds=2)
    assert h.audit.tail(1)[0]["record"]["corrected"] == []


def test_without_an_answer_a_failure_is_still_a_failure(deployment):
    h, model, _ = make_harness(deployment, [SCOPE_OK, READ, *[broken] * 20], budgets=Budgets())
    with pytest.raises(ProviderError):
        h.ask(h.settings.users["sara"], QUESTION, "c1")
    assert len(model.script) >= 10  # it stopped there and asked for no closing answer


def refused(messages):
    return ModelResponse("", [], Usage(1, 1), "m", "scripted", finish=FINISH_REFUSED)


def broken(messages):
    raise ProviderError("server", "down", 500)


def cut_off(messages):
    return ModelResponse("Revenue 1,200,000 and", [], Usage(1, 1), "m", "scripted", finish=FINISH_TRUNCATED)


def late(messages):
    raise ProviderError("deadline", "the question's time is up")


@pytest.mark.parametrize("trouble", [refused, broken, cut_off, late])
def test_a_correction_nobody_gives_leaves_the_first_answer(deployment, trouble):
    h, model, _ = make_harness(deployment, [SCOPE_OK, READ, one_missing], budgets=Budgets())
    model.script += [trouble] * 20
    r = h.ask(h.settings.users["sara"], QUESTION, "c1")
    assert (r.answer, r.declined) == ("Revenue 1,200,000 [1] and cost [figure removed].", False)


def test_the_answer_kept_is_checked_again_as_everything_stands_at_the_exit(deployment):
    h, model, _ = make_harness(deployment, [SCOPE_OK, READ, one_missing], budgets=Budgets())

    def meanwhile(messages):
        h.catalogue.entries[FID].readers = ["group:board"]
        return two_missing(messages)

    model.script.append(meanwhile)
    r = h.ask(h.settings.users["sara"], QUESTION, "c1")
    assert "1,200,000" not in r.answer
    assert r.sources == []


def test_the_setting_is_checked_and_reaches_the_server(tmp_path, deployment):
    config = tmp_path / "h.json"
    config.write_text(json.dumps(GOOD | {"data_dir": str(deployment), "budgets": {"correction_rounds": 3}}))
    assert load_config(config).budgets.correction_rounds == 3
    assert parse_config(GOOD).budgets.correction_rounds == Budgets().correction_rounds == 1
    assert parse_config(GOOD | {"budgets": {"correction_rounds": 0}}).budgets.correction_rounds == 0
    with pytest.raises(ConfigError, match="correction_rounds"):
        parse_config(GOOD | {"budgets": {"correction_rounds": 6}})


@pytest.mark.parametrize(
    ("wanted", "said", "found"),
    [
        ("21.2%", "21.22%", True),
        ("21.2%", "21.26%", False),
        ("21.22%", "21.2%", True),
        ("505,884,317", "505,884,317.0039999", True),
        ("505,884,317", "505,884,318", False),
        ("12.8%", "12.834257303274652%", True),
        ("21.2%", "21.22", False),
    ],
)
def test_a_question_set_takes_the_same_figure_written_with_more_or_fewer_digits(wanted, said, found):
    misses = cli.score_answer({"expect": {"figures": [wanted]}}, f"It is {said} [1].", False, [], [{"n": 1}])
    assert (misses == []) is found
