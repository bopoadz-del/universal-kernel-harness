"""Following the README's run steps never writes into the source tree."""

import hashlib
from pathlib import Path

from fastapi.testclient import TestClient

from kharness.api import create_app
from kharness.harness import hash_token, load_config

ROOT = Path(__file__).resolve().parents[1]


def snapshot() -> dict[str, str]:
    out = {}
    for folder in ("example", "deploy"):
        for p in sorted((ROOT / folder).rglob("*")):
            if p.is_file():
                out[str(p.relative_to(ROOT))] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def test_serving_the_shipped_config_leaves_the_tree_untouched(tmp_path, monkeypatch):
    before = snapshot()
    monkeypatch.delenv("KHARNESS_STATE_DIR", raising=False)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("KHARNESS_ADMIN_TOKEN_SHA256", hash_token("t"))
    h = load_config(ROOT / "deploy" / "harness.json")
    assert h.state_dir == tmp_path / "xdg" / "kharness" / "enterprise"
    c = TestClient(create_app(h))
    up = c.post(
        "/api/files",
        headers={"Authorization": "Bearer t"},
        files={"file": ("budget.csv", b"item,amount\nsteel,4500\n", "text/csv")},
        data={"share_groups": "finance"},
    )
    assert up.status_code == 200, up.text
    h.save_state()
    h.audit.append("answer", {"user": "admin"})
    assert snapshot() == before
    assert (h.state_dir / "uploads" / "admin" / "budget.csv").exists()
    assert "uploads/admin/budget.csv" in (h.state_dir / "permissions.json").read_text()
    # a restart finds the upload again through the saved permissions overlay
    h2 = load_config(ROOT / "deploy" / "harness.json")
    assert any(e.path == "uploads/admin/budget.csv" for e in h2.catalogue.entries.values())
    assert snapshot() == before
