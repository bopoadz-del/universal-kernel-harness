"""The Store pack: what is in it, and that a customer's first start works."""

import hashlib
import json
import os
import re
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from kharness import __version__
from kharness.company import start_company
from kharness.config import ConfigError, read_config
from kharness.harness import hash_token, load_config

from .test_cli import ROOT, run_cli

PACK = ROOT / "store" / "kernel_harness"


@pytest.fixture(scope="module")
def pack(tmp_path_factory):
    out = tmp_path_factory.mktemp("store")
    subprocess.run([sys.executable, str(ROOT / "scripts" / "build_store_pack.py"), "--out", str(out)], check=True)
    return out / "kernel_harness"


def test_the_pack_holds_all_its_image_is_built_from(pack):
    manifest = json.loads((pack / "manifest.json").read_text())
    assert (manifest["schema"], manifest["type"], manifest["id"]) == ("store_pack.v1", "pack", pack.name)
    assert manifest["version"] == __version__
    for part in ("entrypoint", "release_gate", "dockerfile"):
        assert (pack / manifest[part]).is_file(), part
    [wheel] = pack.glob("*.whl")
    name, digest = re.fullmatch(
        r"kharness @ file:///build/(\S+) --hash=sha256:(\w+)\n", (pack / "wheel.lock").read_text()
    ).groups()
    assert name == wheel.name and digest == hashlib.sha256(wheel.read_bytes()).hexdigest()
    assert (pack / "requirements.lock").read_bytes() == (ROOT / "requirements.lock").read_bytes()
    copied = re.findall(r"^COPY (.+) \S+$", (pack / "Dockerfile").read_text(), re.M)
    assert all(list(pack.glob(source)) for line in copied for source in line.split())


def test_no_companys_data_is_in_the_pack(pack):
    [wheel] = pack.glob("*.whl")
    inside = {n.split("/")[0] for n in zipfile.ZipFile(wheel).namelist()}
    assert inside == {"kharness", f"kharness-{__version__}.dist-info"}
    assert {p.name for p in pack.iterdir()} == {
        "Dockerfile", "LICENSE", "README.md", "manifest.json", "requirements.lock", "scripts", "wheel.lock", wheel.name,
    }  # fmt: skip


def test_a_pack_is_never_written_over(pack):
    again = [sys.executable, str(ROOT / "scripts" / "build_store_pack.py"), "--out", str(pack.parent)]
    done = subprocess.run(again, capture_output=True, text=True, check=False)
    assert done.returncode == 1 and "already exists" in done.stderr


def test_both_images_stand_on_the_same_base():
    base = re.compile(r"python:[\w.-]+@sha256:\w+")
    assert base.findall((PACK / "Dockerfile").read_text()) == base.findall((ROOT / "Dockerfile").read_text())


def test_the_readme_names_every_variable_the_pack_reads():
    script = (PACK / "scripts" / "entrypoint.sh").read_text()
    keys = {p.api_key_env for p in read_template().providers}
    read = set(re.findall(r"\$\{?([A-Z][A-Z0-9_]+)", script)) | keys
    listed = set(re.findall(r"`([A-Z][A-Z0-9_]+)`", (PACK / "README.md").read_text()))
    assert read == listed


def read_template():
    from kharness.company import TEMPLATE
    from kharness.config import parse_config

    users = [{"id": "a", "admin": True, "token_sha256": "0" * 64}]
    return parse_config(
        json.loads(TEMPLATE.read_text()) | {"enterprise_name": "x", "scope": "x", "data_dir": "d", "users": users}
    )


# ---------- the first start ----------
def run_script(name, home, **env):
    """One of the pack's scripts, with this environment's own `kharness` on the path."""
    path = f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}"
    keep = {"PATH": path, "HOME": str(home), "PYTHONPATH": str(ROOT)}
    command = ["sh" if name.endswith(".sh") else sys.executable, str(PACK / "scripts" / name)]
    return subprocess.run(command, env=keep | env, capture_output=True, text=True, check=False, timeout=60)


def test_the_release_gate_passes(tmp_path):
    done = run_script("release_gate.py", tmp_path)
    assert done.returncode == 0, done.stdout + done.stderr
    assert done.stdout.count("ok: first start") == done.stdout.count("ok: second start") == 6


def test_the_release_gate_stops_the_build_when_the_server_cannot_start(tmp_path):
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "kharness").write_text("#!/bin/sh\nexit 3\n")
    (tmp_path / "bin" / "kharness").chmod(0o755)
    done = run_script("release_gate.py", tmp_path, PATH=f"{tmp_path / 'bin'}:/usr/bin:/bin")
    assert done.returncode == 1 and "stopped with code" in done.stderr


@pytest.mark.parametrize("missing", ["COMPANY_NAME", "KHARNESS_ADMIN_TOKEN_SHA256"])
def test_a_first_start_says_what_is_missing_and_makes_nothing(tmp_path, missing):
    env = {"COMPANY_NAME": "Fresh", "KHARNESS_ADMIN_TOKEN_SHA256": hash_token("t"), "KHARNESS_HOME": str(tmp_path)}
    done = run_script("entrypoint.sh", tmp_path, PORT="1", **{k: v for k, v in env.items() if k != missing})
    assert done.returncode != 0 and missing in done.stderr and not list(tmp_path.iterdir())


@pytest.mark.parametrize("token", ["one", "another"])
def test_the_admins_token_can_come_from_the_environment(tmp_path, monkeypatch, token):
    monkeypatch.delenv("KHARNESS_STATE_DIR")
    monkeypatch.setenv("ADMIN_HASH", hash_token(token))
    path, made = start_company(tmp_path / "co", "Fresh", token_env="ADMIN_HASH")
    assert made is None and load_config(path).authenticate(token).id == "admin"
    assert hash_token(token) not in path.read_text() and read_config(path).users[0].token_sha256_env == "ADMIN_HASH"
    done = run_cli("init", str(tmp_path / "b"), "--name", "Fresh", "--admin-token-env", "ADMIN_HASH")
    assert done.returncode == 0 and "shown only now" not in done.stdout


def test_a_bad_variable_name_is_refused(tmp_path):
    with pytest.raises(ConfigError, match="token_sha256_env"):
        start_company(tmp_path / "co", "Fresh", token_env="not a name")
    assert not (tmp_path / "co").exists()
