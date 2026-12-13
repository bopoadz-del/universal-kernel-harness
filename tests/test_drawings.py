"""Drawing reader: zone rendering, the declared vision model with fallback, and numbers confirmed against the PDF's
own text layer. Real PDFs are built here byte by byte; the model is a fake at the HTTP layer; no network, no keys."""

import base64
import json
import struct
import zlib
from decimal import Decimal

import httpx
import pytest
from fastapi.testclient import TestClient

from kharness import cli, drawings
from kharness.api import create_app
from kharness.config import ConfigError, VisionSpec, parse_config
from kharness.types import PolicyError, ProviderError

from .conftest import make_harness
from .test_config import write_config

KEY_ENV = "KH_TEST_VISION_KEY"
KEY = "vision-secret-value-123"
SARA = {"Authorization": "Bearer sara-token"}
OMAR = {"Authorization": "Bearer omar-token"}  # admin


def make_pdf(pages):
    """A real PDF: each page {w, h, rotate, texts: [(x, baseline from bottom, size, text)], rects: [(x, y, w, h)]}."""
    objs = []

    def add(body):
        objs.append(body)
        return len(objs)

    font = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    pages_id = add(b"")
    kids = []
    for pg in pages:
        ops = [f"{x} {y} {w} {h} re f" for (x, y, w, h) in pg.get("rects", [])]
        for x, y, size, text in pg.get("texts", []):
            t = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
            ops.append(f"BT /F1 {size} Tf {x} {y} Td ({t}) Tj ET")
        stream = "\n".join(ops).encode()
        content = add(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
        rot = f" /Rotate {pg['rotate']}" if pg.get("rotate") else ""
        kids.append(
            add(
                f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 {pg['w']} {pg['h']}]{rot} "
                f"/Resources << /Font << /F1 {font} 0 R >> >> /Contents {content} 0 R >>".encode()
            )
        )
    objs[pages_id - 1] = f"<< /Type /Pages /Kids [{' '.join(f'{k} 0 R' for k in kids)}] /Count {len(kids)} >>".encode()
    root = add(f"<< /Type /Catalog /Pages {pages_id} 0 R >>".encode())
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    for o in offsets:
        out += f"{o:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objs) + 1} /Root {root} 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


# page 1 (400 x 300 points): two text runs in different corners and one filled square
# zone A (top-left, y from the top): "WIDTH 3,400"; zone B (bottom-right): "NOTE 12.5"; the square at 300..340, 60..100
SHEET = make_pdf(
    [
        {
            "w": 400,
            "h": 300,
            "texts": [(50, 250, 12, "WIDTH 3,400"), (250, 50, 12, "NOTE 12.5")],
            "rects": [(300, 200, 40, 40)],
        },
        {"w": 400, "h": 300, "rotate": 90, "texts": [(50, 250, 12, "SPAN 1.234,5")], "rects": [(300, 200, 40, 40)]},
    ]
)
ZONE_A = (40, 30, 200, 70)
ZONE_B = (240, 230, 400, 260)
SQUARE = (300, 60, 340, 100)


def png_info(png):
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    w, h = struct.unpack(">II", png[16:24])
    return w, h, png[25]


def dark_fraction(png):
    w, h, color = png_info(png)
    channels = {0: 1, 2: 3, 6: 4}[color]
    i = png.index(b"IDAT")
    n = struct.unpack(">I", png[i - 4 : i])[0]
    raw = zlib.decompress(png[i + 4 : i + 4 + n])
    row = w * channels + 1
    pixels = [raw[r * row + 1 + c * channels] for r in range(h) for c in range(w)]
    return sum(1 for p in pixels if p < 128) / len(pixels)


def vision_cfg(**kw):
    base = {
        "provider": "visionco",
        "base_url": "https://vision.example.test/v1",
        "api_key_env": KEY_ENV,
        "model": "vision-primary",
        "fallback_models": ["vision-backup"],
        "render_scale": 2,
    }
    return VisionSpec.model_validate({**base, **kw})


def reply(items):
    return {
        "choices": [{"message": {"content": json.dumps({"extracted_items": items})}}],
        "usage": {"prompt_tokens": 9},
    }


class FakeVision:
    """The vision endpoint at the HTTP layer: per-model scripted answers, every request recorded."""

    def __init__(self, answers):
        self.answers = answers  # model -> (status, json body) or list of those, one per call
        self.requests = []

    def __call__(self, request):
        body = json.loads(request.content)
        self.requests.append({"url": str(request.url), "headers": dict(request.headers), "body": body})
        answer = self.answers[body["model"]]
        status, payload = answer.pop(0) if isinstance(answer, list) else answer
        if isinstance(payload, str):
            return httpx.Response(status, text=payload)
        return httpx.Response(status, json=payload)

    def client(self):
        return httpx.Client(transport=httpx.MockTransport(self))


@pytest.fixture(autouse=True)
def vision_key(monkeypatch):
    monkeypatch.setenv(KEY_ENV, KEY)


# ---------- rendering and the text layer ----------


def test_render_crops_the_zone_at_the_declared_scale():
    png = drawings.render_zone(SHEET, 1, SQUARE, 2, 10**7)
    assert png_info(png)[:2] == (80, 80)
    assert dark_fraction(png) == 1.0  # the zone is exactly the filled square
    assert dark_fraction(drawings.render_zone(SHEET, 1, (100, 150, 200, 250), 2, 10**7)) == 0.0
    w, h, _ = png_info(drawings.render_zone(SHEET, 1, (0, 0, 100, 50), 3, 10**7))
    assert (w, h) == (300, 150)


def test_rotated_page_renders_and_reads_in_displayed_coordinates():
    # displayed 300 x 400; the square (unrotated x 300..340, 60..100 from the top) shows at x 200..240, y 300..340
    assert dark_fraction(drawings.render_zone(SHEET, 2, (200, 300, 240, 340), 2, 10**7)) == 1.0
    assert dark_fraction(drawings.render_zone(SHEET, 2, (40, 40, 100, 100), 2, 10**7)) == 0.0
    assert drawings.text_layer(SHEET, 2, (240, 40, 270, 160)).strip() == "SPAN 1.234,5"


# one page per rotation, same content in PDF space: "LEFT 1,250" near the top-left (x 20..83, y 260..269 from the
# bottom), "RIGHT 7,800" near the bottom-right (x 300..371, y 30..39) and a filled box (x 20..60, y 100..130).
# Displayed coordinates worked out by hand from the rotation:
#   /Rotate 180 (400 x 300 shown): x = 400 - px, y = py.       /Rotate 270 (300 x 400 shown): x = 300 - py, y = 400 - px
TURNED = make_pdf(
    [
        {
            "w": 400,
            "h": 300,
            "rotate": rot,
            "texts": [(20, 260, 12, "LEFT 1,250"), (300, 30, 12, "RIGHT 7,800")],
            "rects": [(20, 100, 40, 30)],
        }
        for rot in (180, 270)
    ]
)
TURNED_ZONES = {
    # page: (zone around LEFT, zone around RIGHT, the box, an empty zone)
    1: ((310, 255, 390, 275), (20, 25, 110, 45), (340, 100, 380, 130), (100, 100, 200, 200)),
    2: ((25, 310, 45, 390), (255, 20, 275, 110), (170, 340, 200, 380), (100, 100, 200, 200)),
}


@pytest.mark.parametrize("page", [1, 2])
def test_half_and_three_quarter_turned_pages_read_in_displayed_coordinates(page):
    left, right, box, empty = TURNED_ZONES[page]
    # the rendering (pdfium's own rotation) agrees with the hand-worked position of the box
    assert dark_fraction(drawings.render_zone(TURNED, page, box, 2, 10**7)) == 1.0
    assert dark_fraction(drawings.render_zone(TURNED, page, empty, 2, 10**7)) == 0.0
    # and the text layer read for a zone is the text shown there, not the text at a mirrored position
    assert drawings.text_layer(TURNED, page, left).strip() == "LEFT 1,250"
    assert drawings.text_layer(TURNED, page, right).strip() == "RIGHT 7,800"
    assert drawings.text_layer(TURNED, page, empty).strip() == ""


@pytest.mark.parametrize("page", [1, 2])
def test_verify_on_turned_pages_confirms_only_what_the_zone_holds(page):
    left, right, _, _ = TURNED_ZONES[page]
    items = [
        {"text": "1,250", "type": "dimension", "confidence": "high"},
        {"text": "7,800", "type": "dimension", "confidence": "high"},
        {"text": "LEFT", "type": "label", "confidence": "high"},
    ]
    fake = FakeVision({"vision-primary": [(200, reply(items)), (200, reply(items))]})
    cfg = vision_cfg(unit_scales=[1])
    out = drawings.verify_zone(TURNED, page, left, "left", cfg, fake.client(), "internal")
    assert [i["status"] for i in out["items"]] == ["confirmed", "unconfirmed", "confirmed"]
    assert out["text_layer_chars"] == len("LEFT 1,250")
    out = drawings.verify_zone(TURNED, page, right, "right", cfg, fake.client(), "internal")
    assert [i["status"] for i in out["items"]] == ["unconfirmed", "confirmed", "unconfirmed"]
    assert out["items"][0]["missing"] == ["1,250"] and out["text_layer_chars"] == len("RIGHT 7,800")


def test_text_layer_is_only_the_zone():
    assert drawings.text_layer(SHEET, 1, ZONE_A).strip() == "WIDTH 3,400"
    assert drawings.text_layer(SHEET, 1, ZONE_B).strip() == "NOTE 12.5"
    assert drawings.text_layer(SHEET, 1, (100, 150, 200, 250)).strip() == ""


@pytest.mark.parametrize(
    ("page", "zone", "pixels", "message"),
    [
        (3, ZONE_A, 10**7, "out of range"),
        (0, ZONE_A, 10**7, "out of range"),
        (1, (0, 0, 401, 10), 10**7, "outside the page"),
        (1, (0, 0, 400, 300), 1000, "max_zone_pixels"),
    ],
)
def test_bad_page_or_zone_is_refused(page, zone, pixels, message):
    with pytest.raises(drawings.DrawingError, match=message):
        drawings.render_zone(SHEET, page, zone, 2, pixels)


@pytest.mark.parametrize("text", ["1,2,3", "a,b,c,d", "10,0,5,20", "0,0,0,0", "-1,0,5,5", "1,2,3,inf"])
def test_zone_text_must_be_a_real_rectangle(text):
    with pytest.raises(drawings.DrawingError):
        drawings.parse_zone(text)


def test_not_a_pdf_is_a_clear_error(tmp_path):
    bad = tmp_path / "x.pdf"
    bad.write_text("not a pdf")
    with pytest.raises(drawings.DrawingError, match="PDF"):
        drawings.render_zone(bad, 1, ZONE_A, 2, 10**7)


# ---------- numbers: the declared normalisation ----------


@pytest.mark.parametrize(
    ("token", "values"),
    [
        ("12", {"12"}),
        ("3.4", {"3.4"}),
        ("3,400", {"3400", "3.400"}),
        ("1,5", {"1.5"}),
        ("1.234,5", {"1234.5"}),
        ("1,234,567", {"1234567"}),
        ("1,234.56", {"1234.56"}),
        ("1.2.3", set()),
    ],
)
def test_number_values(token, values):
    assert drawings.number_values(token) == {Decimal(v) for v in values}


def test_items_confirmed_or_unconfirmed_against_the_text_layer():
    items = drawings.parse_reply(
        json.dumps(
            {
                "extracted_items": [
                    {"text": "3,400", "type": "dimension", "confidence": "high"},
                    {"text": "3.4 m", "type": "dimension", "confidence": "high"},  # same length in metres
                    {"text": "3,450", "type": "dimension", "confidence": "high"},  # misread
                    {"text": "34", "type": "dimension", "confidence": "low"},  # off by a factor that is not declared
                    {"text": "WIDTH", "type": "label", "confidence": "high"},
                    {"text": "HEIGHT", "type": "label", "confidence": "high"},
                    {"text": "3?00", "type": "dimension", "confidence": "unreadable"},
                ]
            }
        )
    )
    out = drawings.verify_items(items, "WIDTH 3,400", [1, 1000])
    assert [(i.text, i.status) for i in out] == [
        ("3,400", "confirmed"),
        ("3.4 m", "confirmed"),
        ("3,450", "unconfirmed"),
        ("34", "unconfirmed"),
        ("WIDTH", "confirmed"),
        ("HEIGHT", "unconfirmed"),
        ("3?00", "unreadable"),
    ]
    assert out[2].missing == ["3,450"] and out[2].checked == "numbers" and out[4].checked == "words"
    # a second input, decimal-comma notation: only numbers present in that zone's layer are confirmed
    items = drawings.parse_reply(
        json.dumps(
            {
                "extracted_items": [
                    {"text": "1234.5", "type": "dimension", "confidence": "high"},
                    {"text": "1.234,5 / 7", "type": "note", "confidence": "high"},
                ]
            }
        )
    )
    out = drawings.verify_items(items, "SPAN 1.234,5", [1])
    assert [i.status for i in out] == ["confirmed", "unconfirmed"]
    assert out[1].missing == ["7"]
    # the unit factor is declared, not assumed: without 1000, metres no longer confirm millimetres
    items = drawings.parse_reply(
        json.dumps({"extracted_items": [{"text": "3.4", "type": "dimension", "confidence": "high"}]})
    )
    assert drawings.verify_items(items, "3,400", [1])[0].status == "confirmed"  # 3,400 may be written 3.4
    items = drawings.parse_reply(
        json.dumps({"extracted_items": [{"text": "3.4", "type": "dimension", "confidence": "high"}]})
    )
    assert drawings.verify_items(items, "3400", [1])[0].status == "unconfirmed"
    items = drawings.parse_reply(
        json.dumps({"extracted_items": [{"text": "3.4", "type": "dimension", "confidence": "high"}]})
    )
    assert drawings.verify_items(items, "3400", [1, 1000])[0].status == "confirmed"


def test_empty_text_layer_confirms_nothing():
    items = drawings.parse_reply(
        json.dumps({"extracted_items": [{"text": "250", "type": "dimension", "confidence": "high"}]})
    )
    assert drawings.verify_items(items, "", [1, 1000])[0].status == "unconfirmed"


def one(text, layer, scales, confidence="high", kind="dimension"):
    items = drawings.parse_reply(
        json.dumps({"extracted_items": [{"text": text, "type": kind, "confidence": confidence}]})
    )
    return drawings.verify_items(items, layer, scales)[0]


@pytest.mark.parametrize(
    ("reading", "layer"),
    [
        ("3400", "3.4"),  # millimetres read, metres written
        ("12500 mm", "L = 12.5 m"),
        ("3.4", "3400"),  # metres read, millimetres written
        ("12.5 m", "12500"),
    ],
)
def test_declared_unit_scale_confirms_both_directions(reading, layer):
    assert one(reading, layer, [1, 1000]).status == "confirmed"
    # the same pair with the factor not declared is not confirmed, in either direction
    item = one(reading, layer, [1])
    assert item.status == "unconfirmed" and item.missing == drawings.numbers_in(reading)


def test_only_declared_factors_count():
    assert one("340", "3.4", [1, 1000]).status == "unconfirmed"  # 100 is not declared
    assert one("340", "3.4", [1, 100]).status == "confirmed"
    assert one("0.034", "3.4", [1, 100]).status == "confirmed"


def test_unit_scales_confirm_generously_on_small_numbers():
    # documented behaviour: with [1, 1000] a bare "3" in the zone (a grid label, say) confirms 3000 and 0.003,
    # because each could be the same length in the other unit; only the declared factors widen what matches
    for reading in ("3000", "0.003", "0.0030", "3 m"):
        assert one(reading, "GRID 3", [1, 1000]).status == "confirmed"
    for reading in ("3000", "0.0030"):
        assert one(reading, "GRID 3", [1]).status == "unconfirmed"
    # "0.003" also matches 3 under the separator rule alone (a thousands group after 0), with no factor at all
    assert one("0.003", "GRID 3", [1]).status == "confirmed"
    assert one("30", "GRID 3", [1, 1000]).status == "unconfirmed"


@pytest.mark.parametrize("text", ["\u2300", "+/-", "#"])
def test_item_with_neither_number_nor_word_is_never_confirmed(text):
    # nothing in a text layer can vouch for a lone symbol, even when the same symbol is in the zone
    for layer in (text, f"WIDTH 3,400 {text}"):
        item = one(text, layer, [1, 1000], kind="note")
        assert item.status == "unconfirmed" and item.checked == "words" and item.missing == [text]
    assert one(text, text, [1], confidence="unreadable", kind="note").status == "unreadable"


# ---------- the model call ----------


def test_verify_zone_end_to_end_names_provider_and_model():
    fake = FakeVision(
        {
            "vision-primary": (
                200,
                reply(
                    [
                        {"text": "WIDTH", "type": "label", "confidence": "high"},
                        {"text": "3,400", "type": "dimension", "confidence": "high"},
                        {"text": "3,800", "type": "dimension", "confidence": "low"},
                    ]
                ),
            )
        }
    )
    result = drawings.verify_zone(SHEET, 1, ZONE_A, "zone A", vision_cfg(), fake.client(), "internal")
    assert result["provider"] == "visionco" and result["model"] == "vision-primary"
    assert result["endpoint"] == "https://vision.example.test/v1" and result["failed_attempts"] == []
    assert result["counts"] == {"confirmed": 2, "unconfirmed": 1, "unreadable": 0}
    assert [i["status"] for i in result["items"]] == ["confirmed", "confirmed", "unconfirmed"]
    assert result["text_layer_chars"] == len("WIDTH 3,400") and result["usage"] == {"prompt_tokens": 9}
    (req,) = fake.requests
    assert req["url"] == "https://vision.example.test/v1/chat/completions"
    assert req["headers"]["authorization"] == f"Bearer {KEY}"
    body = req["body"]
    assert body["response_format"] == {"type": "json_object"} and body["model"] == "vision-primary"
    parts = body["messages"][1]["content"]
    assert parts[0] == {"type": "text", "text": "Zone: zone A"}
    url = parts[1]["image_url"]["url"]
    assert url.startswith("data:image/png;base64,")
    assert png_info(base64.b64decode(url.split(",", 1)[1]))[:2] == (320, 80)  # 160 x 40 points at scale 2


def test_fallback_model_answers_when_the_primary_errors():
    fake = FakeVision(
        {
            "vision-primary": (500, "upstream down"),
            "vision-backup": (200, reply([{"text": "12.5", "type": "dimension", "confidence": "high"}])),
        }
    )
    result = drawings.verify_zone(SHEET, 1, ZONE_B, "zone B", vision_cfg(), fake.client(), "internal")
    assert result["model"] == "vision-backup" and result["provider"] == "visionco"
    assert [(f["model"], f["kind"]) for f in result["failed_attempts"]] == [("vision-primary", "server")]
    assert [r["body"]["model"] for r in fake.requests] == ["vision-primary", "vision-backup"]
    assert result["items"][0]["status"] == "confirmed"


@pytest.mark.parametrize(
    ("fallbacks", "answers"),
    [
        (["vision-backup"], {"vision-primary": (500, "down"), "vision-backup": (200, reply([]))}),
        (
            ["vision-backup", "vision-third"],
            {
                "vision-primary": (429, "slow down"),
                "vision-backup": (200, {"choices": [{"message": {"content": "not json"}}]}),
                "vision-third": (200, reply([])),
            },
        ),
    ],
)
def test_every_model_attempt_asks_for_temperature_zero(fallbacks, answers):
    fake = FakeVision(answers)
    result = drawings.verify_zone(
        SHEET, 1, ZONE_A, "a", vision_cfg(fallback_models=fallbacks), fake.client(), "internal"
    )
    assert result["model"] == fallbacks[-1]
    assert [r["body"]["model"] for r in fake.requests] == ["vision-primary", *fallbacks]
    for r in fake.requests:
        assert "temperature" in r["body"] and r["body"]["temperature"] == 0 and r["body"]["temperature"] is not False


def test_malformed_primary_reply_falls_back_and_is_recorded():
    bad = {"choices": [{"message": {"content": "Here are the items: WIDTH"}}]}
    fake = FakeVision(
        {
            "vision-primary": (200, bad),
            "vision-backup": (200, reply([{"text": "WIDTH", "type": "label", "confidence": "high"}])),
        }
    )
    result = drawings.verify_zone(SHEET, 1, ZONE_A, "a", vision_cfg(), fake.client(), "internal")
    assert result["model"] == "vision-backup"
    assert result["failed_attempts"][0]["kind"] == "malformed_reply"


def test_every_model_malformed_is_an_error_not_a_default():
    fake = FakeVision({"vision-primary": (200, {"choices": [{"message": {"content": "{}"}}]})})
    with pytest.raises(ProviderError, match="malformed_reply") as err:
        drawings.verify_zone(SHEET, 1, ZONE_A, "a", vision_cfg(fallback_models=[]), fake.client(), "internal")
    assert err.value.failures[0]["model"] == "vision-primary"


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        "[]",
        json.dumps({"items": []}),
        json.dumps({"extracted_items": [], "extra": 1}),
        json.dumps({"extracted_items": {"text": "1"}}),
        json.dumps({"extracted_items": [{"text": "1", "type": "dimension"}]}),
        json.dumps({"extracted_items": [{"text": "1", "type": "size", "confidence": "high"}]}),
        json.dumps({"extracted_items": [{"text": "1", "type": "dimension", "confidence": "sure"}]}),
        json.dumps({"extracted_items": [{"text": " ", "type": "label", "confidence": "high"}]}),
        json.dumps({"extracted_items": [{"text": 5, "type": "label", "confidence": "high"}]}),
        json.dumps({"extracted_items": [{"text": "1", "type": "label", "confidence": "high", "x": 1}]}),
    ],
)
def test_reply_shape_is_strict(content):
    with pytest.raises(drawings.VisionReplyError):
        drawings.parse_reply(content)


def test_missing_key_fails_every_model_and_never_leaks(monkeypatch):
    monkeypatch.delenv(KEY_ENV)
    fake = FakeVision({})
    with pytest.raises(ProviderError) as err:
        drawings.verify_zone(SHEET, 1, ZONE_A, "a", vision_cfg(), fake.client(), "internal")
    assert [f["kind"] for f in err.value.failures] == ["auth", "auth"] and fake.requests == []
    assert KEY_ENV in str(err.value)


def test_provider_error_text_is_redacted():
    fake = FakeVision({"vision-primary": (401, f"bad key {KEY}")})
    with pytest.raises(ProviderError) as err:
        drawings.verify_zone(SHEET, 1, ZONE_A, "a", vision_cfg(fallback_models=[]), fake.client(), "internal")
    assert KEY not in json.dumps(err.value.failures) and err.value.failures[0]["kind"] == "auth"


def test_data_class_the_provider_may_not_receive_never_leaves():
    fake = FakeVision({})
    with pytest.raises(PolicyError, match="restricted"):
        drawings.verify_zone(SHEET, 1, ZONE_A, "a", vision_cfg(), fake.client(), "restricted")
    assert fake.requests == []
    fake = FakeVision({"vision-primary": (200, reply([]))})
    cfg = vision_cfg(data_classes=["internal", "restricted"])
    assert drawings.verify_zone(SHEET, 1, ZONE_A, "a", cfg, fake.client(), "restricted")["counts"]["confirmed"] == 0


# ---------- config ----------


def config_dict(tmp_path, vision):
    p = write_config(tmp_path, tmp_path, {"id": "ops", "admin": True, "token_sha256": "0" * 64})
    cfg = json.loads(p.read_text())
    cfg["vision"] = vision
    cfg["allowed_providers"].append("visionco")
    return cfg


VISION = {
    "provider": "visionco",
    "base_url": "https://vision.example.test/v1",
    "api_key_env": KEY_ENV,
    "model": "vision-primary",
    "fallback_models": ["vision-backup"],
}


def test_vision_config_validates_at_boot(tmp_path):
    cfg = parse_config(config_dict(tmp_path, VISION))
    assert cfg.vision.provider == "visionco" and cfg.vision.render_scale == 4.0 and cfg.vision.unit_scales == [1, 1000]


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"api_key_env": None}, "api_key_env"),
        ({"model": ""}, "model"),
        ({"fallback_models": ["vision-primary"]}, "each model once"),
        ({"unit_scales": [1000]}, "must include 1"),
        ({"data_classes": ["secret"]}, "unknown data classes"),
        ({"base_url": "ftp://x"}, "base_url"),
        ({"render_scale": 0}, "render_scale"),
        ({"surprise": 1}, "surprise"),
    ],
)
def test_bad_vision_config_fails_loudly(tmp_path, change, message):
    vision = {k: v for k, v in {**VISION, **change}.items() if v is not None}
    with pytest.raises(ConfigError, match=message):
        parse_config(config_dict(tmp_path, vision))


def test_vision_provider_must_be_allowed(tmp_path):
    cfg = config_dict(tmp_path, VISION)
    cfg["allowed_providers"].remove("visionco")
    with pytest.raises(ConfigError, match="vision provider 'visionco' is not in allowed_providers"):
        parse_config(cfg)


# ---------- CLI ----------


def test_cli_read_drawing(tmp_path, monkeypatch, capsys):
    cfg = config_dict(tmp_path, {**VISION, "render_scale": 2})
    (tmp_path / "harness.json").write_text(json.dumps(cfg))
    pdf = tmp_path / "sheet.pdf"
    pdf.write_bytes(SHEET)
    fake = FakeVision({"vision-primary": (200, reply([{"text": "12.5", "type": "dimension", "confidence": "high"}]))})
    monkeypatch.setattr(cli, "vision_client", lambda timeout: fake.client())
    args = ["read-drawing", "--config", str(tmp_path / "harness.json"), "--pdf", str(pdf), "--page", "1"]
    with pytest.raises(SystemExit) as code:
        cli.main([*args, "--zone", "240,230,400,260", "--name", "zone B"])
    assert code.value.code == 0
    out = json.loads(capsys.readouterr().out)
    assert out["provider"] == "visionco" and out["model"] == "vision-primary" and out["counts"]["confirmed"] == 1
    with pytest.raises(SystemExit) as code:
        cli.main([*args, "--zone", "240,230,400,260", "--name", "b", "--data-class", "restricted"])
    assert code.value.code == 2 and "restricted" in capsys.readouterr().err
    fake.answers["vision-primary"] = (503, "busy")
    fake.answers["vision-backup"] = (503, "busy")
    with pytest.raises(SystemExit) as code:
        cli.main([*args, "--zone", "240,230,400,260", "--name", "b"])
    assert code.value.code == 1 and "every vision model failed" in capsys.readouterr().err
    with pytest.raises(SystemExit) as code:
        cli.main([*args, "--zone", "1,2,3", "--name", "b"])
    assert code.value.code == 2


def test_cli_needs_a_vision_section(tmp_path, capsys):
    p = write_config(tmp_path, tmp_path, {"id": "ops", "admin": True, "token_sha256": "0" * 64})
    with pytest.raises(SystemExit) as code:
        cli.main(
            ["read-drawing", "--config", str(p), "--pdf", "x.pdf", "--page", "1", "--zone", "0,0,1,1", "--name", "n"]
        )
    assert code.value.code == 2 and "no vision section" in capsys.readouterr().err


# ---------- API ----------


@pytest.fixture
def api(deployment):
    (deployment / "files" / "finance" / "sheet.pdf").write_bytes(SHEET)
    (deployment / "files" / "hr" / "sheet.pdf").write_bytes(SHEET)
    h, _, _ = make_harness(deployment, [])
    fake = FakeVision({"vision-primary": (200, reply([{"text": "3,400", "type": "dimension", "confidence": "high"}]))})
    h.vision, h.http_client = vision_cfg(), fake.client()
    return TestClient(create_app(h), raise_server_exceptions=False), h, fake


def body(path, zone=ZONE_A, page=1):
    return {"file": path, "page": page, "zone": list(zone), "name": "zone A"}


def test_api_reads_a_permitted_drawing_and_audits_it(api):
    c, h, fake = api
    assert c.post("/api/drawings/read", json=body("finance/sheet.pdf")).status_code == 401
    r = c.post("/api/drawings/read", json=body("finance/sheet.pdf"), headers=SARA)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["file"] == "finance/sheet.pdf" and out["provider"] == "visionco" and out["model"] == "vision-primary"
    assert out["items"][0]["status"] == "confirmed" and out["data_class"] == "internal"
    entry = [e["record"] for e in h.audit.tail(10, None) if e["kind"] == "drawing_read"][-1]
    assert entry["provider"] == "visionco" and entry["model"] == "vision-primary" and entry["user"] == "sara"
    assert len(fake.requests) == 1  # the unauthenticated call never reached the model


def test_api_error_mapping(api):
    c, h, fake = api
    # sara may not read hr files: same answer as a file that does not exist
    assert c.post("/api/drawings/read", json=body("hr/sheet.pdf"), headers=SARA).status_code == 404
    assert c.post("/api/drawings/read", json=body("finance/none.pdf"), headers=SARA).status_code == 404
    # the admin may read hr files, but they are restricted and the vision provider may not receive them
    r = c.post("/api/drawings/read", json=body("hr/sheet.pdf"), headers=OMAR)
    assert r.status_code == 409 and "restricted" in r.json()["detail"]
    assert c.post("/api/drawings/read", json=body("finance/sales.csv"), headers=SARA).status_code == 400
    r = c.post("/api/drawings/read", json=body("finance/sheet.pdf", zone=(0, 0, 500, 10)), headers=SARA)
    assert r.status_code == 400 and "outside the page" in r.json()["detail"]
    assert c.post("/api/drawings/read", json=body("finance/sheet.pdf", page=0), headers=SARA).status_code == 422
    fake.answers["vision-primary"] = (500, "down")
    fake.answers["vision-backup"] = (500, "down")
    r = c.post("/api/drawings/read", json=body("finance/sheet.pdf"), headers=SARA)
    assert r.status_code == 502 and len(r.json()["detail"]["failures"]) == 2
    assert any(e["kind"] == "drawing_read_failed" for e in h.audit.tail(10, None))
    h.vision = None
    assert c.post("/api/drawings/read", json=body("finance/sheet.pdf"), headers=SARA).status_code == 503


@pytest.fixture
def api_files(deployment):
    """A catalogue with drawings under names that are not .pdf: a CSV, and real PDF bytes saved as .txt."""
    (deployment / "files" / "finance" / "sheet.pdf").write_bytes(SHEET)
    (deployment / "files" / "finance" / "sheet.txt").write_bytes(SHEET)
    h, _, _ = make_harness(deployment, [])
    fake = FakeVision({"vision-primary": (200, reply([{"text": "3,400", "type": "dimension", "confidence": "high"}]))})
    h.vision, h.http_client = vision_cfg(), fake.client()
    return TestClient(create_app(h), raise_server_exceptions=False), h, fake


def refusals(h):
    return [e["record"] for e in h.audit.tail(30, None) if e["kind"] == "drawing_read_refused"]


@pytest.mark.parametrize("path", ["finance/sales.csv", "finance/sheet.txt"])
def test_non_pdf_catalogue_entry_is_refused_before_pdfium(api_files, monkeypatch, path):
    c, h, fake = api_files
    assert any(e.path == path for e in h.catalogue.entries.values())
    opened = []

    def no_pdfium(*args, **kwargs):
        opened.append(args)
        raise AssertionError("pdfium must not open a file that is not a PDF")

    monkeypatch.setattr(drawings.pdfium, "PdfDocument", no_pdfium)
    r = c.post("/api/drawings/read", json=body(path), headers=SARA)
    assert r.status_code == 400 and r.json()["detail"] == f"{path} is not a PDF"
    sara = h.authenticate("sara-token")
    with pytest.raises(drawings.DrawingError, match="is not a PDF"):
        drawings.read_catalogue_drawing(h, sara, path, 1, ZONE_A, "a")
    assert opened == [] and fake.requests == []
    refused = refusals(h)
    assert [x["reason"] for x in refused] == [f"{path} is not a PDF"] * 2
    assert refused[0]["user"] == "sara" and refused[0]["file"] == path and refused[0]["data_class"] == "internal"


def test_refused_reads_are_audited_with_the_reason(api):
    c, h, fake = api
    cases = [
        (body("hr/sheet.pdf"), OMAR, 409, "restricted"),  # data class the vision provider may not receive
        (body("finance/sheet.pdf", zone=(0, 0, 500, 10)), SARA, 400, "outside the page"),
        (body("finance/sheet.pdf", page=3), SARA, 400, "out of range"),
        (body("finance/none.pdf"), SARA, 404, "no file 'finance/none.pdf' that you can read"),
    ]
    for payload, who, status, _ in cases:
        assert c.post("/api/drawings/read", json=payload, headers=who).status_code == status
    refused = refusals(h)
    assert len(refused) == len(cases)
    for rec, (payload, who, _, reason) in zip(refused, cases, strict=True):
        assert reason in rec["reason"] and rec["file"] == payload["file"] and rec["page"] == payload["page"]
        assert rec["user"] == ("omar" if who is OMAR else "sara")
    assert refused[0]["data_class"] == "restricted" and "data_class" not in refused[3]
    assert fake.requests == []  # no refused read reached the model
    assert not any(e["kind"] == "drawing_read" for e in h.audit.tail(30, None))


# ---------- catalogue lock and plain http ----------


class DepthLock:
    """Wraps the catalogue's RLock and records how deeply this thread holds it."""

    def __init__(self, inner):
        self.inner, self.depth = inner, 0

    def __enter__(self):
        self.inner.acquire()
        self.depth += 1
        return self

    def __exit__(self, *exc):
        self.depth -= 1
        self.inner.release()


@pytest.mark.parametrize("path", ["finance/sheet.pdf", "finance/none.pdf"])
def test_file_lookup_holds_the_catalogue_lock_across_permission_and_match(api, monkeypatch, path):
    _, h, _ = api
    lock = DepthLock(h.catalogue.lock)
    monkeypatch.setattr(h.catalogue, "lock", lock)
    seen = []
    real_entry = h.catalogue.entry

    def entry(file_id):
        seen.append(lock.depth)
        return real_entry(file_id)

    monkeypatch.setattr(h.catalogue, "entry", entry)
    sara = h.authenticate("sara-token")
    try:
        drawings.read_catalogue_drawing(h, sara, path, 1, ZONE_A, "a")
    except LookupError:
        assert path.endswith("none.pdf")
    # every match runs inside the outer hold taken before permitted(), so an ingest can't change the set between
    assert seen and all(d >= 1 for d in seen)
    assert lock.depth == 0


@pytest.mark.parametrize(
    ("base_url", "ok"),
    [
        ("http://vision.example.test/v1", False),
        ("http://10.0.0.5:8000/v1", False),
        ("http://localhost:8000/v1", True),
        ("http://127.0.0.1:8000/v1", True),
        ("https://vision.example.test/v1", True),
    ],
)
def test_vision_key_never_goes_over_plain_http_to_a_remote_host(tmp_path, base_url, ok):
    cfg = config_dict(tmp_path, {**VISION, "base_url": base_url})
    if ok:
        assert parse_config(cfg).vision.base_url == base_url
    else:
        with pytest.raises(ConfigError, match="plain http to a remote host"):
            parse_config(cfg)
