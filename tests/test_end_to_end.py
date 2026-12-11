import json

from fastapi.testclient import TestClient

from kharness.api import create_app
from kharness.catalogue import Catalogue

from .conftest import make_harness

SCOPE_OK = '{"in_scope": true, "reason": "finance"}'
FID = Catalogue.file_id_for("finance/sales.csv")
HR = Catalogue.file_id_for("hr/salaries.csv")


def tool_results(messages, name):
    return [json.loads(m.content) for m in messages if m.role == "tool" and m.tool_name == name]


def margin_script():
    def call_formula(msgs):
        row = tool_results(msgs, "read_rows")[-1]["rows"][0]
        return [
            (
                "call_formula",
                {
                    "name": "enterprise.net_margin",
                    "inputs": {
                        "revenue": {"value": row["revenue_sar"]["value"], "unit": "SAR"},
                        "cost": {"value": row["cost_sar"]["value"], "unit": "SAR"},
                    },
                },
            )
        ]

    def answer(msgs):
        row = tool_results(msgs, "read_rows")[-1]["rows"][0]
        calc = tool_results(msgs, "call_formula")[-1]
        return (
            f"Riyadh revenue in October was 1,200,000 SAR [[src:{row['revenue_sar']['pointer']}]] against cost of "
            f"900,000 SAR [[src:{row['cost_sar']['pointer']}]], so net margin was 25% [[calc:{calc['call_id']}]]."
        )

    return [
        SCOPE_OK,
        [("load_kernel", {"name": "regional_margin"}), ("read_rows", {"file_id": FID, "where": {"region": "Riyadh"}})],
        call_formula,
        answer,
    ]


def test_full_turn_with_kernel_formula_sources_and_audit(deployment):
    h, main, _ = make_harness(deployment, margin_script())
    sara = h.settings.users["sara"]
    r = h.ask(sara, "What was Riyadh's net margin in October?", "c1")
    assert r.removed == [] and not r.declined
    assert "25% [3]" in r.answer and len(r.sources) == 3
    assert r.sources[2]["formula"] == "enterprise.net_margin"
    assert r.suggest_kernel is True
    # the model only ever saw the kernel index for this user, and never the HR file
    system = main.seen[1]["messages"][0].content
    assert "regional_margin" in system and HR not in json.dumps([m.content for m in main.seen[-1]["messages"]])
    ok, n, _ = h.audit.verify()
    assert ok and n == 1
    rec = h.audit.tail(1)[0]["record"]
    assert rec["formula_calls"][0]["output"] == 0.25 and rec["kernels_loaded"][0]["name"] == "regional_margin"


def test_out_of_scope_declined(deployment):
    h, _, _ = make_harness(deployment, ['{"in_scope": false, "reason": "a recipe is not company work"}'])
    r = h.ask(h.settings.users["sara"], "Give me a lasagne recipe", "c1")
    assert r.declined and "outside" in r.answer


def test_permission_leak_attempt_and_invented_figure(deployment):
    script = [SCOPE_OK, [("read_rows", {"file_id": HR})], f"Employee A earns 50000 [[src:{HR}@abc:Sheet1!B2]]."]
    h, _, _ = make_harness(deployment, script)
    r = h.ask(h.settings.users["sara"], "What does employee A earn?", "c1")
    assert json.loads(r.trace[0]["result"]) == {"error": f"no such file {HR!r}"}
    assert "50000" not in r.answer and r.removed[0]["figure"] == "50000"


def test_restricted_data_routes_to_local_model(deployment):
    script = [SCOPE_OK, [("read_rows", {"file_id": HR})], "Employee A's salary is listed in the HR file."]
    h, main, _ = make_harness(deployment, script)
    r = h.ask(h.settings.users["omar"], "Show the salary file", "c1")
    assert r.models[-1] == "orchestrator:local-main"  # after reading restricted data, the cloud model is not used
    assert main.seen[-1]["model"] == "open-model"


def test_round_ceiling_forces_answer(deployment):
    loop = [("list_files", {})]
    h, main, _ = make_harness(deployment, [SCOPE_OK] + [loop] * 6 + ["I could not finish; the data needed is missing."])
    r = h.ask(h.settings.users["sara"], "Loop forever", "c1")
    assert "missing" in r.answer and main.seen[-1]["tools"] == []


def test_workers_return_verified_values_only(deployment):
    def worker_answer(msgs):
        row = tool_results(msgs, "read_rows")[-1]["rows"][0]
        return json.dumps(
            {
                "values": [
                    {
                        "label": "revenue",
                        "value": row["revenue_sar"]["value"],
                        "pointer": row["revenue_sar"]["pointer"],
                    },
                    {"label": "fake", "value": 7, "pointer": "f_x@1:Sheet1!A1"},
                ],
                "missing": [],
            }
        )

    orch = [SCOPE_OK, [("spawn_workers", {"tasks": [{"task": "revenue for Jeddah", "file_ids": [FID]}]})], "Done."]
    workers = [[("read_rows", {"file_id": FID, "where": {"region": "Jeddah"}})], worker_answer]
    h, _, w = make_harness(deployment, orch, workers)
    r = h.ask(h.settings.users["sara"], "Jeddah revenue?", "c1")
    result = json.loads(r.trace[-1]["result"])["results"][0]
    assert [v["label"] for v in result["values"]] == ["revenue"] and result["rejected"][0]["label"] == "fake"
    assert w.seen[0]["model"] == "small-model" and "spawn_workers" not in w.seen[0]["tools"]


def test_user_kernel_and_formula_proposals_need_approval(deployment):
    script = [
        SCOPE_OK,
        [
            (
                "propose_kernel",
                {
                    "name": "riyadh_margin",
                    "purpose": "Riyadh monthly margin",
                    "when_to_use": "monthly review",
                    "steps": ["read Riyadh row", "call enterprise.net_margin"],
                    "examples": [
                        {
                            "formula": "enterprise.net_margin",
                            "inputs": {"revenue": 1200000, "cost": 900000},
                            "expected": 0.25,
                        }
                    ],
                },
            ),
            (
                "propose_formula",
                {
                    "name": "cost_ratio",
                    "quantity": "cost_ratio",
                    "unit": "ratio",
                    "inputs": [{"name": "spend", "unit": "SAR"}, {"name": "budget", "unit": "SAR"}],
                    "expression": "spend / budget",
                    "tests": [{"inputs": {"spend": 50, "budget": 100}, "expected": 0.5}],
                },
            ),
        ],
        "Drafts saved for your approval.",
    ]
    h, _, _ = make_harness(deployment, script)
    sara = h.settings.users["sara"]
    h.ask(sara, "Save this as a kernel and a formula", "c1")
    assert "riyadh_margin" not in [k["name"] for k in h.kernels.index("sara")]
    h.kernels.approve("user", "riyadh_margin", "sara", "sara")
    assert "riyadh_margin" in [k["name"] for k in h.kernels.index("sara")]
    assert "riyadh_margin" not in [k["name"] for k in h.kernels.index("omar")]
    draft = next(iter(h.drafts))
    assert h.approve_formula_draft(sara, draft).qualified == "user.sara.cost_ratio"


def test_api_upload_ask_and_ui(deployment):
    script = [SCOPE_OK, [("catalogue_query", {"text": "budget"})], "Your budget file has one line item."]
    h, _, _ = make_harness(deployment, script)
    c = TestClient(create_app(h))
    assert c.get("/").status_code == 200 and "Upload documents" in c.get("/").text
    assert c.get("/api/me").status_code == 401
    auth = {"Authorization": "Bearer sara-token"}
    up = c.post(
        "/api/files",
        headers=auth,
        files={"file": ("budget.csv", b"item,amount\nsteel,4500\n", "text/csv")},
        data={"data_class": "internal", "share_groups": "finance,hr"},
    )
    assert up.status_code == 200, up.text
    files = c.get("/api/files", headers=auth).json()
    assert any(f["path"] == "uploads/sara/budget.csv" for f in files)
    # shared only with groups the uploader belongs to: omar (hr) cannot see it
    assert not any(
        "budget" in f["path"] for f in c.get("/api/files", headers={"Authorization": "Bearer omar-token"}).json()
    )
    bad = c.post("/api/files", headers=auth, files={"file": ("x.exe", b"MZ", "application/octet-stream")})
    assert bad.status_code == 422
    r = c.post("/api/ask", headers=auth, json={"question": "What is in my budget?"}).json()
    assert r["answer"].startswith("Your budget file") and r["audit_hash"]
    assert c.get("/api/admin/status", headers=auth).status_code == 403
    st = c.get("/api/admin/status", headers={"Authorization": "Bearer omar-token"}).json()
    assert st["audit"]["intact"] and "uploads/sara/x.exe" in st["parse_failures"]
