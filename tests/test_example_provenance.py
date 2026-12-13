"""The shipped example is the anonymised BOQ pack: every seed formula and kernel says where it comes from, its worked
examples are the document's own recorded figures and reproduce through the harness, the generated files are current,
and the document's internal disagreements are flagged as findings, never corrected."""

import functools
import importlib.util
import json
import math
import shutil
import sys
from pathlib import Path

import openpyxl
from fastapi.testclient import TestClient

from kharness.api import create_app
from kharness.catalogue import Catalogue
from kharness.sandbox import Sandbox

from .conftest import make_harness

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "example" / "data"
WORKBOOK = EXAMPLE / "files" / "boq" / "boq.xlsx"
REAL = "real bill of quantities supplied by the owner, anonymised"


@functools.cache
def _pack_script():
    spec = importlib.util.spec_from_file_location("boq_pack", ROOT / "scripts" / "boq_pack.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["boq_pack"] = mod  # a dataclass resolves its module while the module loads
    spec.loader.exec_module(mod)
    return mod


def _example_copy(tmp_path: Path) -> Path:
    data = tmp_path / "data"
    shutil.copytree(EXAMPLE, data)
    return data


def _recorded_figures() -> set[float]:
    """Every number the derived workbook records."""
    wb = openpyxl.load_workbook(WORKBOOK, read_only=True)
    out = set()
    for ws in wb.worksheets:
        for row in ws.iter_rows(values_only=True):
            for v in row:
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    out.add(float(v))
                elif isinstance(v, str) and v.replace(",", "").replace(".", "", 1).isdigit():
                    out.add(float(v.replace(",", "")))
    wb.close()
    return out


def test_every_shipped_formula_and_kernel_states_its_source():
    formulas = json.loads((EXAMPLE / "formulas.json").read_text())
    kernels = [json.loads(p.read_text()) for p in sorted((EXAMPLE / "kernels").rglob("*.json"))]
    assert {f["name"] for f in formulas} == {"line_amount", "add_amount", "share_of_total"}
    assert {k["name"] for k in kernels} == {
        "boq_line_amount",
        "boq_bill_total",
        "boq_grand_total",
        "boq_share_of_total",
    }
    for item in [*formulas, *kernels]:
        assert isinstance(item.get("source"), str) and item["source"].strip(), item.get("name")
        assert REAL in item["source"].lower(), item["name"]
        assert len(item["source"]) <= 500, item["name"]  # the schema's limit for a source
    source = (EXAMPLE / "SOURCE.md").read_text()
    assert REAL in source.lower() and "synthetic" not in source.lower()
    assert sorted(p.name for p in (EXAMPLE / "files").rglob("*") if p.is_file()) == ["boq.xlsx"]
    assert WORKBOOK.stat().st_size < 1_000_000  # the whole bill, kept to a size fit for a repository


def test_the_generated_files_are_current():
    """Kernels' examples, formula tests, questions and findings are what scripts/boq_pack.py derives today."""
    assert _pack_script().main(["--check"]) == 0


def test_worked_examples_are_recorded_figures_and_reproduce_through_the_harness(tmp_path):
    recorded = _recorded_figures()
    h, _, _ = make_harness(_example_copy(tmp_path), [])
    shipped = {json.loads(p.read_text())["name"] for p in (EXAMPLE / "kernels").rglob("*.json")}
    approved = {k.name for k in h.kernels.all() if k.approved}
    assert shipped <= approved, "every seed kernel's worked examples reproduce on boot"
    for k in h.kernels.all():
        if k.name not in shipped:
            continue
        assert not h.kernels.verify_examples(k), k.name
        if k.name == "boq_share_of_total":  # the document records no shares: amount and total are its figures
            for e in k.examples:
                assert {e.inputs["amount"], e.inputs["total"]} <= recorded
            continue
        # every chain ends at a figure the document records; line examples are each a recorded amount
        ends = [e.expected for e in k.examples] if k.name == "boq_line_amount" else [k.examples[-1].expected]
        assert all(x in recorded for x in ends), k.name
    for f in json.loads((EXAMPLE / "formulas.json").read_text()):
        if f["name"] != "share_of_total":
            assert all(t["expected"] in recorded for t in f["tests"]), f["name"]


def test_question_set_expects_the_documents_own_figures():
    recorded = _recorded_figures()
    qs = json.loads((ROOT / "example" / "questions.json").read_text())["questions"]
    for q in qs:
        for fig in q["expect"].get("figures", []):
            if fig.endswith("%"):
                continue  # a share: the division of two recorded figures
            value = float(fig.replace(",", ""))
            assert any(math.isclose(value, r, abs_tol=0.005) for r in recorded), (q["id"], fig)


def test_the_catalogue_reads_the_pack_with_pointers(tmp_path):
    h, _, _ = make_harness(_example_copy(tmp_path), [])
    fid = Catalogue.file_id_for("boq/boq.xlsx")
    sb = Sandbox(h.catalogue, "sara", {"finance"})
    assert fid in sb.permitted, "the finance group reads the pack"
    line = json.loads((EXAMPLE / "kernels" / "enterprise" / "boq_line_amount.json").read_text())["examples"][0]
    rows = sb.read_rows(fid, sheet="Items", where={"amount_aed": line["expected"]})["rows"]
    assert rows, "the first line example is a row of the Items sheet"
    row = rows[0]
    assert (
        float(row["qty"]["value"]) == line["inputs"]["qty"]
        and float(row["rate_aed"]["value"]) == line["inputs"]["rate"]
    )
    assert ":Items!J" in row["amount_aed"]["pointer"]
    totals = sb.read_rows(fid, sheet="Totals")["rows"]
    assert len(totals) == 5 and all(":Totals!B" in r["amount_aed"]["pointer"] for r in totals)


def test_findings_flag_the_documents_disagreements_without_correcting_them():
    mod = _pack_script()
    reg = mod.load_registry()
    result = mod.reconcile(mod.load_pack(), reg)
    assert result == json.loads((EXAMPLE / "findings.json").read_text())
    assert result["counts"]["lines"] == 2225 and result["counts"]["priced_lines_checked"] > 0
    assert result["findings"], "a real bill has at least one disagreement between its own figures"
    for f in result["findings"]:
        assert f["cells"] and f["recorded"] != f["computed"]
    # the data is never corrected: the workbook still holds the recorded figure each finding cites
    wb = openpyxl.load_workbook(WORKBOOK, read_only=True)
    for f in result["findings"]:
        sheet, cell = f["cells"][-1].split("!")
        assert wb[sheet][cell].value == f["recorded"]
    wb.close()


def test_a_line_that_disagrees_with_qty_times_rate_is_flagged(tmp_path):
    mod = _pack_script()
    reg = mod.load_registry()
    book = tmp_path / "boq.xlsx"
    wb = openpyxl.load_workbook(WORKBOOK)
    ws = wb["Items"]
    target = None
    for r in range(2, ws.max_row + 1):
        qty, rate, amount = (ws.cell(r, c).value for c in (8, 9, 10))
        if all(isinstance(v, (int, float)) for v in (rate, amount)) and qty is not None and amount:
            target = r
            break
    assert target is not None
    ws.cell(target, 10).value = ws.cell(target, 10).value + 1
    wb.save(book)
    found = mod.reconcile(mod.load_pack(book), reg)["findings"]
    assert any(f["check"] == "line amount = qty x rate" and f"Items!J{target}" in f["cells"] for f in found)
    assert any(f["check"] == "page total = sum of its line amounts" for f in found)


def test_source_is_shown_and_survives_a_restart(tmp_path):
    data = _example_copy(tmp_path)
    shipped = {f["name"]: f["source"] for f in json.loads((data / "formulas.json").read_text())}
    kernel_src = {
        k["name"]: k["source"] for k in (json.loads(p.read_text()) for p in (data / "kernels").rglob("*.json"))
    }
    for _ in range(2):  # the first start seeds and saves the state; the second loads it back
        h, _, _ = make_harness(data, [])
        assert {
            _short(f["name"]): f["source"] for f in h.registry.index("sara") if _short(f["name"]) in shipped
        } == shipped
        assert {k["name"]: k["source"] for k in h.kernels.index("sara") if k["name"] in kernel_src} == kernel_src
        for k in h.kernels.all():
            if k.name in kernel_src:
                assert k.status == "approved", "a kernel's approval survives the source field"
        h.save_state()
        saved = json.loads((h.state_dir / "formulas.json").read_text())["items"]
        assert {f["name"]: f["source"] for f in saved if f["name"] in shipped} == shipped
    client = TestClient(create_app(h))
    auth = {"Authorization": "Bearer sara-token"}
    api_formulas = client.get("/api/formulas", headers=auth).json()
    api_kernels = client.get("/api/kernels", headers=auth).json()
    assert shipped.items() <= {_short(f["name"]): f["source"] for f in _items(api_formulas)}.items()
    assert kernel_src.items() <= {k["name"]: k["source"] for k in _items(api_kernels)}.items()


def _short(name: str) -> str:
    return name.rsplit(".", 1)[-1]


def _items(payload):
    if isinstance(payload, list):
        return payload
    for value in payload.values():
        if isinstance(value, list) and value and isinstance(value[0], dict) and "name" in value[0]:
            return value
    raise AssertionError(f"no item list in {payload!r}")
