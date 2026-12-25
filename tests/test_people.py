"""People and tokens changed at run time: what counts, what is refused, and what a restart keeps."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from kharness.cli import check_config
from kharness.config import ConfigError
from kharness.harness import hash_token, load_config
from kharness.people import MAX_TOKENS, PeopleError
from kharness.state import CorruptStateError
from kharness.types import ProviderError

from .conftest import make_harness
from .test_api import OMAR, SARA, client
from .test_thinking_providers import SCOPE

URL = "/api/admin/users"


def as_token(token):
    return {"Authorization": f"Bearer {token}"}


def add(c, person="lea", who=OMAR, **body):
    r = c.post(URL, headers=who, json={"id": person} | body)
    assert r.status_code == 200, r.text
    return as_token(r.json()["token"])


def me(c, who):
    r = c.get("/api/me", headers=who)
    return r.json() if r.status_code == 200 else r.status_code


def listed(c, person, who=OMAR):
    return next(p for p in c.get(URL, headers=who).json() if p["id"] == person)


def patch(c, person, who=OMAR, **body):
    return c.patch(f"{URL}/{person}", headers=who, json=body)


@pytest.mark.parametrize("groups", [["finance"], ["hr", "legal"], []])
def test_an_added_person_signs_in_at_once_and_after_a_restart_with_their_groups(deployment, groups):
    c, _, _ = client(deployment)
    lea = add(c, name="Lea", groups=groups)
    for _ in range(2):
        assert (me(c, lea)["id"], me(c, lea)["name"], me(c, lea)["admin"]) == ("lea", "Lea", False)
        files = {f["path"] for f in c.get("/api/files", headers=lea).json()}
        assert ("finance/sales.csv" in files) is ("finance" in groups)
        c, _, _ = client(deployment)


def test_only_the_hash_of_a_token_is_kept_and_only_its_id_is_shown(deployment):
    c, h, _ = client(deployment)
    lea = add(c)
    token = lea["Authorization"].split()[1]
    saved = (h.state_dir / "users.json").read_text()
    assert hash_token(token) in saved and token not in saved
    assert (h.state_dir / "users.json").stat().st_mode & 0o077 == 0
    audit = json.dumps(h.audit.tail(20))
    for secret in (token, hash_token(token)):
        assert secret not in json.dumps(c.get(URL, headers=OMAR).json()) and secret not in audit
    assert listed(c, "lea")["tokens"] == [{"id": hash_token(token)[:12], "expires": None, "expired": False}]


@pytest.mark.parametrize("person", ["lea", "sara"])
def test_a_disabled_person_is_out_at_once_and_after_a_restart_until_enabled(deployment, person):
    c, _, _ = client(deployment)
    who = add(c) if person == "lea" else SARA
    assert me(c, who)["id"] == person
    assert patch(c, person, disabled=True).status_code == 200
    for _ in range(2):
        assert me(c, who) == 401 and listed(c, person)["disabled"]
        c, _, _ = client(deployment)
    assert patch(c, person, disabled=False).status_code == 200
    assert me(c, who)["id"] == person and not listed(c, person)["disabled"]


def test_new_groups_and_the_admin_flag_count_from_the_next_request(deployment):
    c, _, _ = client(deployment)
    lea = add(c, groups=["hr"])
    assert c.get(URL, headers=lea).status_code == 403
    assert patch(c, "lea", groups=["finance", "finance"], name="Lea B").status_code == 200
    assert "finance/sales.csv" in {f["path"] for f in c.get("/api/files", headers=lea).json()}
    assert patch(c, "lea", admin=True).status_code == 200
    assert (listed(c, "lea", lea)["groups"], me(c, lea)["name"]) == (["finance"], "Lea B")
    assert patch(c, "lea", admin=False, groups=[]).status_code == 200
    assert c.get(URL, headers=lea).status_code == 403
    assert "finance/sales.csv" not in {f["path"] for f in c.get("/api/files", headers=lea).json()}


@pytest.mark.parametrize("field", [{"name": "S"}, {"groups": []}, {"admin": True}])
def test_a_config_users_own_fields_change_only_in_the_config(deployment, field):
    c, _, _ = client(deployment)
    before = listed(c, "sara")
    r = patch(c, "sara", **field, disabled=True)
    assert r.status_code == 409 and "config file" in r.json()["detail"]
    assert listed(c, "sara") == before and before["from_config"] and me(c, SARA)["id"] == "sara"


@pytest.mark.parametrize("person", ["lea", "sara"])
def test_tokens_are_issued_and_revoked_one_by_one(deployment, person):
    c, _, _ = client(deployment)
    first = add(c) if person == "lea" else SARA
    r = c.post(f"{URL}/{person}/tokens", headers=OMAR, json={})
    second = as_token(r.json()["token"])
    assert me(c, first)["id"] == me(c, second)["id"] == person
    first_id = hash_token(first["Authorization"].split()[1])[:12]
    assert c.delete(f"{URL}/{person}/tokens/{first_id}", headers=OMAR).status_code == 200
    for _ in range(2):  # a config token stays revoked over a restart, though the config still has it
        assert me(c, first) == 401 and me(c, second)["id"] == person
        assert [t["id"] for t in listed(c, person)["tokens"]] == [r.json()["token_id"]]
        c, _, _ = client(deployment)
    assert c.delete(f"{URL}/{person}/tokens/{first_id}", headers=OMAR).status_code == 404


@pytest.mark.parametrize("hours", [1, 48])
def test_a_token_stops_at_its_expiry(deployment, hours):
    c, h, _ = client(deployment)
    now = [datetime(2027, 1, 1, tzinfo=UTC)]
    h.now = lambda: now[0]
    ends = now[0] + timedelta(hours=hours)
    lea = add(c, expires=ends.isoformat())
    now[0] = ends - timedelta(seconds=1)
    assert me(c, lea)["id"] == "lea" and not listed(c, "lea")["tokens"][0]["expired"]
    now[0] = ends
    assert me(c, lea) == 401 and listed(c, "lea")["tokens"][0]["expired"]
    c.post(f"{URL}/lea/tokens", headers=OMAR, json={})  # the expired one goes when the next is issued
    assert [t["expired"] for t in listed(c, "lea")["tokens"]] == [False]


@pytest.mark.parametrize("expires", ["2020-01-01T00:00:00+00:00", "2030-01-01T00:00:00", "soon"])
def test_a_token_that_could_never_work_is_refused(deployment, expires):
    c, _, _ = client(deployment)
    assert c.post(URL, headers=OMAR, json={"id": "lea", "expires": expires}).status_code == 400
    assert c.post(f"{URL}/sara/tokens", headers=OMAR, json={"expires": expires}).status_code == 400
    assert "lea" not in {p["id"] for p in c.get(URL, headers=OMAR).json()}


def test_one_person_holds_a_bounded_number_of_tokens(deployment):
    c, _, _ = client(deployment)
    add(c)
    for _ in range(MAX_TOKENS - 1):
        assert c.post(f"{URL}/lea/tokens", headers=OMAR, json={}).status_code == 200
    assert c.post(f"{URL}/lea/tokens", headers=OMAR, json={}).status_code == 409


def test_the_last_admin_who_can_sign_in_stays(deployment):
    c, h, _ = client(deployment)
    omar_token = listed(c, "omar")["tokens"][0]["id"]
    refused = [
        lambda: patch(c, "omar", disabled=True),
        lambda: c.delete(f"{URL}/omar/tokens/{omar_token}", headers=OMAR),
    ]
    for call in refused:
        assert call().status_code == 409 and me(c, OMAR)["admin"]
    now = [datetime.now(UTC)]
    h.now = lambda: now[0]
    add(c, admin=True, expires=(now[0] + timedelta(hours=1)).isoformat())
    now[0] += timedelta(hours=2)
    assert refused[0]().status_code == 409  # the other admin's only token has expired
    noa = add(c, "noa", admin=True)
    assert refused[0]().status_code == 200 and me(c, OMAR) == 401
    assert patch(c, "noa", noa, admin=False).status_code == 409 and me(c, noa)["admin"]
    assert patch(c, "omar", noa, disabled=False).status_code == 200


def test_an_admin_who_lost_the_right_meanwhile_changes_nothing(deployment):
    _, h, _ = client(deployment)
    omar = h.settings.users["omar"]
    h.people.add(omar, "lea", "", [], True)
    lea = h.settings.users["lea"]
    h.people.change(omar, "lea", admin=False)
    saved = (h.state_dir / "users.json").read_text()
    for call in (
        lambda: h.people.add(lea, "x", "", [], True),
        lambda: h.people.change(lea, "omar", disabled=True),
        lambda: h.people.issue_token(lea, "lea"),
        lambda: h.people.revoke_token(lea, "omar", "0"),
    ):
        with pytest.raises(PermissionError):
            call()
    assert (h.state_dir / "users.json").read_text() == saved


@pytest.mark.parametrize("person", ["sara", "lea"])
def test_an_id_is_never_given_twice(deployment, person):
    c, _, _ = client(deployment)
    add(c)
    patch(c, person, disabled=True)
    assert c.post(URL, headers=OMAR, json={"id": person}).status_code == 409


@pytest.mark.parametrize("person", ["", "../x", "a b", "x" * 65])
def test_a_bad_id_or_group_is_refused(deployment, person):
    c, _, _ = client(deployment)
    assert c.post(URL, headers=OMAR, json={"id": person}).status_code == 422
    assert c.post(URL, headers=OMAR, json={"id": "ok", "groups": [person]}).status_code == 422
    assert patch(c, "sara", groups=[person]).status_code == 422


def test_users_and_strangers_manage_nobody(deployment):
    c, _, _ = client(deployment)
    calls = [("GET", URL), ("POST", URL), ("PATCH", f"{URL}/sara"), ("POST", f"{URL}/sara/tokens")]
    for method, path in [*calls, ("DELETE", f"{URL}/omar/tokens/0")]:
        body = None if method in ("GET", "DELETE") else {"id": "x"} if path == URL else {}
        assert c.request(method, path, headers=SARA, json=body).status_code == 403
        assert c.request(method, path, json=body).status_code == 401
    for method, path in [
        ("PATCH", f"{URL}/ghost"),
        ("POST", f"{URL}/ghost/tokens"),
        ("DELETE", f"{URL}/ghost/tokens/0"),
    ]:
        assert c.request(method, path, headers=OMAR, json=None if method == "DELETE" else {}).status_code == 404


def test_every_change_is_in_the_audit_log_with_who_made_it(deployment):
    c, h, _ = client(deployment)
    add(c, groups=["hr"])
    patch(c, "lea", disabled=True)
    t = c.post(f"{URL}/sara/tokens", headers=OMAR, json={}).json()["token_id"]
    c.delete(f"{URL}/sara/tokens/{t}", headers=OMAR)
    kinds = ("person_added", "person_changed", "token_issued", "token_revoked")
    got = [(e["kind"], e["record"]["user"], e["record"]["person"]) for e in h.audit.tail(20) if e["kind"] in kinds]
    assert got == list(zip(kinds, ["omar"] * 4, ["lea", "lea", "sara", "sara"], strict=True))


def test_a_change_that_cannot_be_saved_does_not_count(deployment, monkeypatch):
    c, h, _ = client(deployment)

    def full(*_a):
        raise OSError("disk full")

    monkeypatch.setattr("kharness.people.write_state", full)
    with pytest.raises(OSError, match="disk full"):
        h.people.change(h.settings.users["omar"], "sara", disabled=True)
    assert me(c, SARA)["id"] == "sara" and not listed(c, "sara")["disabled"]


# ---------- with a config file ----------
def write_config(tmp_path, deployment, users, **more):
    cfg = {
        "enterprise_name": "Enterprise",
        "scope": "Work.",
        "data_dir": str(deployment),
        "state_dir": str(tmp_path / "state"),
        "providers": [{"name": "local", "kind": "openai_compat", "base_url": "http://127.0.0.1:9/v1"}],
        "allowed_providers": ["local"],
        "models": [{"name": "m", "provider": "local", "model": "x", "data_classes": ["internal"]}],
        "roles": {"orchestrator": ["m"], "worker": ["m"]},
        "users": [{"id": i, "admin": i == "ops", "token_sha256": hash_token(i), **f} for i, f in users.items()],
    }
    path = tmp_path / "h.json"
    path.write_text(json.dumps(cfg | more))
    return path


OWNERS = {"ops": {}, "sara": {}, "cfo": {}, "hrd": {}}  # the last two own files in the example deployment


def test_an_added_person_may_own_files_in_the_permissions(tmp_path, deployment, capsys):
    path = write_config(tmp_path, deployment, OWNERS)
    h = load_config(path)
    h.people.add(h.settings.users["ops"], "lea", "", [], False)
    rules = json.loads((deployment / "permissions.json").read_text())
    text = json.dumps(rules)
    (deployment / "permissions.json").write_text(text.replace('"owner": "cfo"', '"owner": "lea"'))
    assert '"owner": "cfo"' in text and check_config(path, False) == 0
    assert "lea" in load_config(path).settings.users
    (deployment / "permissions.json").write_text(text.replace('"owner": "cfo"', '"owner": "nobody"'))
    assert check_config(path, False) == 2 and "nobody" in capsys.readouterr().out
    with pytest.raises(ConfigError, match="nobody"):
        load_config(path)


def test_the_config_wins_for_an_id_it_also_has_and_a_user_taken_out_is_gone(tmp_path, deployment):
    h = load_config(write_config(tmp_path, deployment, OWNERS | {"kim": {}}))
    ops = h.settings.users["ops"]
    lea, _ = h.people.add(ops, "lea", "Added", ["hr"], True)
    kim, _ = h.people.issue_token(ops, "kim")
    h.people.revoke_token(ops, "kim", hash_token("kim")[:12])
    h = load_config(write_config(tmp_path, deployment, OWNERS | {"lea": {"name": "Set", "groups": ["finance"]}}))
    u = h.authenticate(lea)
    assert (u.name, u.groups, u.admin) == ("Set", {"finance"}, False) and h.authenticate("lea").id == "lea"
    assert h.authenticate(kim) is None and "kim" not in {p["id"] for p in h.people.view()}
    fresh, _ = h.people.add(ops, "kim", "", [], False)  # their old token does not come back with the id
    assert h.authenticate(kim) is None and h.authenticate(fresh).id == "kim"
    h = load_config(write_config(tmp_path, deployment, OWNERS | {"kim": {}}))
    assert h.authenticate("kim") is None  # nor does the config token that was revoked
    assert h.authenticate(lea) is None and "lea" not in {p["id"] for p in h.people.view()}  # nor the admin they were


@pytest.mark.parametrize("bad", ["{", '{"schema_version": 2, "kind": "users", "items": [{"id": "../x"}]}', "twice"])
def test_an_unreadable_users_file_stops_the_boot_even_where_a_reset_is_allowed(tmp_path, deployment, bad):
    path = write_config(tmp_path, deployment, OWNERS, allow_state_reset=True)
    h = load_config(path)
    h.people.change(h.settings.users["ops"], "sara", disabled=True)
    saved = h.state_dir / "users.json"
    if bad == "twice":
        doc = json.loads(saved.read_text())
        bad = json.dumps(doc | {"items": doc["items"] * 2})
    saved.write_text(bad)
    with pytest.raises(CorruptStateError, match="disabled person"):
        load_config(path)
    assert saved.read_text() == bad


# ---------- open chats ----------
CHANGES = {
    "group taken": ({"groups": ["hr"]}, True),
    "admin flag taken": ({"admin": False}, True),
    "disabled": ({"disabled": True}, True),
    "group given": ({"groups": ["finance", "hr"]}, False),
    "renamed": ({"name": "L"}, False),
}


@pytest.mark.parametrize("meanwhile", [False, True])
@pytest.mark.parametrize("change", CHANGES)
def test_losing_a_right_ends_the_open_chats(deployment, monkeypatch, change, meanwhile):
    changes, ends = CHANGES[change]
    note = ("save_note", {"scope": "chat", "type": "user_correction", "content": {"correction": "Be brief"}})
    c, h, main = client(deployment, [SCOPE, [note], "The first answer.", SCOPE, "The second."])
    lea = add(c, groups=["finance"], admin=True)

    def lose():
        assert patch(c, "lea", **changes).status_code == 200

    if meanwhile:
        session = h.session

        def changed_while_answering(user, chat):
            s = session(user, chat)
            lose()
            return s

        monkeypatch.setattr(h, "session", changed_while_answering)
    ask = {"question": "First?", "conversation_id": "c1"}
    assert c.post("/api/ask", headers=lea, json=ask).status_code == 200
    monkeypatch.undo()
    if not meanwhile:
        lose()
    assert (h.conversations.listing("lea") == []) is ends
    assert (h.notebook.notes("lea", "c1", ("chat",)) == []) is ends
    patch(c, "lea", disabled=False)
    c.post("/api/ask", headers=lea, json=ask | {"question": "And?"})
    said = [m.content for m in main.seen[-1]["messages"] if m.role in ("user", "assistant") and m.content]
    assert said == (["And?"] if ends else ["First?", "The first answer.", "And?"])


def test_a_change_leaves_everyone_elses_chats_alone(deployment):
    c, h, _ = client(deployment, [SCOPE, "An answer."])
    c.post("/api/ask", headers=SARA, json={"question": "q", "conversation_id": "c1"})
    add(c, groups=["finance"])
    patch(c, "lea", disabled=True)
    assert [c["id"] for c in h.conversations.listing("sara")] == ["c1"]


def test_a_user_taken_out_of_the_config_owns_nothing_there_whatever_was_changed_about_them(tmp_path, deployment):
    h = load_config(write_config(tmp_path, deployment, OWNERS))
    h.people.change(h.settings.users["ops"], "cfo", disabled=True)
    with pytest.raises(ConfigError, match="cfo"):
        load_config(write_config(tmp_path, deployment, {k: v for k, v in OWNERS.items() if k != "cfo"}))


@pytest.mark.parametrize("cut", [1, 11])
def test_a_token_is_revoked_only_by_its_whole_id(deployment, cut):
    c, _, _ = client(deployment)
    token_id = listed(c, "sara")["tokens"][0]["id"]
    assert c.delete(f"{URL}/sara/tokens/{token_id[:cut]}", headers=OMAR).status_code == 404
    assert me(c, SARA)["id"] == "sara"


@pytest.mark.parametrize("meanwhile", [False, True])
@pytest.mark.parametrize("earlier", [0, 1])
def test_the_notes_of_a_turn_that_failed_go_with_the_right_to_the_file(deployment, meanwhile, earlier):
    fact = {"fact": "The south lost money", "document": "finance/sales.csv"}
    note = ("save_note", {"scope": "chat", "type": "verified_fact", "content": fact})
    c, h, main = client(deployment, [*[SCOPE, "Before."] * earlier, SCOPE, [note], SCOPE, "After."])
    lea = add(c, groups=["finance"])
    ask = {"question": "q", "conversation_id": "c1"}
    for _ in range(earlier):
        c.post("/api/ask", headers=lea, json=ask)
    complete, calls = main.complete, []

    def down_after_the_note(*a, **k):
        calls.append(1)
        if len(calls) > 2:
            if meanwhile:
                patch(c, "lea", groups=[])
            raise ProviderError("server", "down", 503)
        return complete(*a, **k)

    main.complete = down_after_the_note
    assert c.post("/api/ask", headers=lea, json=ask).status_code == 502
    main.complete = complete
    if not meanwhile:
        assert len(h.notebook.notes("lea", "c1", ("chat",))) == earlier  # a chat that was never begun keeps none
        patch(c, "lea", groups=[])
    assert h.notebook.notes("lea", "c1", ("chat",)) == []
    assert c.post("/api/ask", headers=lea, json=ask).status_code == 200
    assert "south" not in str([m.content for m in main.seen[-1]["messages"]])


def test_each_revoked_config_token_stays_revoked(tmp_path, deployment):
    users = OWNERS | {"kim": {"tokens": [{"sha256": hash_token("kim2")}, {"sha256": hash_token("kim3")}]}}
    path = write_config(tmp_path, deployment, users)
    h = load_config(path)
    issued = h.people.issue_token(h.settings.users["ops"], "kim")[0]
    for token in ("kim", "kim2"):
        h.people.revoke_token(h.settings.users["ops"], "kim", hash_token(token)[:12])
        for x in (h, load_config(path)):
            assert x.authenticate(token) is None and x.authenticate("kim") is None
            assert x.authenticate("kim3").id == x.authenticate(issued).id == "kim"


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("POST", URL, {"id": "lea", "expire": "2030-01-01T00:00:00+00:00"}),
        ("PATCH", f"{URL}/sara", {"disable": True}),
        ("POST", f"{URL}/sara/tokens", {"until": "2030-01-01T00:00:00+00:00"}),
    ],
)
def test_a_mistyped_field_is_refused_not_ignored(deployment, method, path, body):
    c, _, _ = client(deployment)
    before = c.get(URL, headers=OMAR).json()
    assert c.request(method, path, headers=OMAR, json=body).status_code == 422
    assert c.get(URL, headers=OMAR).json() == before


@pytest.mark.parametrize("groups", [["hr"], ["finance", "hr"]])
def test_the_audit_log_says_what_was_given(deployment, groups):
    c, h, _ = client(deployment)
    add(c, groups=groups, admin=True)
    patch(c, "lea", groups=groups[:1], admin=False)
    added, changed = [e["record"] for e in h.audit.tail(10) if e["kind"].startswith("person_")]
    assert (added["groups"], added["admin"]) == (groups, True)
    assert (changed["groups"], changed["admin"]) == (groups[:1], False)


@pytest.mark.parametrize("admin", [True, False])
def test_someone_the_config_took_over_and_then_dropped_is_gone(tmp_path, deployment, admin):
    h = load_config(write_config(tmp_path, deployment, OWNERS))
    token, _ = h.people.add(h.settings.users["ops"], "lea", "Lea", ["finance"], admin)
    assert load_config(write_config(tmp_path, deployment, OWNERS | {"lea": {}})).authenticate(token).id == "lea"
    h = load_config(write_config(tmp_path, deployment, OWNERS))
    assert h.authenticate(token) is None and "lea" not in {p["id"] for p in h.people.view()}


def test_a_boot_that_failed_changed_nobody(tmp_path, deployment):
    path = write_config(tmp_path, deployment, OWNERS)
    h = load_config(path)
    token, _ = h.people.add(h.settings.users["ops"], "lea", "Lea", ["finance"], True)
    formulas = h.state_dir / "formulas.json"
    good = formulas.read_text()
    formulas.write_text("{")
    with pytest.raises(CorruptStateError):
        load_config(write_config(tmp_path, deployment, OWNERS | {"lea": {}}))
    formulas.write_text(good)
    u = load_config(write_config(tmp_path, deployment, OWNERS)).authenticate(token)
    assert (u.name, u.groups, u.admin) == ("Lea", {"finance"}, True)


@pytest.mark.parametrize("chats", [2, 3])
def test_every_open_chat_ends_with_the_right(deployment, chats):
    c, h, _ = client(deployment, [SCOPE, "An answer."] * chats)
    lea = add(c, groups=["finance"])
    for n in range(chats):
        c.post("/api/ask", headers=lea, json={"question": "q", "conversation_id": f"c{n}"})
    assert len(h.conversations.listing("lea")) == chats
    patch(c, "lea", groups=[])
    assert h.conversations.listing("lea") == []


@pytest.mark.parametrize(("first", "second"), [("lea", "noor"), ("sam", "kim")])
def test_two_harnesses_on_one_folder_each_change_what_the_other_left(deployment, first, second):
    """The whole file is written at each change, so one that worked from what it read at its start would undo the other."""
    one, _, _ = make_harness(deployment, [])
    two, _, _ = make_harness(deployment, [])
    admin = one.settings.users["omar"]
    token, _ = one.people.add(admin, first, first.title(), ["finance"], False)
    two.people.add(admin, second, second.title(), ["hr"], False)
    assert two.authenticate(token).id == first  # it took the other's person on with its own change
    two.people.change(admin, first, disabled=True)
    with pytest.raises(PeopleError, match="already a person"):
        one.people.add(admin, second, "Somebody Else", [], False)
    assert one.authenticate(token) is None  # and so did the first one, also where its own change was refused
    again, _, _ = make_harness(deployment, [])
    for h in (one, two, again):
        assert {first: True, second: False}.items() <= {p["id"]: p["disabled"] for p in h.people.view()}.items()
