"""Drawing reader: Python cuts a zone out of a PDF page, a declared vision model reads its text, and every number
it reports is checked against the PDF's own text layer before anything downstream may compute with it.

Zones are (x0, y0, x1, y1) in PDF points measured from the top-left corner of the page as displayed (after the
page's own rotation), the way a viewer shows it. Pages count from 1.
"""

from __future__ import annotations

import base64
import json
import os
import re
import struct
import time
import zlib
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
import pypdfium2 as pdfium

from .adapters.base import error_from_status
from .config import VisionSpec
from .router import redact
from .types import PolicyError, ProviderError

if TYPE_CHECKING:
    from .harness import Harness, User

Zone = tuple[float, float, float, float]

ITEM_TYPES = ("dimension", "label", "note")
CONFIDENCES = ("high", "low", "unreadable")
ITEM_KEYS = {"text", "type", "confidence"}

INSTRUCTION = (
    "You read one cropped zone of a technical drawing. Reply with only a JSON object of the form "
    '{"extracted_items": [{"text": "...", "type": "dimension" | "label" | "note", '
    '"confidence": "high" | "low" | "unreadable"}]}. '
    "List every piece of text you can see in the image, one item per dimension, label or note, copied exactly as "
    "written: keep units, decimal and thousands separators and symbols. Use confidence low when unsure of a "
    "character, and unreadable when a mark is text you cannot read (put your best partial reading in text). "
    "Do not compute, convert, round or infer anything that is not written. An empty zone gives an empty list."
)

# a number as written: digits with optional '.' or ',' separated groups ("12", "3.4", "3,400", "1.234,5")
_NUMBER = re.compile(r"(?<![\d.,])\d+(?:[.,]\d+)*")
_WORD = re.compile(r"[^\W\d_]+")


class DrawingError(ValueError):
    """The drawing, page or zone cannot be read as asked (bad file, page out of range, zone off the page)."""


class VisionReplyError(ValueError):
    """The vision model answered, but not with the declared JSON shape."""


# ---------- zones and rendering ----------


def parse_zone(text: str) -> Zone:
    """'x0,y0,x1,y1' in PDF points -> a zone tuple; anything else is a DrawingError."""
    parts = [p.strip() for p in str(text).split(",")]
    if len(parts) != 4:
        raise DrawingError(f"zone must be four numbers x0,y0,x1,y1; got {text!r}")
    try:
        values = [float(p) for p in parts]
    except ValueError:
        raise DrawingError(f"zone must be four numbers x0,y0,x1,y1; got {text!r}") from None
    return check_zone(values)


def check_zone(values: Iterable[float]) -> Zone:
    v = [float(x) for x in values]
    if len(v) != 4 or any(x != x or x in (float("inf"), float("-inf")) for x in v):
        raise DrawingError(f"zone must be four finite numbers x0,y0,x1,y1; got {v}")
    x0, y0, x1, y1 = v
    if x0 < 0 or y0 < 0 or x1 <= x0 or y1 <= y0:
        raise DrawingError(f"zone {v} must satisfy 0 <= x0 < x1 and 0 <= y0 < y1")
    return (x0, y0, x1, y1)


@dataclass
class _Page:
    width: float  # displayed size, points
    height: float
    rotation: int
    box: tuple[float, float, float, float]  # unrotated page box in PDF space: left, bottom, right, top


def _open_page(doc: pdfium.PdfDocument, page: int) -> tuple[pdfium.PdfPage, _Page]:
    if not isinstance(page, int) or isinstance(page, bool) or page < 1 or page > len(doc):
        raise DrawingError(f"page {page} is out of range; the drawing has {len(doc)} page(s), counted from 1")
    p = doc[page - 1]
    rotation = p.get_rotation() % 360
    left, bottom, right, top = p.get_bbox()
    w0, h0 = right - left, top - bottom
    width, height = (h0, w0) if rotation in (90, 270) else (w0, h0)
    return p, _Page(width, height, rotation, (left, bottom, right, top))


def _open(pdf: Path | bytes) -> pdfium.PdfDocument:
    try:
        return pdfium.PdfDocument(pdf if isinstance(pdf, bytes) else str(pdf))
    except pdfium.PdfiumError as exc:
        raise DrawingError(f"cannot open the drawing as a PDF: {exc}") from None
    except FileNotFoundError:
        raise DrawingError(f"drawing {pdf if isinstance(pdf, Path) else '(bytes)'} does not exist") from None


def _check_on_page(zone: Zone, pg: _Page) -> None:
    _, _, x1, y1 = zone
    tol = 1e-6
    if x1 > pg.width + tol or y1 > pg.height + tol:
        raise DrawingError(f"zone {list(zone)} is outside the page ({pg.width:g} x {pg.height:g} points)")


def _page_space(zone: Zone, pg: _Page) -> tuple[float, float, float, float]:
    """The displayed zone as an unrotated PDF-space rectangle (left, bottom, right, top) for the text layer."""
    left, bottom, right, top = pg.box
    x0, y0, x1, y1 = zone

    def point(x: float, y: float) -> tuple[float, float]:
        if pg.rotation == 90:
            return left + y, bottom + x
        if pg.rotation == 180:
            return right - x, bottom + y
        if pg.rotation == 270:
            return right - y, top - x
        return left + x, top - y

    (ax, ay), (bx, by) = point(x0, y0), point(x1, y1)
    return min(ax, bx), min(ay, by), max(ax, bx), max(ay, by)


def zone_pixels(zone: Zone, scale: float) -> tuple[int, int]:
    x0, y0, x1, y1 = zone
    return max(1, round((x1 - x0) * scale)), max(1, round((y1 - y0) * scale))


def render_zone(pdf: Path | bytes, page: int, zone: Zone, scale: float, max_pixels: int) -> bytes:
    """PNG bytes of the zone, rendered at `scale` pixels per point. Refuses zones above `max_pixels`."""
    zone = check_zone(zone)
    w, h = zone_pixels(zone, scale)
    if w * h > max_pixels:
        raise DrawingError(f"zone renders to {w} x {h} pixels, above max_zone_pixels {max_pixels}; cut a smaller zone")
    doc = _open(pdf)
    try:
        p, pg = _open_page(doc, page)
        _check_on_page(zone, pg)
        x0, y0, x1, y1 = zone
        crop = (x0, pg.height - y1, pg.width - x1, y0)  # cut from the left, bottom, right and top borders
        bitmap = p.render(scale=scale, crop=crop, rev_byteorder=True)
        return _png(bitmap)
    finally:
        doc.close()


def _png(bitmap: Any) -> bytes:
    """Encode a pdfium bitmap (RGB, RGBA or grey) as PNG with the standard library only."""
    channels = int(bitmap.n_channels)
    color_type = {1: 0, 3: 2, 4: 6}.get(channels)
    if color_type is None:
        raise DrawingError(f"unexpected bitmap with {channels} channels")
    width, height, stride = int(bitmap.width), int(bitmap.height), int(bitmap.stride)
    buf = bytes(bitmap.buffer)
    row = width * channels
    raw = b"".join(b"\x00" + buf[y * stride : y * stride + row] for y in range(height))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    header = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b"")


def text_layer(pdf: Path | bytes, page: int, zone: Zone) -> str:
    """The PDF's own text inside the zone (empty for a scanned page with no text layer)."""
    zone = check_zone(zone)
    doc = _open(pdf)
    try:
        p, pg = _open_page(doc, page)
        _check_on_page(zone, pg)
        left, bottom, right, top = _page_space(zone, pg)
        tp = p.get_textpage()
        try:
            return str(tp.get_text_bounded(left=left, bottom=bottom, right=right, top=top))
        finally:
            tp.close()
    finally:
        doc.close()


# ---------- the vision model ----------


@dataclass
class Item:
    text: str
    type: str
    confidence: str
    status: str = ""  # confirmed | unconfirmed | unreadable
    checked: str = ""  # numbers | words | none
    numbers: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)


@dataclass
class Reading:
    items: list[Item]
    provider: str
    model: str
    failures: list[dict[str, Any]]
    usage: dict[str, int]


def parse_reply(content: str) -> list[Item]:
    """The model's reply, held strictly to the declared shape; anything else raises VisionReplyError."""
    try:
        data = json.loads(content)
    except (TypeError, ValueError) as exc:
        raise VisionReplyError(f"reply is not JSON: {str(content)[:200]!r}") from exc
    if not isinstance(data, dict) or set(data) != {"extracted_items"}:
        raise VisionReplyError(f"reply must be an object with only extracted_items: {str(data)[:200]}")
    raw = data["extracted_items"]
    if not isinstance(raw, list):
        raise VisionReplyError("extracted_items must be a list")
    items = []
    for i, it in enumerate(raw):
        if not isinstance(it, dict) or set(it) != ITEM_KEYS:
            raise VisionReplyError(f"item {i} must have exactly the keys {sorted(ITEM_KEYS)}: {str(it)[:200]}")
        text, kind, conf = it["text"], it["type"], it["confidence"]
        if not isinstance(text, str) or not text.strip():
            raise VisionReplyError(f"item {i}: text must be a non-empty string")
        if kind not in ITEM_TYPES:
            raise VisionReplyError(f"item {i}: type {kind!r} is not one of {list(ITEM_TYPES)}")
        if conf not in CONFIDENCES:
            raise VisionReplyError(f"item {i}: confidence {conf!r} is not one of {list(CONFIDENCES)}")
        items.append(Item(text=text.strip(), type=kind, confidence=conf))
    return items


def _call(cfg: VisionSpec, client: httpx.Client, model: str, png: bytes, name: str) -> tuple[list[Item], dict]:
    key = os.environ.get(cfg.api_key_env)
    if not key:
        raise ProviderError("auth", f"environment variable {cfg.api_key_env} is not set for provider {cfg.provider}")
    image = "data:image/png;base64," + base64.b64encode(png).decode()
    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": INSTRUCTION},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": f"Zone: {name}"},
                    {"type": "image_url", "image_url": {"url": image}},
                ],
            },
        ],
        "response_format": {"type": "json_object"},
        "max_tokens": cfg.max_output_tokens,
        "temperature": 0,
    }
    url = cfg.base_url.rstrip("/") + "/chat/completions"
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {key}"}
    try:
        resp = client.post(url, headers=headers, json=body, timeout=cfg.timeout_s)
    except httpx.TimeoutException as exc:
        raise ProviderError("timeout", str(exc)) from exc
    except httpx.HTTPError as exc:
        raise ProviderError("network", str(exc)) from exc
    if resp.status_code >= 400:
        raise error_from_status(resp)
    try:
        data = resp.json()
        content = data["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise VisionReplyError(f"response is not a chat completion: {resp.text[:200]!r}") from exc
    if not isinstance(content, str):
        raise VisionReplyError("message content is not text")
    u = data.get("usage") if isinstance(data, dict) else None
    usage = {k: v for k, v in (u or {}).items() if k in ("prompt_tokens", "completion_tokens") and isinstance(v, int)}
    return parse_reply(content), usage


def read_zone(png: bytes, cfg: VisionSpec, client: httpx.Client, name: str) -> Reading:
    """Ask the declared model, then each fallback in order; the result names the model that answered."""
    failures: list[dict[str, Any]] = []
    secrets = [os.environ.get(cfg.api_key_env) or ""]
    for model in [cfg.model, *cfg.fallback_models]:
        try:
            items, usage = _call(cfg, client, model, png, name)
        except ProviderError as exc:
            failures.append(
                {"provider": cfg.provider, "model": model, "kind": exc.kind, "reason": redact(exc.message, secrets)}
            )
            continue
        except VisionReplyError as exc:
            failures.append(
                {"provider": cfg.provider, "model": model, "kind": "malformed_reply", "reason": str(exc)[:300]}
            )
            continue
        return Reading(items=items, provider=cfg.provider, model=model, failures=failures, usage=usage)
    summary = "; ".join(f"{f['model']}: {f['kind']}: {f['reason'][:160]}" for f in failures)
    raise ProviderError("vision", f"every vision model failed ({summary})", failures=failures)


# ---------- confirming numbers against the text layer ----------


def number_values(token: str) -> set[Decimal]:
    """Every value a written number can mean under the declared separator rule.

    '.' and ',' are separators. Either every separator groups thousands (all the same character, each group
    after the first exactly three digits), or the last one is the decimal mark and any earlier ones group
    thousands (all the other character, three-digit groups). '3,400' can therefore be 3400 or 3.4; '3.4' is 3.4.
    """
    seps = [c for c in token if c in ".,"]
    groups = re.split(r"[.,]", token)
    if not seps:
        return {Decimal(token)}
    out: set[Decimal] = set()
    if len(set(seps)) == 1 and all(len(g) == 3 for g in groups[1:]):
        out.add(Decimal("".join(groups)))
    head = seps[:-1]
    if (not head or (len(set(head)) == 1 and head[0] != seps[-1])) and all(len(g) == 3 for g in groups[1:-1]):
        out.add(Decimal("".join(groups[:-1]) + "." + groups[-1]))
    return out


def numbers_in(text: str) -> list[str]:
    return _NUMBER.findall(text)


def _confirmed(token: str, layer: set[Decimal], scales: list[int]) -> bool:
    for v in number_values(token):
        for t in layer:
            for s in scales:
                if v == t * s or t == v * s:
                    return True
    return False


def verify_items(items: list[Item], layer_text: str, unit_scales: list[int]) -> list[Item]:
    """Mark each item confirmed or unconfirmed against the zone's text layer; unreadable items stay flagged."""
    layer_values: set[Decimal] = set()
    for tok in numbers_in(layer_text):
        layer_values |= number_values(tok)
    layer_words = {w.casefold() for w in _WORD.findall(layer_text)}
    for it in items:
        it.numbers = numbers_in(it.text)
        if it.confidence == "unreadable":
            it.status, it.checked = "unreadable", "none"
            it.missing = []
            continue
        if it.numbers:
            it.checked = "numbers"
            it.missing = [n for n in it.numbers if not _confirmed(n, layer_values, unit_scales)]
        else:
            it.checked = "words"
            words = _WORD.findall(it.text)
            # neither a number nor a word: nothing in the text layer can vouch for it
            it.missing = [w for w in words if w.casefold() not in layer_words] if words else [it.text]
        it.status = "unconfirmed" if it.missing else "confirmed"
    return items


def verify_zone(
    pdf: Path | bytes,
    page: int,
    zone: Zone,
    name: str,
    cfg: VisionSpec,
    client: httpx.Client,
    data_class: str,
) -> dict[str, Any]:
    """Render the zone, have the declared vision model read it, and confirm each item against the text layer."""
    if data_class not in cfg.data_classes:
        raise PolicyError(
            f"a drawing of data class {data_class!r} may not be sent to vision provider {cfg.provider!r} "
            f"(it may receive {cfg.data_classes})"
        )
    zone = check_zone(zone)
    started = time.monotonic()
    png = render_zone(pdf, page, zone, cfg.render_scale, cfg.max_zone_pixels)
    layer = text_layer(pdf, page, zone)
    reading = read_zone(png, cfg, client, name)
    items = verify_items(reading.items, layer, cfg.unit_scales)
    counts = {s: sum(1 for i in items if i.status == s) for s in ("confirmed", "unconfirmed", "unreadable")}
    return {
        "name": name,
        "page": page,
        "zone": list(zone),
        "data_class": data_class,
        "provider": reading.provider,
        "model": reading.model,
        "endpoint": cfg.base_url,
        "failed_attempts": reading.failures,
        "items": [asdict(i) for i in items],
        "counts": counts,
        "text_layer_chars": len(layer.strip()),
        "usage": reading.usage,
        "seconds": round(time.monotonic() - started, 3),
    }


class VisionNotConfigured(RuntimeError):
    """The deployment declares no vision model, so drawings cannot be read."""


def read_catalogue_drawing(harness: Harness, user: User, path: str, page: int, zone: Zone, name: str) -> dict[str, Any]:
    """Read a zone of a catalogued PDF the user may read, under that file's data class.

    Every attempt is audited: drawing_read when the model answered, drawing_read_failed when every vision model
    failed, and drawing_read_refused (with the reason) when the file, its type, its data class, the page or the zone
    stopped the read before any model was asked.
    """
    cfg = harness.vision
    if cfg is None:
        raise VisionNotConfigured("no vision model is configured (add a vision section to the config)")
    record: dict[str, Any] = {"user": user.id, "file": path, "page": page, "zone": list(zone), "name": name}
    try:
        catalogue = harness.catalogue
        with catalogue.lock:  # ingest may change the entries from another thread; read them under its lock
            permitted = catalogue.permitted(user.id, user.groups, user.admin)
            entry = next((catalogue.entry(i) for i in sorted(permitted) if catalogue.entry(i).path == path), None)
        if entry is None:
            raise LookupError(f"no file {path!r} that you can read")
        record["data_class"] = entry.data_class
        if Path(entry.path).suffix.lower() != ".pdf":
            raise DrawingError(f"{entry.path} is not a PDF")
        head, _, rest = entry.path.partition("/")
        root = harness.catalogue.extra_roots.get(head)
        source = root / rest if root is not None and rest else harness.catalogue.root / entry.path
        if harness.http_client is not None:
            result = verify_zone(source, page, zone, name, cfg, harness.http_client, entry.data_class)
        else:
            with httpx.Client(timeout=cfg.timeout_s) as client:
                result = verify_zone(source, page, zone, name, cfg, client, entry.data_class)
    except ProviderError as exc:
        harness.audit.append("drawing_read_failed", {**record, "provider": cfg.provider, "failures": exc.failures})
        raise
    except (LookupError, DrawingError, PolicyError) as exc:
        harness.audit.append("drawing_read_refused", {**record, "reason": str(exc)})
        raise
    harness.audit.append(
        "drawing_read",
        {
            **record,
            "provider": result["provider"],
            "model": result["model"],
            "counts": result["counts"],
            "failed_models": [f["model"] for f in result["failed_attempts"]],
        },
    )
    return {"file": path, **result}
