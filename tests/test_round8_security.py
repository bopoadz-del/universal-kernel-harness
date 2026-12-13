"""Round 8, H11/H12: constant-time token checks, a minimal public health route, security headers and a strict CSP,
no keys over plain HTTP to a remote host, and token expiry and rotation."""

import base64
import hashlib
import json
import re
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from kharness import harness as harness_mod
from kharness.api import UI, content_security_policy, create_app
from kharness.config import ConfigError, ProviderSpec, is_loopback_host, parse_config
from kharness.harness import User, hash_token, load_config

from .conftest import make_harness
from .test_config import write_config

SARA = {"Authorization": "Bearer sara-token"}
OMAR = {"Authorization": "Bearer omar-token"}


def client(deployment):
    h, main, _ = make_harness(deployment, [])
    return TestClient(create_app(h), raise_server_exceptions=False), h, main


# ---------- constant-time comparison ----------


@pytest.mark.parametrize(("token", "who"), [("sara-token", "sara"), ("omar-token", "omar")])
def test_authenticate_compares_hashes_in_constant_time(deployment, monkeypatch, token, who):
    h, _, _ = make_harness(deployment, [])
    seen = []
    real = harness_mod.hmac.compare_digest

    def spy(a, b):
        seen.append((a, b))
        return real(a, b)

    monkeypatch.setattr(harness_mod.hmac, "compare_digest", spy)
    assert h.authenticate(token).id == who
    assert (h.settings.users[who].token_sha256, hash_token(token)) in seen
    seen.clear()
    assert h.authenticate("not-a-token") is None
    assert len(seen) == len(h.settings.users)  # every user's hash checked, none matched


# ---------- public routes say little ----------


@pytest.mark.parametrize("ready", [True, False])
def test_health_and_ready_hide_details_without_a_token(deployment, ready):
    c, _h, main = client(deployment)
    main.ready = ready
    health = c.get("/api/health")
    assert health.status_code == 200 and health.json() == {"ok": True, "ready": ready}
    r = c.get("/api/ready")
    assert r.status_code == (200 if ready else 503) and r.json() == {"ready": ready}
    # a wrong token is the same as none
    assert c.get("/api/health", headers={"Authorization": "Bearer nope"}).json() == {"ok": True, "ready": ready}


@pytest.mark.parametrize("headers", [SARA, OMAR])
def test_health_and_ready_give_details_to_a_signed_in_caller(deployment, headers):
    c, h, _ = client(deployment)
    body = c.get("/api/health", headers=headers).json()
    assert body["files"] == len(h.catalogue.entries) and body["models"] and "providers_ready" in body
    r = c.get("/api/ready", headers=headers).json()
    assert set(r) == {"ready", "detail", "providers_ready"}


# ---------- security headers and CSP ----------


def _inline_hashes(html):
    out = []
    for _tag, body in re.findall(r"<(script|style)>(.*?)</\1>", html, re.S):
        out.append("'sha256-" + base64.b64encode(hashlib.sha256(body.encode()).digest()).decode() + "'")
    return out


@pytest.mark.parametrize("path", ["/", "/api/health", "/api/me"])
def test_every_response_carries_security_headers(deployment, path):
    c, _, _ = client(deployment)
    r = c.get(path)
    csp = r.headers["Content-Security-Policy"]
    assert "frame-ancestors 'none'" in csp and "unsafe-inline" not in csp and "unsafe-eval" not in csp
    assert r.headers["X-Content-Type-Options"] == "nosniff" and r.headers["X-Frame-Options"] == "DENY"
    for h in _inline_hashes(UI.read_text(encoding="utf-8")):
        assert h in csp  # the page's own inline blocks are allowed by hash, and nothing else is


@pytest.mark.parametrize(("proto", "hsts"), [("https", True), ("http", False), ("https, http", True), ("", False)])
def test_hsts_only_when_the_request_came_over_tls(deployment, proto, hsts):
    c, _, _ = client(deployment)
    headers = {"X-Forwarded-Proto": proto} if proto else {}
    r = c.get("/api/health", headers=headers)
    assert ("Strict-Transport-Security" in r.headers) is hsts


def test_csp_hashes_follow_the_page_content():
    one = content_security_policy("<style>a{}</style><script>go()</script>")
    two = content_security_policy("<style>b{}</style><script>stop()</script><script>x()</script>")
    assert one != two
    assert all(h in one for h in _inline_hashes("<style>a{}</style><script>go()</script>"))
    assert all(h in two for h in _inline_hashes("<style>b{}</style><script>stop()</script><script>x()</script>"))
    assert "script-src 'none'" in content_security_policy("<p>no script</p>")


def test_ui_has_no_inline_handlers_or_style_attributes():
    html = UI.read_text(encoding="utf-8")
    # an inline handler (onclick=...) or style="..." would be blocked by the CSP, so the page must not use them,
    # neither in its markup nor in the HTML its script builds
    assert not re.search(r"\son[a-z]+\s*=\s*[\"']", html)
    assert not re.search(r"\sstyle\s*=\s*[\"']", html)


# ---------- no key over plain http to a remote host ----------


@pytest.mark.parametrize(
    ("url", "key", "headers", "ok"),
    [
        ("http://api.remote.example/v1", "K", {}, False),
        ("http://10.0.0.7:8000/v1", "K", {}, False),
        ("http://api.remote.example/v1", None, {"Authorization": "x"}, False),
        ("http://localhost:11434/v1", "K", {}, True),
        ("http://127.0.0.1:8000", "K", {}, True),
        ("http://[::1]:8000", "K", {}, True),
        ("http://api.remote.example/v1", None, {}, True),  # no key, nothing secret to leak
        ("https://api.remote.example/v1", "K", {}, True),
    ],
)
def test_plain_http_base_url_only_for_loopback_or_keyless(url, key, headers, ok):
    spec = {"name": "p", "kind": "openai_compat", "base_url": url, "extra_headers": headers}
    if key:
        spec["api_key_env"] = key
    if ok:
        ProviderSpec.model_validate(spec)
    else:
        with pytest.raises(ValueError, match="clear text"):
            ProviderSpec.model_validate(spec)


@pytest.mark.parametrize(
    ("host", "loop"),
    [
        ("localhost", True),
        ("a.localhost", True),
        ("127.9.9.9", True),
        ("[::1]", True),
        ("10.0.0.1", False),
        ("localhost.example", False),
        ("example.com", False),
    ],
)
def test_loopback_hosts(host, loop):
    assert is_loopback_host(host) is loop


# ---------- token expiry and rotation ----------


def _user(uid, primary, expires=None, more=()):
    return User(uid, uid, set(), hash_token(primary), token_expires=expires, more_tokens=tuple(more))


@pytest.mark.parametrize("days", [1, 30])
def test_an_expired_token_no_longer_signs_in(deployment, days):
    h, _, _ = make_harness(deployment, [])
    t0 = datetime(2027, 1, 1, tzinfo=UTC)
    h.settings.users = {"ann": _user("ann", "ann-1", expires=t0 + timedelta(days=days))}
    h.now = lambda: t0
    assert h.authenticate("ann-1").id == "ann"
    h.now = lambda: t0 + timedelta(days=days)
    assert h.authenticate("ann-1") is None


def test_rotation_keeps_both_tokens_until_the_old_one_expires(deployment):
    h, _, _ = make_harness(deployment, [])
    t0 = datetime(2027, 3, 1, tzinfo=UTC)
    old_until = t0 + timedelta(days=7)
    h.settings.users = {"ann": _user("ann", "new-token", more=[(hash_token("old-token"), old_until)])}
    h.now = lambda: t0
    assert h.authenticate("new-token").id == "ann" and h.authenticate("old-token").id == "ann"
    h.now = lambda: old_until + timedelta(seconds=1)
    assert h.authenticate("new-token").id == "ann" and h.authenticate("old-token") is None


def test_expiry_and_rotation_load_from_config(tmp_path, deployment):
    user = {
        "id": "ops",
        "admin": True,
        "token_sha256": hash_token("main"),
        "token_expires": "2030-01-01T00:00:00+00:00",
        "tokens": [
            {"sha256": hash_token("spare"), "expires": "2029-06-01T00:00:00+02:00"},
            {"sha256": hash_token("forever")},
        ],
    }
    h = load_config(write_config(tmp_path, deployment, user))
    h.now = lambda: datetime(2029, 1, 1, tzinfo=UTC)
    assert {t: h.authenticate(t) is not None for t in ("main", "spare", "forever")} == dict.fromkeys(
        ("main", "spare", "forever"), True
    )
    h.now = lambda: datetime(2029, 12, 1, tzinfo=UTC)
    assert [t for t in ("main", "spare", "forever") if h.authenticate(t)] == ["main", "forever"]
    h.now = lambda: datetime(2031, 1, 1, tzinfo=UTC)
    assert [t for t in ("main", "spare", "forever") if h.authenticate(t)] == ["forever"]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("token_expires", "2030-01-01T00:00:00"),
        ("token_expires", "next year"),
        ("tokens", [{"sha256": "abc"}]),
        ("tokens", [{"sha256": hash_token("x"), "expires": "2030-01-01"}]),
    ],
)
def test_bad_expiry_or_token_rejected(tmp_path, deployment, field, value):
    user = {"id": "ops", "admin": True, "token_sha256": hash_token("main"), field: value}
    cfg = json.loads(write_config(tmp_path, deployment, user).read_text())
    with pytest.raises(ConfigError):
        parse_config(cfg)
