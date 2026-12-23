"""The services behind the doors: one module each, chosen by one setting and known by name only here."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeVar

import httpx
from pydantic import ValidationError

from ..config import ConfigError
from .base import MessagingProvider, Provider, SheetProvider
from .google_sheets import GoogleSheets
from .whatsapp_cloud import WhatsAppCloud

MESSAGING: dict[str, type[MessagingProvider]] = {"whatsapp_cloud": WhatsAppCloud}
SPREADSHEET: dict[str, type[SheetProvider]] = {"google_sheets": GoogleSheets}


P = TypeVar("P", bound=Provider)


def build_provider(
    kinds: Mapping[str, type[P]], where: str, name: str, settings: dict[str, Any], client: httpx.Client | None = None
) -> P:
    """The provider a config names, with its own settings checked and every secret it needs present.

    Raises ConfigError naming the setting, or the environment variable, that is unknown, wrong or missing.
    """
    if name not in kinds:
        raise ConfigError(f"{where}.provider: UNSUPPORTED: {name!r} is no known provider; known: {sorted(kinds)}")
    kind = kinds[name]
    try:
        checked = kind.Settings.model_validate(settings)
    except ValidationError as exc:
        wrong = "; ".join(f"{where}.settings.{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors())
        raise ConfigError(wrong) from None
    provider = kind(checked, client)
    missing = provider.missing()
    if missing:
        raise ConfigError(f"{where}: environment variable(s) not set: {', '.join(missing)}")
    return provider
