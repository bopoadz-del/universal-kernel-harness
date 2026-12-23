"""Google Sheets through its values API (v4), signed in with an OAuth refresh token."""

from __future__ import annotations

import re
import threading
import time
from string import ascii_uppercase
from typing import Any
from urllib.parse import quote

import httpx
from pydantic import field_validator

from ..config import EnvVar
from .base import CellValue, OutcomeUnknown, ProviderSettings, ReadFailed, SheetProvider, check_url

_TARGET = re.compile(r"^(?P<book>[A-Za-z0-9_-]+)/(?P<tab>[^/\[\]*?:\\]+)$")
_RANGE_ROW = re.compile(r"![A-Z]+(\d+)(?::[A-Z]+(\d+))?$")
SPARE_SECONDS = 60  # an access token is renewed this long before it ends


def column_letters(index: int) -> str:
    """The sheet's own name of a column counted from 0: A, B ... Z, AA."""
    letters = ""
    index += 1
    while index:
        index, rest = divmod(index - 1, len(ascii_uppercase))
        letters = ascii_uppercase[rest] + letters
    return letters


class GoogleSheets(SheetProvider):
    """A target is ``<spreadsheet id>/<tab name>``."""

    class Settings(ProviderSettings):
        token_url: str
        client_id_env: EnvVar
        client_secret_env: EnvVar
        refresh_token_env: EnvVar

        @field_validator("token_url")
        @classmethod
        def _token_url(cls, v: str) -> str:
            return check_url(v)

    settings: Settings

    def __init__(self, settings: Settings, client: httpx.Client | None = None) -> None:
        super().__init__(settings, client)
        self._token = ""
        self._until = 0.0
        self._lock = threading.Lock()

    def secret_names(self) -> list[str]:
        s = self.settings
        return [s.client_id_env, s.client_secret_env, s.refresh_token_env]

    def hidden(self) -> list[str]:
        return [*super().hidden(), self._token]

    def _headers(self) -> dict[str, str]:
        with self._lock:
            if time.monotonic() >= self._until:
                s = self.settings
                form = {
                    "grant_type": "refresh_token",
                    "client_id": self.secret(s.client_id_env),
                    "client_secret": self.secret(s.client_secret_env),
                    "refresh_token": self.secret(s.refresh_token_env),
                }
                answer = self.read("POST", s.token_url, {}, data=form)
                try:
                    self._token, seconds = str(answer["access_token"]), float(answer["expires_in"])
                except (KeyError, TypeError, ValueError):
                    raise ReadFailed("the sign-in answer holds no access token") from None
                self._until = time.monotonic() + max(0.0, seconds - SPARE_SECONDS)
            return {"Authorization": f"Bearer {self._token}"}

    def check_target(self, target: str) -> None:
        if not _TARGET.match(target):
            raise ValueError(f"{target!r} is not <spreadsheet id>/<tab name>")

    def _values(self, target: str) -> str:
        return f"{self.settings.base_url}/v4/spreadsheets/{target.split('/', 1)[0]}/values"

    def _cells(self, target: str, cells: str) -> str:
        return f"{self._values(target)}/{quote(self._range(target, cells), safe='')}"

    @staticmethod
    def _range(target: str, cells: str) -> str:
        tab = target.split("/", 1)[1].replace("'", "''")
        return f"'{tab}'!{cells}"

    def rows(self, target: str, first: int, count: int, width: int) -> list[list[CellValue]]:
        cells = f"A{first}:{column_letters(width - 1)}{first + count - 1}"
        query = {"valueRenderOption": "UNFORMATTED_VALUE", "dateTimeRenderOption": "FORMATTED_STRING"}
        answer = self.read("GET", self._cells(target, cells), self._headers(), params=query)
        rows = answer.get("values", []) if isinstance(answer, dict) else None
        if not isinstance(rows, list) or not all(isinstance(r, list) for r in rows):
            raise ReadFailed("the service's answer holds no rows")
        # empty cells come back as "", and those at the end of a row not at all
        return [[None if c == "" else c for c in [*r, *[None] * (width - len(r))]] for r in rows]

    def change(self, target: str, row: int, cells: dict[int, CellValue]) -> None:
        data = [
            {"range": self._range(target, f"{column_letters(i)}{row}"), "values": [[as_sent(v)]]}
            for i, v in sorted(cells.items())
        ]
        body = {"valueInputOption": "RAW", "data": data}
        answer = self.write("POST", f"{self._values(target)}:batchUpdate", self._headers_for_write(), json=body)
        if answer.get("totalUpdatedCells") != len(cells):
            raise OutcomeUnknown(f"the service says it changed {answer.get('totalUpdatedCells')!r} cells")

    def append(self, target: str, cells: list[CellValue]) -> int:
        query = {"valueInputOption": "RAW", "insertDataOption": "INSERT_ROWS"}
        url = self._cells(target, f"A1:{column_letters(len(cells) - 1)}1") + ":append"
        body: dict[str, Any] = {"values": [[as_sent(v) for v in cells]]}
        answer = self.write("POST", url, self._headers_for_write(), params=query, json=body)
        try:
            found = _RANGE_ROW.search(answer["updates"]["updatedRange"])
        except (KeyError, TypeError):
            found = None
        if found is None or (found.group(2) or found.group(1)) != found.group(1):
            raise OutcomeUnknown("the service added a row but did not say which")
        return int(found.group(1))


def as_sent(value: CellValue) -> CellValue:
    """RAW input keeps every value as it is; the service leaves a cell alone for null, so an empty one is ""."""
    return "" if value is None else value
