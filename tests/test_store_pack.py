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


def test_the_image_build_runs_the_gate_as_the_user_the_server_runs_as():
    lines = [x for x in (PACK / "Dockerfile").read_text().splitlines() if not x.startswith("#")]
    text = "\n".join(lines)
    home = re.search(r"KHARNESS_HOME=(\S+)", text).group(1)
    user = re.search(r"^USER (\S+)$", text, re.M).group(1)
    assert f"RUN mkdir -p {home} && chown {user} {home}" in lines and f"VOLUME {home}" in lines
    gate = lines.index("RUN python scripts/release_gate.py")
    assert lines.index(f"USER {user}") < gate < lines.index('ENTRYPOINT ["sh", "/app/scripts/entrypoint.sh"]')


def test_code_taken_out_of_the_source_is_not_in_the_next_pack(tmp_path):
    left_over = ROOT / "build" / "lib" / "kharness" / "taken_out.py"
    there = left_over.parent.exists()
    left_over.parent.mkdir(parents=True, exist_ok=True)
    left_over.write_text("")
    try:
        script = [sys.executable, str(ROOT / "scripts" / "build_store_pack.py"), "--out", str(tmp_path)]
        subprocess.run(script, check=True)
    finally:
        left_over.unlink()
        if not there:
            left_over.parent.rmdir()
            left_over.parent.parent.rmdir()
    [wheel] = (tmp_path / "kernel_harness").glob("*.whl")
    assert "kharness/api.py" in (names := zipfile.ZipFile(wheel).namelist()) and "kharness/taken_out.py" not in names


# ---------- the first start ----------
def run_script(name, home, **env):
    """One of the pack's scripts, with this environment's own `kharness` on the path."""
    path = f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}"
    keep = {"PATH": path, "HOME": str(home), "PYTHONPATH": str(ROOT)}
    command = ["sh" if name.endswith(".sh") else sys.executable, str(PACK / "scripts" / name)]
    return subprocess.run(command, env=keep | env, capture_output=True, text=True, check=False, timeout=60)


def stand_in(tmp_path, script):
    """A folder for the path whose `kharness` is `script`."""
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "kharness").write_text(f"#!/bin/sh\n{script}\n")
    (tmp_path / "bin" / "kharness").chmod(0o755)
    return f"{tmp_path / 'bin'}:{Path(sys.executable).parent}:/usr/bin:/bin"


def test_the_release_gate_passes(tmp_path):
    done = run_script("release_gate.py", tmp_path)
    assert done.returncode == 0, done.stdout + done.stderr
    assert done.stdout.count("ok: first start") == done.stdout.count("ok: second start") == 6
    assert done.stdout.count("ok: calculators:") == 4 and "FAILED" not in done.stdout
    assert (done.stdout.count("ok: inputs:"), done.stdout.count("ok: practice:")) == (3, 3)


SHIPS_A_FILE = """[ "$1" = init ] || exec "$REAL" "$@"
"$REAL" "$@" || exit
for folder; do :; done
echo "a,b" > "$folder/data/files/left.csv\""""


@pytest.mark.parametrize(
    ("script", "message"),
    [("exit 3", "stopped with code"), (SHIPS_A_FILE, "FAILED: first start: no files are shipped")],
)
def test_the_release_gate_stops_the_build(tmp_path, script, message):
    real = str(Path(sys.executable).parent / "kharness")
    done = run_script("release_gate.py", tmp_path, PATH=stand_in(tmp_path, script), REAL=real)
    assert done.returncode == 1 and message in done.stdout + done.stderr


FIRST = {"COMPANY_NAME": "-First & 'Co' $HOME", "KHARNESS_ADMIN_TOKEN_SHA256": hash_token("t"), "PORT": "81"}
LOCAL = {"LOCAL_MODEL": "m:7b", "LOCAL_MODEL_URL": "http://10.0.0.5:1/v1"}
# writes down how it was called, a line for each argument, and makes the folder `init` is given last
WRITES_DOWN = """printf '%s\n' "$@" -- >> "$CALLS"
[ "$1" != init ] || for folder; do :; done
[ "$1" != init ] || { mkdir "$folder"; echo "{}" > "$folder/harness.json"; }"""


@pytest.mark.parametrize("local", [{}, LOCAL])
def test_the_first_start_makes_the_company_and_every_start_serves_it(tmp_path, local):
    home, calls = tmp_path / "home", tmp_path / "calls"
    home.mkdir()
    (home / ".new-company").mkdir()  # left by a first start that was cut short
    (home / ".new-company" / "half").touch()
    env = {"KHARNESS_HOME": str(home), "CALLS": str(calls), "PATH": stand_in(tmp_path, WRITES_DOWN)}
    assert run_script("entrypoint.sh", tmp_path, **env, **FIRST, **local).returncode == 0
    assert run_script("entrypoint.sh", tmp_path, **env, PORT="82").returncode == 0
    made, served, again = [c.strip().split("\n") for c in calls.read_text().split("--\n") if c.strip()]
    name = "--name=" + FIRST["COMPANY_NAME"]
    model = [f"--local-model={LOCAL['LOCAL_MODEL']}", f"--local-url={LOCAL['LOCAL_MODEL_URL']}"] if local else []
    assert made == ["init", name, "--admin-token-env=KHARNESS_ADMIN_TOKEN_SHA256", *model, f"{home}/.new-company"]
    serve = ["serve", "--config", f"{home}/company/harness.json", "--host", "0.0.0.0", "--port"]
    assert (served, again) == ([*serve, "81"], [*serve, "82"]) and [p.name for p in home.iterdir()] == ["company"]
    assert [p.name for p in (home / "company").iterdir()] == ["harness.json"]


def test_a_company_folder_with_no_config_is_never_built_into(tmp_path):
    home = tmp_path / "home"
    (home / "company").mkdir(parents=True)
    (home / "company" / "kept.txt").touch()
    env = {"KHARNESS_HOME": str(home), "CALLS": str(tmp_path / "calls"), "PATH": stand_in(tmp_path, WRITES_DOWN)}
    done = run_script("entrypoint.sh", tmp_path, **env, **FIRST)
    assert done.returncode != 0 and "company" in done.stderr
    assert [p.name for p in (home / "company").iterdir()] == ["kept.txt"]


@pytest.mark.parametrize("missing", [*sorted(FIRST), *sorted(LOCAL)])
def test_a_first_start_says_what_is_missing_and_makes_nothing(tmp_path, missing):
    env = {k: v for k, v in (FIRST | LOCAL).items() if k != missing}
    home = tmp_path / "home"
    home.mkdir()
    done = run_script("entrypoint.sh", tmp_path, KHARNESS_HOME=str(home), **env)
    assert done.returncode != 0 and missing in done.stderr
    assert not list(home.iterdir()) or missing == "PORT"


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
