"""What a messaging or spreadsheet service has to do, in the harness's own words, and how it is called.

A provider module turns these calls into its service's requests and the answers back. Nothing of the service's own
vocabulary leaves it: ids, addresses, texts, rows and cells are all the rest of the harness ever sees.

Reads are tried again a few times (`Provider.read`). A write is one request (`Provider.write`) and is never repeated:
it was accepted, or it certainly did not happen (`WriteRejected`), or nobody can tell (`OutcomeUnknown`).
"""

from __future__ import annotations

import logging
import os
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import Annotated, Any, ClassVar
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..config import is_loopback_host
from ..router import redact
from ..types import whole_text

log = logging.getLogger("kharness.providers")
REASON_CHARS = 200
BLOCK = 64 * 1024
RETRYABLE = frozenset({408, 425, 429, 500, 502, 503, 504})


class ReadFailed(Exception):
    """Something could not be read, also after a few tries. Nothing was changed."""


class WriteRejected(Exception):
    """The service did not take the write: it certainly did not happen."""


class OutcomeUnknown(Exception):
    """The write was on its way and no answer says how it ended."""


class ProviderSettings(BaseModel):
    """What every service needs; each adds its own. A secret is named by its variable, never written here."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    base_url: str
    timeout_s: Annotated[float, Field(gt=0, le=300)] = 30.0
    read_attempts: Annotated[int, Field(ge=1, le=10)] = 3
    read_wait_s: Annotated[float, Field(ge=0, le=60)] = 0.5  # doubled after each failed try

    @field_validator("base_url")
    @classmethod
    def _secure(cls, v: str) -> str:
        return check_url(v)


def check_url(v: str) -> str:
    """An address secrets may be sent to: https, or http to this machine only."""
    url = urlsplit(v)
    if not url.hostname or url.scheme not in ("https", "http"):
        raise ValueError(f"{v!r} is not an http(s) address")
    if url.scheme == "http" and not is_loopback_host(url.hostname):
        raise ValueError(f"{v!r} is plain http to another machine, so secrets would be sent in clear text; use https")
    return v.rstrip("/")


class Provider(ABC):
    Settings: ClassVar[type[ProviderSettings]]

    def __init__(self, settings: Any, client: httpx.Client | None = None) -> None:
        self.settings = settings
        self.client = client or httpx.Client(timeout=settings.timeout_s)
        self.sleep: Callable[[float], None] = time.sleep

    @abstractmethod
    def secret_names(self) -> list[str]:
        """The environment variables this provider reads its secrets from."""

    @abstractmethod
    def _headers(self) -> dict[str, str]:
        """What signs a request in. Raises ReadFailed when it cannot be had."""

    def _headers_for_write(self) -> dict[str, str]:
        try:
            return self._headers()
        except ReadFailed as exc:
            raise WriteRejected(f"could not sign in, so nothing was sent: {exc}") from None

    def missing(self) -> list[str]:
        return [name for name in self.secret_names() if not os.environ.get(name)]

    def secret(self, name: str) -> str:
        value = os.environ.get(name)
        if not value:
            raise ReadFailed(f"environment variable {name} is not set")
        return value

    def hidden(self) -> list[str]:
        """Values that must never show in a reason, a log line or a trace."""
        return [os.environ.get(name, "") for name in self.secret_names()]

    def _why(self, resp: httpx.Response) -> str:
        return f"the service answered {resp.status_code}: {redact(resp.text, self.hidden())[:REASON_CHARS]}"

    def read(self, method: str, url: str, headers: Mapping[str, str], limit: int | None = None, **request: Any) -> Any:
        """A request that changes nothing, tried up to `read_attempts` times. Its JSON, or with `limit` its bytes."""
        wait = self.settings.read_wait_s
        for left in range(self.settings.read_attempts - 1, -1, -1):
            try:
                return self._read_once(method, url, headers, limit, request)
            except _TryAgain as exc:
                if not left:
                    raise ReadFailed(str(exc)) from None
                log.warning("a read failed; trying again", extra={"reason": str(exc), "tries_left": left})
                self.sleep(wait)
                wait *= 2
        raise ReadFailed("read_attempts is 0")

    def _read_once(
        self, method: str, url: str, headers: Mapping[str, str], limit: int | None, request: dict[str, Any]
    ) -> Any:
        try:
            with self.client.stream(
                method, url, headers=dict(headers), timeout=self.settings.timeout_s, follow_redirects=False, **request
            ) as resp:
                data = b""
                for block in resp.iter_bytes(BLOCK):
                    data += block
                    if limit is not None and len(data) > limit:
                        raise ReadFailed(f"it is larger than {limit} bytes")
                if resp.is_success and limit is not None:
                    return data
        except httpx.HTTPError as exc:
            raise _TryAgain(f"the service did not answer ({type(exc).__name__})") from None
        if not resp.is_success:
            why = self._why(httpx.Response(resp.status_code, content=data))
            raise (_TryAgain if resp.status_code in RETRYABLE else ReadFailed)(why)
        try:
            return whole_text(httpx.Response(resp.status_code, content=data).json())
        except ValueError:
            raise ReadFailed("the service's answer is no JSON") from None

    def write(self, method: str, url: str, headers: Mapping[str, str], **request: Any) -> dict[str, Any]:
        """One request that changes something, sent once. The service's JSON answer when it accepted it."""
        try:
            resp = self.client.request(
                method, url, headers=dict(headers), timeout=self.settings.timeout_s, follow_redirects=False, **request
            )
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, httpx.UnsupportedProtocol) as exc:
            raise WriteRejected(f"the service could not be reached ({type(exc).__name__}); nothing was sent") from None
        except httpx.HTTPError as exc:
            raise OutcomeUnknown(f"the service did not answer ({type(exc).__name__})") from None
        if resp.is_server_error or resp.status_code == HTTPStatus.REQUEST_TIMEOUT:
            raise OutcomeUnknown(self._why(resp))
        if not resp.is_success:
            raise WriteRejected(self._why(resp))
        try:
            answer = resp.json()
        except ValueError:
            raise OutcomeUnknown("the service accepted it, but its answer is no JSON") from None
        if not isinstance(answer, dict):
            raise OutcomeUnknown("the service accepted it, but its answer is no object")
        return answer


class _TryAgain(Exception):
    """A read that failed in a way that may pass."""


# ---------------------------------------------------------------- messages
@dataclass(frozen=True)
class Attachment:
    ref: str  # what the provider fetches it by; never shown
    name: str  # "" when the sender's app gave none
    content_type: str


@dataclass(frozen=True)
class InboundMessage:
    message_id: str
    sender: str
    timestamp: str  # ISO 8601, UTC
    body: str
    attachments: list[Attachment] = field(default_factory=list)


class MessagingProvider(Provider):
    max_text: ClassVar[int]  # characters one message may have

    @abstractmethod
    def address(self, raw: str) -> str:
        """An address in its one written form, so that two spellings of it compare equal. ValueError: it is none."""

    @abstractmethod
    def handshake(self, query: Mapping[str, str]) -> str | None:
        """The answer to the service's check that this address is ours, or None when the check is not its own."""

    @abstractmethod
    def authentic(self, headers: Mapping[str, str], body: bytes) -> bool:
        """Whether the service itself sent this delivery."""

    @abstractmethod
    def messages(self, body: bytes) -> list[InboundMessage]:
        """The messages of a delivery, in order; empty when it brings none. ValueError: it cannot be understood."""

    @abstractmethod
    def fetch(self, attachment: Attachment, limit: int) -> bytes:
        """An attachment's content, of at most `limit` bytes. Raises ReadFailed."""

    @abstractmethod
    def send(self, to: str, text: str) -> str:
        """Send one text message, once. Returns the id the service gave it."""


# ---------------------------------------------------------------- spreadsheets
CellValue = str | int | float | bool | None


class SheetProvider(Provider):
    """Rows are counted as the sheet shows them: 1 is the header, 2 the first row below it. Columns count from 0."""

    @abstractmethod
    def check_target(self, target: str) -> None:
        """ValueError when `target` cannot name a sheet of this service."""

    @abstractmethod
    def rows(self, target: str, first: int, count: int, width: int) -> list[list[CellValue]]:
        """Up to `count` rows from `first`, each `width` cells wide; rows below the last filled one are left out."""

    @abstractmethod
    def change(self, target: str, row: int, cells: dict[int, CellValue]) -> None:
        """Write these cells of one row, in one request, sent once."""

    @abstractmethod
    def append(self, target: str, cells: list[CellValue]) -> int:
        """Add one row below the last, in one request, sent once. Returns the row it became."""
