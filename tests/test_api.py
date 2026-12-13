"""Every HTTP route, its auth, its limits and its error mapping; structured request logs."""

import json
import logging

import pytest
from fastapi.testclient import TestClient

from kharness.api import RateLimiter, create_app
from kharness.harness import Limits
from kharness.types import ProviderError

from .conftest import make_harness
from .test_end_to_end import SCOPE_OK, margin_script

SARA = {"Authorization": "Bearer sara-token"}
OMAR = {"Authorization": "Bearer omar-token"}  # admin
DRAFT = {
    "name": "cost_ratio",
    "quantity": "cost_ratio",
    "unit": "ratio",
    "inputs": [{"name": "spend", "unit": "USD"}, {"name": "budget", "unit": "USD"}],
    "expression": "spend / budget",
    "tests": [{"inputs": {"spend": 50, "budget": 100}, "expected": 0.5}],
}


def client(deployment, script=(), **kw):
    h, main, _ = make_harness(deployment, list(script), **kw)
    return TestClient(create_app(h), raise_server_exceptions=False), h, main


def test_index_serves_ui(deployment):
    c, _, _ = client(deployment)
    r = c.get("/")
    assert r.status_code == 200 and "Upload documents" in r.text


def test_health_is_liveness_and_ready_reflects_providers(deployment):
    c, _h, main = client(deployment)
    assert c.get("/api/health").json()["ok"] is True
    r = c.get("/api/ready")
    assert r.status_code == 200 and r.json()["ready"] is True
    main.ready = False  # no orchestrator provider usable (no key)
    health = c.get("/api/health")
    assert health.status_code == 200 and health.json()["ok"] is True and health.json()["ready"] is False
    r = c.get("/api/ready", headers=SARA)
    assert r.status_code == 503 and r.json()["ready"] is False and "orchestrator" in r.json()["detail"]


def test_me_requires_a_valid_token(deployment):
    c, _, _ = client(deployment)
    assert c.get("/api/me").status_code == 401
    assert c.get("/api/me", headers={"Authorization": "Bearer wrong"}).status_code == 401
    me = c.get("/api/me", headers=SARA).json()
    assert me == {"id": "sara", "name": "Sara", "groups": ["finance"], "admin": False, "enterprise": "Enterprise"}


def test_files_list_and_upload_rules(deployment):
    c, h, _ = client(deployment, limits=Limits(max_upload_bytes=100))
    paths = [f["path"] for f in c.get("/api/files", headers=SARA).json()]
    assert paths == ["finance/sales.csv"]
    ok = c.post("/api/files", headers=SARA, files={"file": ("b.csv", b"item,amount\nsteel,4500\n", "text/csv")})
    assert ok.status_code == 200 and ok.json()["path"] == "uploads/sara/b.csv"
    assert (h.state_dir / "uploads" / "sara" / "b.csv").exists()
    big = c.post("/api/files", headers=SARA, files={"file": ("big.csv", b"a,b\n" + b"1,2\n" * 30, "text/csv")})
    assert big.status_code == 413
    assert not (h.state_dir / "uploads" / "sara" / "big.csv").exists()
    bad_class = c.post(
        "/api/files",
        headers=SARA,
        files={"file": ("c.csv", b"a\n1\n", "text/csv")},
        data={"data_class": "top-secret"},
    )
    assert bad_class.status_code == 400 and "unknown data class" in bad_class.json()["detail"]
    hidden = c.post("/api/files", headers=SARA, files={"file": (".env", b"X=1", "text/plain")})
    assert hidden.status_code == 400
    assert c.post("/api/files", files={"file": ("x.csv", b"a\n", "text/csv")}).status_code == 401


def test_kernel_routes(deployment):
    script = [
        SCOPE_OK,
        [
            (
                "propose_kernel",
                {
                    "name": "north_margin",
                    "purpose": "North monthly margin",
                    "when_to_use": "monthly review",
                    "steps": ["read North row", "call enterprise.net_margin"],
                    "examples": [
                        {
                            "formula": "enterprise.net_margin",
                            "inputs": {"revenue": 1200000, "cost": 900000},
                            "expected": 0.25,
                        }
                    ],
                },
            )
        ],
        "Draft saved.",
    ]
    c, h, _ = client(deployment, script)
    assert c.post("/api/ask", headers=SARA, json={"question": "Save a kernel"}).status_code == 200
    k = c.get("/api/kernels", headers=SARA).json()
    assert [d["name"] for d in k["drafts"]] == ["north_margin"] and "north_margin" not in str(k["kernels"])
    assert c.post("/api/kernels/north_margin/approve", headers=OMAR).status_code == 400  # not omar's
    ok = c.post("/api/kernels/north_margin/approve", headers=SARA)
    assert ok.status_code == 200 and ok.json()["approval_hash"]
    assert "north_margin" in [x["name"] for x in c.get("/api/kernels", headers=SARA).json()["kernels"]]
    assert c.post("/api/kernels/nope/retire", headers=SARA).status_code == 400
    r = c.post("/api/kernels/north_margin/retire", headers=SARA)
    assert r.json() == {"name": "north_margin", "status": "retired"}
    kinds = [e["kind"] for e in h.audit.tail(10)]
    assert "kernel_approved" in kinds and "kernel_retired" in kinds


def draft_script(draft):
    return [SCOPE_OK, [("propose_formula", draft)], "Staged."]


def test_formula_draft_routes_owner_only(deployment):
    c, _h, _ = client(deployment, draft_script(DRAFT))
    c.post("/api/ask", headers=SARA, json={"question": "Make a formula"})
    drafts = c.get("/api/formulas", headers=SARA).json()["drafts"]
    assert len(drafts) == 1 and c.get("/api/formulas", headers=OMAR).json()["drafts"] == []
    did = drafts[0]["draft_id"]
    denied = c.post(f"/api/formulas/drafts/{did}/approve", headers=OMAR)  # an admin, but not the owner
    assert denied.status_code == 403 and "only the owner" in denied.json()["detail"]
    assert c.post("/api/formulas/drafts/draft_missing/approve", headers=SARA).status_code == 404
    ok = c.post(f"/api/formulas/drafts/{did}/approve", headers=SARA)
    assert ok.status_code == 200 and ok.json()["name"] == "user.sara.cost_ratio"
    assert "user.sara.cost_ratio" in [f["name"] for f in c.get("/api/formulas", headers=SARA).json()["formulas"]]


@pytest.mark.parametrize(
    "broken",
    [
        dict(DRAFT, inputs=[{"nom": "spend"}]),
        dict(DRAFT, tests=[{"inputs": [1, 2], "expected": "half"}]),
        dict(DRAFT, expression="spend / budget", tests=[]),
        dict(DRAFT, inputs="spend, budget"),
    ],
)
def test_malformed_formula_draft_never_reaches_a_500(deployment, broken):
    c, h, _ = client(deployment, draft_script(broken))
    r = c.post("/api/ask", headers=SARA, json={"question": "Make a formula"})
    assert r.status_code == 200
    assert h.drafts == {}
    assert json.loads(r.json()["trace"][0]["result"])["error"]


def test_draft_failing_its_own_test_is_a_400(deployment):
    c, h, _ = client(
        deployment, draft_script(dict(DRAFT, tests=[{"inputs": {"spend": 50, "budget": 100}, "expected": 9}]))
    )
    c.post("/api/ask", headers=SARA, json={"question": "Make a formula"})
    did = next(iter(h.drafts))
    r = c.post(f"/api/formulas/drafts/{did}/approve", headers=SARA)
    assert r.status_code == 400 and "expected 9" in r.json()["detail"]


def test_review_route_admin_only(deployment):
    near_dup = dict(
        DRAFT,
        name="my_margin",
        quantity="my_margin",
        inputs=[{"name": "revenue", "unit": "USD"}, {"name": "cost", "unit": "USD"}],
        expression="(revenue - cost) / revenue",
        tests=[{"inputs": {"revenue": 100, "cost": 75}, "expected": 0.25}],
    )
    c, h, _ = client(deployment, draft_script(near_dup))
    c.post("/api/ask", headers=SARA, json={"question": "Make a formula"})
    did = next(iter(h.drafts))
    assert c.post(f"/api/formulas/drafts/{did}/approve", headers=SARA).json()["status"] == "pending_review"
    body = {"formula": "user.sara.my_margin", "approved": True}
    assert c.post("/api/formulas/review", headers=SARA, json=body).status_code == 403
    r = c.post("/api/formulas/review", headers=OMAR, json=body)
    assert r.json() == {"name": "user.sara.my_margin", "status": "active"}
    assert c.post("/api/formulas/review", headers=OMAR, json=body).status_code == 400  # no longer pending


def test_admin_publish_formula_reverifies_kernels(deployment):
    c, h, _ = client(deployment)
    changed = {
        "name": "net_margin",
        "quantity": "net_margin",
        "unit": "ratio",
        "inputs": [{"name": "revenue", "unit": "USD", "min": 0}, {"name": "cost", "unit": "USD", "min": 0}],
        "expression": "(revenue - cost) / revenue * 100",
        "tests": [{"inputs": {"revenue": 100, "cost": 75}, "expected": 25}],
    }
    assert c.post("/api/admin/formulas", headers=SARA, json=changed).status_code == 403
    assert c.post("/api/admin/formulas", headers=OMAR, json={"name": "x"}).status_code == 422
    r = c.post("/api/admin/formulas", headers=OMAR, json=changed)
    assert r.status_code == 200 and r.json()["version"] == 2 and r.json()["kernels_flagged"] == ["regional_margin"]
    assert "regional_margin" not in [k["name"] for k in h.kernels.index("sara")]
    status = c.get("/api/admin/status", headers=OMAR).json()
    assert status["flagged_kernels"][0]["name"] == "regional_margin"
    assert {"formula_published", "kernels_flagged"} <= {e["kind"] for e in h.audit.tail(10)}
    bad = dict(changed, tests=[{"inputs": {"revenue": 100, "cost": 75}, "expected": 1}])
    assert c.post("/api/admin/formulas", headers=OMAR, json=bad).status_code == 400


def test_ask_route_and_error_mapping(deployment):
    c, _h, main = client(deployment, margin_script())
    r = c.post("/api/ask", headers=SARA, json={"question": "What was North's net margin in October?"})
    assert r.status_code == 200 and r.json()["removed"] == [] and r.json()["audit_hash"]
    assert c.post("/api/ask", headers=SARA, json={"question": "   "}).status_code == 422
    assert c.post("/api/ask", headers=SARA, json={"question": "q", "conversation_id": "../x"}).status_code == 422

    def fail(*a, **k):
        raise ProviderError("server", "down")

    main.complete = fail
    assert c.post("/api/ask", headers=SARA, json={"question": "q"}).status_code == 502
    main.ready = False
    assert c.post("/api/ask", headers=SARA, json={"question": "q"}).status_code == 409


def test_question_length_cap(deployment):
    c, _, main = client(deployment, limits=Limits(max_question_chars=50))
    r = c.post("/api/ask", headers=SARA, json={"question": "x" * 51})
    assert r.status_code == 413 and main.seen == []


def test_rate_limit_per_user(deployment):
    now = [0.0]
    limiter = RateLimiter(2, clock=lambda: now[0])
    h, _, _ = make_harness(deployment, [SCOPE_OK, "No figures.", SCOPE_OK, "No figures.", SCOPE_OK, "No figures."])
    c = TestClient(create_app(h, limiter))
    for _ in range(2):
        assert c.post("/api/ask", headers=SARA, json={"question": "q"}).status_code == 200
    r = c.post("/api/ask", headers=SARA, json={"question": "q"})
    assert r.status_code == 429 and int(r.headers["retry-after"]) >= 1
    assert c.post("/api/ask", headers=OMAR, json={"question": "q"}).status_code == 200  # per user
    now[0] = 61.0
    assert c.post("/api/ask", headers=SARA, json={"question": "q"}).status_code != 429


def test_audit_route_scoped_by_user(deployment):
    c, h, _ = client(deployment, [SCOPE_OK, "Nothing to report."])
    c.post("/api/ask", headers=SARA, json={"question": "q"})
    h.audit.append("answer", {"user": "omar", "question": "private"})
    mine = c.get("/api/audit", headers=SARA).json()
    assert mine and all(e["record"]["user"] == "sara" for e in mine)
    assert {e["record"].get("user") for e in c.get("/api/audit", headers=OMAR).json()} >= {"sara", "omar"}


def test_admin_status_reports_tampering(deployment):
    c, h, _ = client(deployment, [SCOPE_OK, "Nothing to report."])
    assert c.get("/api/admin/status", headers=SARA).status_code == 403
    c.post("/api/ask", headers=SARA, json={"question": "q"})
    assert c.get("/api/admin/status", headers=OMAR).json()["audit"]["intact"] is True
    text = h.audit.path.read_text().replace('"question": "q"', '"question": "edited"')
    h.audit.path.write_text(text)
    st = c.get("/api/admin/status", headers=OMAR).json()
    assert st["audit"]["intact"] is False and "altered" in st["audit"]["message"]
    assert st["versions"]["standing_rules"].startswith("sha256:")


def test_structured_request_log_and_request_id(deployment, caplog):
    c, h, _ = client(deployment)
    caplog.set_level(logging.INFO, logger="kharness.api")
    r = c.get("/api/me", headers={**SARA, "X-Request-ID": "abc-123"})
    assert r.headers["X-Request-ID"] == "abc-123"
    rec = next(x for x in caplog.records if x.getMessage() == "request")
    assert (rec.request_id, rec.user, rec.route, rec.status, rec.method) == ("abc-123", "sara", "/api/me", 200, "GET")
    assert rec.latency_ms >= 0

    def boom(*a, **k):
        raise RuntimeError("disk on fire")

    h.versions = boom
    caplog.clear()
    r = c.get("/api/health", headers=SARA)
    assert r.status_code == 500 and r.json()["request_id"] == r.headers["X-Request-ID"]
    err = next(x for x in caplog.records if x.getMessage() == "request")
    assert err.status == 500 and "disk on fire" in err.error


def test_json_formatter_emits_one_json_object():
    from kharness.logs import JsonFormatter

    rec = logging.LogRecord("kharness.api", logging.INFO, __file__, 1, "request", None, None)
    rec.request_id, rec.status = "r1", 200
    line = json.loads(JsonFormatter().format(rec))
    assert line["message"] == "request" and line["request_id"] == "r1" and line["level"] == "info"


def test_harness_upload_enforces_cap_and_data_class(deployment):
    h, _, _ = make_harness(deployment, [], limits=Limits(max_upload_bytes=10))
    sara = h.settings.users["sara"]
    with pytest.raises(ValueError, match="larger than 10 bytes"):
        h.upload(sara, "a.csv", b"x" * 11, [], "internal")
    with pytest.raises(ValueError, match="unknown data class"):
        h.upload(sara, "a.csv", b"a\n1\n", [], "Internal")
