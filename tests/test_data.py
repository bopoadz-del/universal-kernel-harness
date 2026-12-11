import pytest

from kharness.catalogue import Catalogue, PermissionsManifest
from kharness.exitchecks import check_answer
from kharness.formulas import FormulaRegistry
from kharness.sandbox import Sandbox, SandboxError


def test_ingest_permissions_and_failures(deployment):
    m = PermissionsManifest.from_file(deployment / "permissions.json")
    (deployment / "files" / "finance" / "image.png").write_bytes(b"x")
    (deployment / "files" / "orphan.txt").write_text("no permissions")
    c = Catalogue(deployment / "files", m)
    c.ingest_all()
    assert len(c.entries) == 3
    assert "unsupported" in c.failures["finance/image.png"]
    # deny by default: a file no rule covers is catalogued for admins only, at the strictest data class
    assert c.unmatched == {"orphan.txt"}
    orphan = c.entries[c.file_id_for("orphan.txt")]
    assert orphan.data_class == "restricted"
    assert not c.can_read(orphan.file_id, "sara", {"finance", "hr"})
    assert c.can_read(orphan.file_id, "omar", set(), admin=True)
    sales = next(e for e in c.entries.values() if e.path.endswith("sales.csv"))
    assert sales.date_range is None or sales.date_range
    assert sales.sheets[0]["columns"] == ["region", "month", "revenue_sar", "cost_sar"]
    assert c.permitted("sara", {"finance"}) == {sales.file_id}


def test_xlsx_and_text_pointers(tmp_path):
    import openpyxl

    root = tmp_path / "files"
    root.mkdir()
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Budget"
    ws.append(["item", "amount"])
    ws.append(["steel", 4500])
    wb.save(root / "b.xlsx")
    (root / "memo.md").write_text("First para.\n\nThe retention is 5 percent.")
    c = Catalogue(root, PermissionsManifest({"*": {"owner": "a", "readers": ["*"]}}))
    c.ingest_all()
    sb = Sandbox(c, "a", set())
    fid = c.file_id_for("b.xlsx")
    rows = sb.read_rows(fid, where={"item": "steel"})
    assert rows["rows"][0]["amount"]["value"] == 4500
    assert rows["rows"][0]["amount"]["pointer"].endswith(":Budget!B2")
    span = sb.read_span(c.file_id_for("memo.md"), 2, 1)
    assert "5 percent" in span["paragraphs"][0]["text"]


def test_sandbox_hides_unpermitted_files(deployment):
    c = Catalogue(deployment / "files", PermissionsManifest.from_file(deployment / "permissions.json"))
    c.ingest_all()
    sb = Sandbox(c, "sara", {"finance"})
    hr = c.file_id_for("hr/salaries.csv")
    with pytest.raises(SandboxError, match="no such file"):
        sb.read_rows(hr)
    assert all(h["file_id"] != hr for h in sb.catalogue_query("salary"))
    assert sb.grep("^50000$") == []


def test_exit_checks(deployment):
    c = Catalogue(deployment / "files", PermissionsManifest.from_file(deployment / "permissions.json"))
    c.ingest_all()
    sb = Sandbox(c, "sara", {"finance"})
    fid = c.file_id_for("finance/sales.csv")
    rows = sb.read_rows(fid, where={"region": "Riyadh"})
    ptr = rows["rows"][0]["revenue_sar"]["pointer"]
    reg = FormulaRegistry()
    ans = (
        f"Riyadh revenue was 1,200,000 SAR [[src:{ptr}]]. Jeddah was 800,000 SAR. "
        f"Cost was 999 [[src:{rows['rows'][0]['cost_sar']['pointer']}]]. Made up 5 [[src:{fid}@deadbeef:Sheet1!Z9]]."
    )
    out = check_answer(ans, "What was revenue in 2026-10?", sb.evidence, reg, set(), c, "sara", {"finance"})
    assert "1,200,000 SAR [1]" in out.text
    assert [r["figure"] for r in out.removed] == ["800,000", "999", "5"]
    assert out.sources[0]["path"] == "finance/sales.csv"
    assert not out.passed


def test_exit_checks_calc_and_percent(deployment):
    c = Catalogue(deployment / "files", PermissionsManifest.from_file(deployment / "permissions.json"))
    c.ingest_all()
    reg = FormulaRegistry()
    from tests.conftest import FORMULAS

    reg.load(FORMULAS)
    rec = reg.call(
        "enterprise.net_margin",
        {"revenue": {"value": 1200000, "unit": "SAR"}, "cost": {"value": 900000, "unit": "SAR"}},
        "sara",
    )
    sb = Sandbox(c, "sara", {"finance"})
    out = check_answer(
        f"Margin was 25% [[calc:{rec.id}]] and also 0.25 [[calc:{rec.id}]], not 30% [[calc:calc_fake]].",
        "",
        sb.evidence,
        reg,
        {rec.id},
        c,
        "sara",
        {"finance"},
    )
    assert out.text.startswith("Margin was 25% [1] and also 0.25 [1]")
    assert out.removed == [{"figure": "30%", "reason": "source not verified"}]
