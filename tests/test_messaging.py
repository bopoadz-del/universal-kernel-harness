"""Messages in: signed, kept once, for a known sender, with attachments through the ordinary upload; and out."""

import json
import threading

import httpx
import pytest
from fastapi.testclient import TestClient

from kharness.api import MAX_DELIVERY_BYTES, create_app
from kharness.config import ConfigError, MessagingSpec
from kharness.contract import INVALID, OK
from kharness.harness import MAX_FILENAME_BYTES, Limits, build_messaging
from kharness.messaging import stored_name
from kharness.providers.base import InboundMessage

from .conftest import make_harness
from .services import SECRETS, SENDER, connect, document_message, incoming, messaging_config, text_message
from .test_doors_contract import rows, run, session

TAKEN = {"received": 1, "repeated": 0, "refused": 0}


def inbox(h, user="sara", **arguments):
    return run(session(h, user), "read_messages", **arguments)


# ---------- in ----------
def test_a_message_becomes_a_structured_turn(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    connect(h, monkeypatch)
    assert h.receive(*incoming(text_message("m1", "We need 40 units by Friday"))) == TAKEN
    out = inbox(h)
    (message,) = out["messages"]
    assert message == {
        "message_id": "m1",
        "sender": SENDER,
        "timestamp": "2026-09-21T14:13:20+00:00",
        "attachments": [],
        "pointer": message["pointer"],
        "body": "We need 40 units by Friday",
    }
    (span,) = out["spans"]
    assert (span["kind"], span["pointer"], span["sender"]) == ("message", message["pointer"], SENDER)
    assert out.get("no_span") is None
    assert inbox(h, "omar")["messages"] == []  # they are the sender's user's alone


def test_the_same_message_twice_is_kept_once(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    connect(h, monkeypatch)
    one, two = text_message("m1", "One"), text_message("m2", "Two", at=1_790_000_001)
    assert h.receive(*incoming(one, one, two)) == {"received": 2, "repeated": 1, "refused": 0}
    assert h.receive(*incoming(two)) == {"received": 0, "repeated": 1, "refused": 0}
    assert [m["body"] for m in inbox(h)["messages"]] == ["One", "Two"]


def test_the_same_delivery_twice_at_once_is_taken_in_once(deployment, monkeypatch):
    """The service sends a delivery again when the answer is slow, so the second may come while the first is worked on."""
    h, _, _ = make_harness(deployment, [])
    services, _ = connect(h, monkeypatch)
    services.media["900"] = b"a,b\n1,2\n"
    provider, start, counts = h.messaging_door().provider, threading.Barrier(4), []
    fetched = []

    def slow(attachment, limit, fetch=provider.fetch):
        fetched.append(attachment.ref)
        threading.Event().wait(0.05)
        return fetch(attachment, limit)

    monkeypatch.setattr(provider, "fetch", slow)
    delivery = incoming(document_message("m1", "900", "a.csv"))

    def deliver():
        start.wait()
        counts.append(h.receive(*delivery))

    threads = [threading.Thread(target=deliver) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(c["received"] for c in counts) == [0, 0, 0, 1]
    assert fetched == ["900"]


def test_an_unknown_sender_is_refused_and_what_they_said_is_not_kept(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    connect(h, monkeypatch)
    counts = h.receive(*incoming(text_message("m1", "Pay me now", sender="+15550107777")))
    assert counts == {"received": 0, "repeated": 0, "refused": 1}
    (row,) = rows(h, "message_refused")
    assert (row["sender"], row["reason"]) == ("+15550107777", "no user is set up for this sender")
    kept = "".join(p.read_text(errors="replace") for p in h.state_dir.rglob("*") if p.is_file())
    assert "Pay me now" not in kept
    h.settings.users.pop("sara")
    assert h.receive(*incoming(text_message("m2", "x")))["refused"] == 1


def test_a_delivery_the_service_did_not_sign_is_refused(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    connect(h, monkeypatch)
    headers, body = incoming(text_message("m1", "Hello"))
    for h2, b2 in (
        ({}, body),
        ({"x-hub-signature-256": "sha256=00"}, body),
        (headers, body + b" "),
        incoming(text_message("m1", "Hello"), secret="another"),
    ):
        with pytest.raises(PermissionError):
            h.receive(h2, b2)
    assert inbox(h)["messages"] == []
    assert h.receive(headers, body) == TAKEN


def test_attachments_take_the_way_of_an_upload(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    services, _ = connect(h, monkeypatch, messaging_config(inbound_data_class="restricted", data_classes=["public"]))
    services.media = {"A1": b"item,amount\nsand,300\n", "A2": b"MZ\x00\x01", "A3": b"item,amount\ngravel,900\n"}
    counts = h.receive(
        *incoming(
            document_message("m1", "A1", "prices.csv", caption="Our prices"),
            document_message("m2", "A2", "../../setup.exe", mime="application/x-msdownload"),
            document_message("m3", "A3", "prices.csv"),
            document_message("m4", "A9", "gone.csv"),
        )
    )
    assert counts["received"] == 4
    messages = {m["message_id"]: m for m in inbox(h)["messages"]}
    assert messages["m1"]["body"] == "Our prices"
    first, second = (messages[m]["attachments"][0] for m in ("m1", "m3"))
    assert first["path"] != second["path"]  # the same name twice does not replace the first file
    assert first["path"].startswith("uploads/sara/prices-")
    entry = h.catalogue.entry(first["file_id"])
    assert (entry.owner, entry.readers, entry.data_class) == ("sara", ["sara"], "restricted")
    s = session(h)
    read = run(s, "read_rows", file_id=first["file_id"])
    assert read["rows"][0]["amount"]["value"] == 300
    assert "restricted" in s.data_classes()
    assert messages["m2"]["attachments"][0]["refused"]
    assert "could not be fetched" in messages["m4"]["attachments"][0]["refused"]
    assert not list(h.uploads_dir.rglob("*.exe"))
    assert [r["ok"] for r in rows(h, "file_ingested")] == [True, False, True]


def test_an_attachment_over_the_upload_limit_is_not_kept(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [], limits=Limits(max_upload_bytes=20))
    services, _ = connect(h, monkeypatch)
    services.media = {"A1": b"item\n" + b"x" * 16}
    h.receive(*incoming(document_message("m1", "A1", "big.csv")))
    assert "larger than 20 bytes" in inbox(h)["messages"][0]["attachments"][0]["refused"]
    assert list(h.uploads_dir.rglob("*.csv")) == []


def test_an_attachment_without_a_name_gets_the_ending_of_its_kind(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    services, _ = connect(h, monkeypatch)
    services.media = {"A1": b"item,amount\nsand,300\n"}
    h.receive(*incoming(document_message("m1", "A1")))
    path = inbox(h)["messages"][0]["attachments"][0]["path"]
    assert path.startswith("uploads/sara/attachment-")
    assert path.endswith(".csv")


def test_a_media_address_that_would_leak_the_token_is_not_followed(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    services, _ = connect(h, monkeypatch)
    for url in ("http://media.test/A1", "ftp://media.test/A1", None):
        services.break_next(httpx.Response(200, json={"url": url}))
        h.receive(*incoming(document_message(f"m-{url}", "A1", "a.csv")))
    assert all("no usable address" in m["attachments"][0]["refused"] for m in inbox(h)["messages"])
    assert {r.url.host for r in services.requests} == {"messages.test"}


def test_other_kinds_of_message_keep_what_they_say(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    connect(h, monkeypatch)
    base = {"from": SENDER[1:], "timestamp": "1790000000"}
    h.receive(
        *incoming(
            base | {"id": "m1", "type": "button", "button": {"text": "Yes", "payload": "p"}},
            base
            | {
                "id": "m2",
                "type": "interactive",
                "interactive": {"type": "list_reply", "list_reply": {"id": "1", "title": "Monday"}},
            },
            base | {"id": "m3", "type": "location", "location": {"latitude": 1.0}},
        )
    )
    assert {m["message_id"]: m["body"] for m in inbox(h)["messages"]} == {"m1": "Yes", "m2": "Monday", "m3": ""}


def test_a_delivery_that_is_no_message_or_not_ours_brings_nothing(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    connect(h, monkeypatch)
    nothing = {"received": 0, "repeated": 0, "refused": 0}
    assert h.receive(*incoming()) == nothing  # a delivery receipt
    assert h.receive(*incoming(text_message("m1", "x"), number="999")) == nothing


def test_reading_filters_limits_and_keeps_the_newest(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [], limits=Limits(messages_kept=3))
    connect(
        h, monkeypatch, messaging_config(senders=[{"address": a, "user": "sara"} for a in (SENDER, "+15550100008")])
    )
    for n in range(5):
        sender = SENDER if n % 2 else "+15550100008"
        h.receive(*incoming(text_message(f"m{n}", f"text {'abcde'[n]}", sender=sender, at=1_790_000_000 + n)))
    assert [m["message_id"] for m in inbox(h)["messages"]] == ["m2", "m3", "m4"]
    assert [m["message_id"] for m in inbox(h, limit=1)["messages"]] == ["m4"]
    assert [m["message_id"] for m in inbox(h, sender="+1 555 010 0003")["messages"]] == ["m3"]
    assert inbox(h, sender="me")["status"] == INVALID
    assert inbox(h, limit=0)["status"] == INVALID


def test_a_message_from_a_class_no_model_may_receive_is_not_shown(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    connect(h, monkeypatch, messaging_config(inbound_data_class="confidential"))
    h.receive(*incoming(text_message("m1", "Secret plan")))
    out = inbox(h)
    assert (out["status"], out["messages"]) == (OK, [])
    assert "Secret plan" not in json.dumps(out)


# ---------- the webhook ----------
def test_the_webhook_over_http(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    web = TestClient(create_app(h))
    path = "/api/messaging/webhook"
    headers, body = incoming(text_message("m1", "Hello"))
    assert web.post(path, content=body, headers=headers).status_code == 503  # nothing connected
    connect(h, monkeypatch)
    ask = {"hub.mode": "subscribe", "hub.verify_token": SECRETS["MSG_VERIFY"], "hub.challenge": "1158201444"}
    assert web.get(path, params=ask).text == "1158201444"
    assert web.get(path, params=ask | {"hub.verify_token": "guess"}).status_code == 403
    assert web.get(path).status_code == 403
    assert web.post(path, content=body).status_code == 403
    assert web.post(path, content=body, headers=headers).json() == TAKEN
    assert web.post(path, content=body, headers=headers).json()["repeated"] == 1
    import hashlib
    import hmac

    def signed(content):
        return {
            "x-hub-signature-256": "sha256="
            + hmac.new(SECRETS["MSG_SECRET"].encode(), content, hashlib.sha256).hexdigest()
        }

    for bad in (b"[]", b"not json", b'{"entry": [{"changes": [{"field": "messages"}]}]}'):
        assert web.post(path, content=bad, headers=signed(bad)).status_code == 400
    assert web.post(path, content=b"x" * (MAX_DELIVERY_BYTES + 1), headers=headers).status_code == 413
    monkeypatch.delenv("MSG_SECRET")
    down = web.post(path, content=body, headers=headers)
    assert (down.status_code, "MSG_SECRET" in down.text) == (503, False)


# ---------- the config ----------
@pytest.mark.parametrize(
    ("change", "says"),
    [
        ({"destinations": [{"name": "crew", "address": "crew at home"}]}, "no phone number"),
        ({"destinations": [{"name": "a", "address": "+15550100001"}] * 2}, "appears twice"),
        ({"senders": [{"address": SENDER, "user": "nobody"}]}, "unknown user 'nobody'"),
        ({"senders": [{"address": a, "user": "sara"} for a in (SENDER, "0015550100003")]}, "listed twice"),
        ({"settings": messaging_config()["settings"] | {"base_url": "http://messages.test"}}, "clear text"),
        ({"settings": messaging_config()["settings"] | {"access_token": "abc"}}, "access_token: Extra inputs"),
    ],
)
def test_a_wrong_setting_stops_the_boot(monkeypatch, change, says):
    for name, value in SECRETS.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(ConfigError, match=says):
        build_messaging(MessagingSpec.model_validate(messaging_config(**change)), ["sara"])


def test_an_error_that_echoes_a_secret_is_redacted(deployment, monkeypatch, caplog):
    h, _, _ = make_harness(deployment, [])
    services, _ = connect(h, monkeypatch)
    echo = f"bad token {SECRETS['MSG_TOKEN']}"
    services.break_next(httpx.Response(401, text=echo))
    out = run(session(h), "send_message", to="crew", text="Hello")
    assert "[redacted]" in out["reason"]
    assert run(session(h), "read_sheet", sheet="register")["status"] == OK
    echo = f"bad sign-in {SECRETS['SHEET_REFRESH']} access-1"
    services.break_next(*[httpx.Response(500, text=echo) for _ in range(9)])
    assert run(session(h), "read_sheet", sheet="register")["status"] == "FAILED"
    everything = json.dumps(out) + caplog.text + (h.state_dir / "audit.jsonl").read_text()
    assert "bad sign-in [redacted] [redacted]" in everything
    for secret in (*SECRETS.values(), "access-1"):
        assert secret not in everything


def test_a_choice_that_says_nothing_is_an_empty_message(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    connect(h, monkeypatch)
    about = {"from": SENDER, "id": "m9", "timestamp": "1790000000", "type": "interactive", "interactive": {"type": "x"}}
    assert h.receive(*incoming(about)) == TAKEN
    assert [m["body"] for m in inbox(h)["messages"]] == [""]


def test_servers_that_share_only_the_disk_take_a_delivery_in_once(deployment, monkeypatch):
    """Each has its own locks in memory; what keeps them apart is the lock on the state directory."""
    start, servers, counts = threading.Barrier(4), [], []
    for _ in range(4):
        h, _, _ = make_harness(deployment, [])
        services, _ = connect(h, monkeypatch)
        services.media["900"] = b"a,b\n1,2\n"
        real = h.messaging_door().provider.fetch

        def slow(attachment, limit, real=real):
            threading.Event().wait(0.1)  # between looking and keeping, where another server would get in
            return real(attachment, limit)

        monkeypatch.setattr(h.messaging_door().provider, "fetch", slow)
        servers.append((h, services))
    delivery = incoming(document_message("m1", "900", "a.csv"))

    def deliver(h):
        start.wait()
        counts.append(h.receive(*delivery))

    threads = [threading.Thread(target=deliver, args=(h,)) for h, _ in servers]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted((c["received"], c["repeated"]) for c in counts) == [(0, 1)] * 3 + [(1, 0)]
    assert sorted(len(services.requests) for _, services in servers) == [0, 0, 0, 2]  # its address, and the file
    kept = [json.loads(line) for line in (servers[0][0].state_dir / "audit.jsonl").read_text().splitlines()]
    assert [e["kind"] for e in kept].count("message_received") == 1


def test_a_received_message_counts_with_the_class_messages_have_now(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    services, _ = connect(h, monkeypatch, messaging_config(inbound_data_class="internal", consent="user"))
    h.receive(*incoming(text_message("m1", "Bring sand")))
    s = session(h)
    run(s, "read_messages")
    assert s.data_classes() == {"internal"}
    run(s, "write_memory", text="Sand is needed", provenance="model_inference", retention="chat")
    action = run(s, "send_message", to="crew", text="Sand is coming")["action"]["id"]
    h.messaging.inbound_class = "restricted"
    for tool in ("read_messages", "read_memory"):
        later = session(h)
        assert run(later, tool)["status"] == OK
        assert "restricted" in later.data_classes()
    outcome = h.egress.decide(h.settings.users["sara"], action, True)
    assert (outcome.status, "restricted" in outcome.fields["reason"], services.sent) == ("DENIED", True, [])


def test_a_message_file_that_cannot_be_read_is_moved_aside_and_stops_nothing(deployment, monkeypatch, caplog):
    h, _, _ = make_harness(deployment, [])
    connect(h, monkeypatch)
    h.receive(*incoming(text_message("m1", "One")))
    (path,) = (h.state_dir / "messages").rglob("*.json")
    path.write_text("{ torn")
    assert h.receive(*incoming(text_message("m2", "Two"))) == TAKEN
    assert [m["body"] for m in inbox(h)["messages"]] == ["Two"]
    assert path.with_suffix(".corrupt").read_text() == "{ torn"
    assert "moved aside" in caplog.text
    assert h.receive(*incoming(text_message("m1", "One"))) == TAKEN  # sent again, it is taken in again


@pytest.mark.parametrize(
    "name", ["\N{CJK UNIFIED IDEOGRAPH-6C99}" * 200 + ".csv", "a" * 400 + ".csv", "." * 50 + "csv"]
)
def test_a_long_attachment_name_in_any_script_is_kept_shorter(deployment, monkeypatch, name):
    h, _, _ = make_harness(deployment, [])
    services, _ = connect(h, monkeypatch)
    services.media["900"] = b"a,b\n1,2\n"
    h.receive(*incoming(document_message("m1", "900", name)))
    (attachment,) = inbox(h)["messages"][0]["attachments"]
    assert attachment.get("refused") is None
    assert attachment["path"].endswith(".csv")


def test_a_stored_name_fits_whatever_its_parts_are():
    message = InboundMessage("m1", SENDER, "2026-11-02T09:00:00+00:00", "")
    for name in (
        "a." + "\N{CJK UNIFIED IDEOGRAPH-6C99}" * 300,
        "\N{CJK UNIFIED IDEOGRAPH-6C99}" * 300 + ".csv",
        "",
        ".",
    ):
        assert len(stored_name(message, name, "text/csv", 0).encode()) <= MAX_FILENAME_BYTES
