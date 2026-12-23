"""WhatsApp messages through the Cloud API (the Graph API's ``/messages`` and media calls, and its webhook)."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Annotated, Any, ClassVar

from pydantic import Field

from ..config import EnvVar
from .base import (
    Attachment,
    InboundMessage,
    MessagingProvider,
    OutcomeUnknown,
    ProviderSettings,
    ReadFailed,
    check_url,
)

MEDIA = ("document", "image", "audio", "video", "sticker")
PHONE_DIGITS = range(7, 16)  # how many an international number (E.164) has
_SEPARATORS = re.compile(r"[\s().-]")


class WhatsAppCloud(MessagingProvider):
    max_text: ClassVar[int] = 4096

    class Settings(ProviderSettings):
        api_version: Annotated[str, Field(pattern=r"^v\d+\.\d+$")]
        phone_number_id: Annotated[str, Field(pattern=r"^\d+$")]  # the number messages are sent from
        access_token_env: EnvVar
        app_secret_env: EnvVar  # signs every delivery
        verify_token_env: EnvVar  # the word the service repeats when the webhook is set up

    settings: Settings

    def secret_names(self) -> list[str]:
        s = self.settings
        return [s.access_token_env, s.app_secret_env, s.verify_token_env]

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.secret(self.settings.access_token_env)}"}

    def _url(self, *path: str) -> str:
        return "/".join((self.settings.base_url, self.settings.api_version, *path))

    def address(self, raw: str) -> str:
        digits = _SEPARATORS.sub("", raw).removeprefix("+").removeprefix("00")
        if not digits.isascii() or not digits.isdigit() or len(digits) not in PHONE_DIGITS:
            raise ValueError(f"{raw!r} is no phone number in international form")
        return "+" + digits

    # ---------- in ----------
    def handshake(self, query: Mapping[str, str]) -> str | None:
        word = self.secret(self.settings.verify_token_env)
        ours = hmac.compare_digest(query.get("hub.verify_token", "").encode(), word.encode())
        return query.get("hub.challenge") if ours and query.get("hub.mode") == "subscribe" else None

    def authentic(self, headers: Mapping[str, str], body: bytes) -> bool:
        key = self.secret(self.settings.app_secret_env).encode()
        signed = "sha256=" + hmac.new(key, body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(headers.get("x-hub-signature-256", "").encode(), signed.encode())

    def messages(self, body: bytes) -> list[InboundMessage]:
        try:
            data = json.loads(body)
            changes = [c["value"] for entry in data["entry"] for c in entry["changes"] if c.get("field") == "messages"]
            # a delivery for another number of the same account is not ours
            ours = [v for v in changes if v["metadata"]["phone_number_id"] == self.settings.phone_number_id]
            return [self._message(m) for v in ours for m in v.get("messages", [])]
        except (KeyError, TypeError, AttributeError, OverflowError) as exc:
            raise ValueError(f"the delivery is malformed ({type(exc).__name__}: {exc})") from None

    def _message(self, m: dict[str, Any]) -> InboundMessage:
        kind = m["type"]
        attachments = []
        text = m["text"]["body"] if kind == "text" else ""
        if kind in MEDIA:
            media = m[kind]
            attachments.append(Attachment(str(media["id"]), str(media.get("filename", "")), str(media["mime_type"])))
            text = media.get("caption", "")
        elif kind in ("button", "interactive"):
            chosen: dict[str, Any] = (
                m[kind] if kind == "button" else next((v for k, v in m[kind].items() if k != "type"), {})
            )
            text = chosen.get("text") or chosen.get("title") or ""
        at = datetime.fromtimestamp(int(m["timestamp"]), UTC).isoformat()
        return InboundMessage(str(m["id"]), self.address(m["from"]), at, str(text), attachments)

    def fetch(self, attachment: Attachment, limit: int) -> bytes:
        if not attachment.ref.isalnum():
            raise ReadFailed("the attachment has no usable id")
        about = self.read("GET", self._url(attachment.ref), self._headers())
        try:
            url = check_url(about["url"])
        except (KeyError, TypeError, ValueError, AttributeError):
            raise ReadFailed("the service gave no usable address for the attachment") from None
        content: bytes = self.read("GET", url, self._headers(), limit=limit)
        return content

    # ---------- out ----------
    def send(self, to: str, text: str) -> str:
        body = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to,
            "type": "text",
            "text": {"preview_url": False, "body": text},
        }
        url = self._url(self.settings.phone_number_id, "messages")
        answer = self.write("POST", url, self._headers_for_write(), json=body)
        try:
            message_id = answer["messages"][0]["id"]
        except (KeyError, IndexError, TypeError):
            message_id = None
        if not isinstance(message_id, str) or not message_id:
            raise OutcomeUnknown("the service accepted the message but gave it no id")
        return message_id
