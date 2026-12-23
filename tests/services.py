"""The outside services as the tests see them: both speak their real HTTP formats and remember what was asked of them.

The harness's own provider code runs against them unchanged; only the network is replaced.
"""

import hashlib
import hmac
import json
import re
from datetime import UTC, datetime, timedelta
from urllib.parse import unquote

import httpx

from kharness.config import MessagingSpec, SpreadsheetSpec
from kharness.harness import build_messaging, build_sheets
from kharness.scheduler import ScheduleRules

SECRETS = {
    "MSG_TOKEN": "msg-access-token-value",
    "MSG_SECRET": "msg-app-secret-value",
    "MSG_VERIFY": "msg-verify-word-value",
    "SHEET_ID": "sheet-client-id-value",
    "SHEET_SECRET": "sheet-client-secret-value",
    "SHEET_REFRESH": "sheet-refresh-token-value",
    "DEVICE_KEY": "device-key-of-sara-0123456789abcdef",
}
NUMBER = "100200300"
CREW, OFFICE, SENDER = "+15550100001", "+15550100002", "+15550100003"
HEADER = ["item", "amount", "due", "paid"]


def messaging_config(**changes):
    return {
        "provider": "whatsapp_cloud",
        "settings": {
            "base_url": "https://messages.test",
            "api_version": "v1.0",
            "phone_number_id": NUMBER,
            "access_token_env": "MSG_TOKEN",
            "app_secret_env": "MSG_SECRET",
            "verify_token_env": "MSG_VERIFY",
            "read_wait_s": 0.0,
        },
        "destinations": [
            {"name": "crew", "address": CREW},
            {"name": "office", "address": OFFICE, "groups": ["hr"]},
        ],
        "senders": [{"address": SENDER, "user": "sara"}],
        "consent": "none",
    } | changes


def sheets_config(**changes):
    return {
        "provider": "google_sheets",
        "settings": {
            "base_url": "https://sheets.test",
            "token_url": "https://signin.test/token",
            "client_id_env": "SHEET_ID",
            "client_secret_env": "SHEET_SECRET",
            "refresh_token_env": "SHEET_REFRESH",
            "read_wait_s": 0.0,
        },
        "sheets": [
            {
                "name": "register",
                "target": "book1/Tab one",
                "columns": [
                    {"name": "item", "type": "text"},
                    {"name": "amount", "type": "number"},
                    {"name": "due", "type": "date"},
                    {"name": "paid", "type": "boolean"},
                ],
                "groups": ["finance"],
            }
        ],
        "consent": "user",
    } | changes


class Services:
    """An httpx transport that answers as the messaging and the spreadsheet service do."""

    def __init__(self):
        self.grid = [list(HEADER), ["steel", 4500, "2026-10-01", False], ["glass", 700, "2026-10-02", True]]
        self.sent = []
        self.writes = 0  # requests that change something, on either service
        self.reads = 0
        self.sign_ins = 0
        self.media = {}
        self.fail = []  # what the next requests meet instead of an answer: a status, or an exception
        self.fail_on = None  # only requests whose method and address match this pattern
        self.requests = []
        self.client = httpx.Client(transport=httpx.MockTransport(self._answer))

    def break_next(self, *what, on=None):
        self.fail, self.fail_on = list(what), on

    def _answer(self, request):
        url = request.url
        self.requests.append(request)
        line = f"{request.method} {url}"
        if self.fail and (self.fail_on is None or re.search(self.fail_on, line)):
            what = self.fail.pop(0)
            if isinstance(what, BaseException):
                raise what
            if isinstance(what, httpx.Response):
                return what
            return httpx.Response(what, text=f"trouble {what}")
        if url.host == "signin.test":
            self.sign_ins += 1
            form = dict(p.split("=") for p in request.content.decode().split("&"))
            assert form["refresh_token"] == SECRETS["SHEET_REFRESH"]
            return httpx.Response(200, json={"access_token": f"access-{self.sign_ins}", "expires_in": 3600})
        if url.host == "sheets.test":
            assert request.headers["authorization"] == f"Bearer access-{self.sign_ins}"
            return self._sheets(request)
        assert request.headers["authorization"] == f"Bearer {SECRETS['MSG_TOKEN']}"
        return self._messages(request)

    # ---------- the spreadsheet service ----------
    def _sheets(self, request):
        path = unquote(request.url.raw_path.decode().split("?")[0])
        if path == "/v4/spreadsheets/book1/values:batchUpdate":
            self.writes += 1
            body = json.loads(request.content)
            assert body["valueInputOption"] == "RAW"
            for change in body["data"]:
                (row, col) = self._cell(change["range"])
                self._put(row, col, change["values"][0][0])
            return httpx.Response(200, json={"totalUpdatedCells": len(body["data"])})
        m = re.fullmatch(r"/v4/spreadsheets/book1/values/('Tab one'![A-Z0-9:]+)(:append)?", path)
        assert m, path
        if m.group(2):
            self.writes += 1
            assert request.url.params["valueInputOption"] == "RAW"
            self.grid.append(json.loads(request.content)["values"][0])
            row = len(self.grid)
            return httpx.Response(200, json={"updates": {"updatedRange": f"'Tab one'!A{row}:D{row}"}})
        self.reads += 1
        assert request.url.params["valueRenderOption"] == "UNFORMATTED_VALUE"
        first, last = re.findall(r"[A-Z]+(\d+)", m.group(1).split("!")[1])
        rows = [self._trimmed(r) for r in self.grid[int(first) - 1 : int(last)]]
        while rows and not rows[-1]:
            rows.pop()
        return httpx.Response(200, content=json.dumps({"values": rows} if rows else {}))  # any text, as \\uXXXX

    @staticmethod
    def _cell(where):
        letters, digits = re.fullmatch(r"'Tab one'!([A-Z]+)(\d+)", where).groups()
        return int(digits) - 1, ord(letters) - ord("A")

    def _put(self, row, col, value):
        while len(self.grid) <= row:
            self.grid.append([""] * len(HEADER))
        self.grid[row][col] = value

    @staticmethod
    def _trimmed(row):
        row = ["" if v is None else v for v in row]
        while row and row[-1] == "":
            row = row[:-1]
        return row

    # ---------- the messaging service ----------
    def _messages(self, request):
        path = request.url.path
        if path == f"/v1.0/{NUMBER}/messages":
            self.writes += 1
            self.sent.append(json.loads(request.content))
            return httpx.Response(200, json={"messages": [{"id": f"wamid.{len(self.sent)}"}]})
        ref = path.rsplit("/", 1)[1]
        if path.startswith("/v1.0/") and ref in self.media:
            return httpx.Response(200, json={"url": f"https://media.test/{ref}", "id": ref})
        if request.url.host == "media.test" and ref in self.media:
            return httpx.Response(200, content=self.media[ref])
        return httpx.Response(404, text="nothing there")


def incoming(*messages, number=NUMBER, secret=SECRETS["MSG_SECRET"]):
    """One signed delivery with these messages: (headers, body)."""
    value = {"messaging_product": "whatsapp", "metadata": {"phone_number_id": number}, "messages": list(messages)}
    body = json.dumps({"object": "x", "entry": [{"id": "1", "changes": [{"field": "messages", "value": value}]}]})
    signed = hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()
    return {"x-hub-signature-256": f"sha256={signed}"}, body.encode()


def text_message(message_id, body, sender=SENDER, at=1_790_000_000):
    return {
        "from": sender.removeprefix("+"),
        "id": message_id,
        "timestamp": str(at),
        "type": "text",
        "text": {"body": body},
    }


def document_message(message_id, ref, filename=None, caption="", mime="text/csv", at=1_790_000_100):
    doc = {"id": ref, "mime_type": mime, "caption": caption} | ({"filename": filename} if filename else {})
    return {
        "from": SENDER.removeprefix("+"),
        "id": message_id,
        "timestamp": str(at),
        "type": "document",
        "document": doc,
    }


class Clock:
    """The harness's wall clock, moved by hand."""

    def __init__(self, at=datetime(2026, 11, 2, 9, 0, tzinfo=UTC)):
        self.at = at

    def __call__(self):
        return self.at

    def move(self, **by):
        self.at += timedelta(**by)

    def after(self, **by):
        return (self.at + timedelta(**by)).isoformat()


def connect(h, monkeypatch, messaging=None, sheets=None, rules=None):
    """Put both services behind a harness, through the config's own schema. Returns (services, clock)."""
    for name, value in SECRETS.items():
        monkeypatch.setenv(name, value)
    services, clock = Services(), Clock()
    h.now = clock
    users = list(h.settings.users)
    h.connect(
        build_messaging(MessagingSpec.model_validate(messaging or messaging_config()), users, services.client),
        build_sheets(SpreadsheetSpec.model_validate(sheets or sheets_config()), services.client),
        rules or ScheduleRules(retry_seconds=60),
    )
    return services, clock
