"""The shipped example says where its data comes from: every seed formula and kernel carries a `source`, the harness
shows it in its indexes and API, and it survives a save and a restart."""

import json
import shutil
from pathlib import Path

from fastapi.testclient import TestClient

from kharness.api import create_app

from .conftest import make_harness

EXAMPLE = Path(__file__).resolve().parents[1] / "example" / "data"


def _example_copy(tmp_path: Path) -> Path:
    data = tmp_path / "data"
    shutil.copytree(EXAMPLE, data)
    return data


def test_every_shipped_formula_and_kernel_states_its_source():
    formulas = json.loads((EXAMPLE / "formulas.json").read_text())
    kernels = [json.loads(p.read_text()) for p in sorted((EXAMPLE / "kernels").rglob("*.json"))]
    assert formulas and kernels
    for item in [*formulas, *kernels]:
        assert isinstance(item.get("source"), str) and item["source"].strip(), item.get("name")
        assert "synthetic" in item["source"].lower(), item["name"]  # the demo says plainly that it is not real data
    assert "synthetic test data" in (EXAMPLE / "SOURCE.md").read_text().lower()
    # the demo is synthetic only because no official source could be fetched: SOURCE.md records each attempt
    source = (EXAMPLE / "SOURCE.md").read_text()
    for host in ("www.census.gov", "www.ons.gov.uk", "www.abs.gov.au", "ec.europa.eu/eurostat", "catalog.data.gov"):
        assert host in source, host
    assert "refused" in source and "2026-12-11" in source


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
