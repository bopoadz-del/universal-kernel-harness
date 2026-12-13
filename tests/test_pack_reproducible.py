"""The BOQ workbook is reproducible (fixed document properties and entry times) and its owners are configured users."""

import io
import json
import zipfile
from pathlib import Path

import openpyxl
import pytest

from kharness import cli
from kharness.config import ConfigError
from kharness.harness import hash_token, load_config, unknown_owners

from .test_example_provenance import _pack_script

ROOT = Path(__file__).resolve().parents[1]
WORKBOOK = ROOT / "example" / "data" / "files" / "boq" / "boq.xlsx"
CONFIGS = [ROOT / "example" / "harness.json", ROOT / "deploy" / "harness.json"]


def _core(raw: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        return z.read("docProps/core.xml").decode()


def _resaved(tmp_path: Path) -> bytes:
    """The committed workbook saved again by openpyxl: a new modified time, tool name and entry times."""
    wb = openpyxl.load_workbook(WORKBOOK)
    path = tmp_path / "resaved.xlsx"
    wb.save(path)
    return path.read_bytes()


def test_the_committed_workbook_has_one_fixed_epoch_and_no_tool_name():
    raw = WORKBOOK.read_bytes()
    pack = _pack_script()
    core = _core(raw)
    assert f'<dcterms:created xsi:type="dcterms:W3CDTF">{pack.EPOCH}</dcterms:created>' in core
    assert f'<dcterms:modified xsi:type="dcterms:W3CDTF">{pack.EPOCH}</dcterms:modified>' in core
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        assert {tuple(i.date_time) for i in z.infolist()} == {pack.ZIP_TIME}
        assert z.read("docProps/app.xml") == pack.APP_XML
        assert b"<a:font script=" not in z.read("xl/theme/theme1.xml")
    assert pack.workbook_is_normalised(raw)


def test_normalising_any_save_of_the_same_cells_gives_the_committed_parts(tmp_path):
    pack = _pack_script()
    committed = pack.workbook_parts(WORKBOOK.read_bytes())
    resaved = _resaved(tmp_path)
    assert not pack.workbook_is_normalised(resaved)  # openpyxl wrote today's time and its own name
    assert pack.EPOCH not in _core(resaved).split("modified")[1]
    for raw in (WORKBOOK.read_bytes(), resaved):
        out = pack.normalised_workbook(raw)
        assert pack.workbook_is_normalised(out)
        assert pack.normalised_workbook(out) == out  # a second pass changes nothing
        parts = pack.workbook_parts(out)
        assert [p for p in parts if p[0].startswith("docProps/")] == [
            p for p in committed if p[0].startswith("docProps/")
        ]
        assert {p[1] for p in parts} == {pack.ZIP_TIME}


def test_a_changed_modified_time_fails_the_pack_check(tmp_path):
    pack = _pack_script()
    raw = WORKBOOK.read_bytes()
    src = zipfile.ZipFile(io.BytesIO(raw))
    out = io.BytesIO()
    with src, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for info in src.infolist():
            content = src.read(info.filename)
            if info.filename == "docProps/core.xml":
                content = content.replace(
                    b'<dcterms:modified xsi:type="dcterms:W3CDTF">2000',
                    b'<dcterms:modified xsi:type="dcterms:W3CDTF">2026',
                )
            z.writestr(info, content)
    assert not pack.workbook_is_normalised(out.getvalue())


@pytest.mark.parametrize("config", CONFIGS, ids=lambda p: p.parent.name)
def test_every_owner_of_the_shipped_files_is_a_user_of_each_config(config):
    cfg = json.loads(config.read_text())
    data_dir = (config.parent / cfg["data_dir"]).resolve()
    owners = {r["owner"] for r in json.loads((data_dir / "permissions.json").read_text()).values()}
    assert owners and owners <= {u["id"] for u in cfg["users"]}
    assert unknown_owners(data_dir, {u["id"] for u in cfg["users"]}) == []


def _config_with_user(tmp_path: Path, user_id: str) -> Path:
    cfg = json.loads(CONFIGS[0].read_text())
    cfg["data_dir"] = str(ROOT / "example" / "data")
    cfg["state_dir"] = str(tmp_path / "state")
    cfg["users"][0]["id"] = user_id
    path = tmp_path / "harness.json"
    path.write_text(json.dumps(cfg))
    return path


@pytest.mark.parametrize("user_id", ["someone-else", "auditor"])
def test_check_config_and_boot_refuse_an_owner_that_is_not_a_user(tmp_path, monkeypatch, capsys, user_id):
    monkeypatch.setenv("KHARNESS_ADMIN_TOKEN_SHA256", hash_token("t"))
    path = _config_with_user(tmp_path, user_id)
    with pytest.raises(SystemExit) as e:
        cli.main(["check-config", "--config", str(path)])
    out = capsys.readouterr().out
    assert e.value.code == 2 and "owners that are not users" in out and "'admin'" in out
    with pytest.raises(ConfigError, match="owners that are not users"):
        load_config(path)


def test_unknown_owners_lists_only_the_missing_ones(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    rules = {
        "a/*": {"owner": "ann", "readers": ["*"], "data_class": "internal"},
        "b/*": {"owner": "bob", "readers": ["*"], "data_class": "internal"},
    }
    (data / "permissions.json").write_text(json.dumps(rules))
    assert unknown_owners(data, {"ann"}) == ["bob"]
    assert unknown_owners(data, {"ann", "bob"}) == []
    assert unknown_owners(tmp_path / "none", {"ann"}) == []
