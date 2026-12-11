"""The Dockerfile keeps its three guarantees (scripts/check_image.py; CI also runs it on the built image)."""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE = (ROOT / "Dockerfile").read_text(encoding="utf-8")


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_image", ROOT / "scripts" / "check_image.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ci = _load()


def test_shipped_dockerfile_passes() -> None:
    assert ci.check_dockerfile(DOCKERFILE) == []


def test_final_stage_user_is_numeric_non_root() -> None:
    final: list[str] = []
    for word, args in ci.instructions(DOCKERFILE):
        final = [] if word == "FROM" else final + [args] * (word == "USER")
    assert final, "the final stage sets no USER"
    uid = final[-1].split(":")[0]
    assert uid.isdigit() and uid != "0"


def test_every_pip_install_requires_hashes() -> None:
    installs = [a for w, a in ci.instructions(DOCKERFILE) if w == "RUN" and "pip install" in a]
    assert len(installs) >= 2
    assert all("--require-hashes" in a for a in installs)


def test_healthcheck_targets_the_real_liveness_route(deployment: Path) -> None:
    (hc,) = [a for w, a in ci.instructions(DOCKERFILE) if w == "HEALTHCHECK"]
    assert ci.LIVENESS_PATH in hc
    # that path is the API's liveness route: registered, unauthenticated, and 200 even when no model is usable
    # (readiness, /api/ready, is 503 then, so probing it would restart a healthy but unconfigured container)
    from kharness.api import create_app
    from tests.conftest import make_harness

    h, _, _ = make_harness(deployment, [])
    app = create_app(h)
    assert ci.LIVENESS_PATH in {getattr(r, "path", None) for r in app.routes}
    c = TestClient(app, raise_server_exceptions=False)
    assert c.get(ci.LIVENESS_PATH).status_code == 200


@pytest.mark.parametrize(
    ("dockerfile", "message"),
    [
        ("FROM x\nUSER 10001\nHEALTHCHECK CMD curl -f http://l/api/health\n", None),
        ("FROM x\nHEALTHCHECK CMD curl -f http://l/api/health\n", "no USER"),
        ("FROM x\nUSER root\nHEALTHCHECK CMD curl http://l/api/health\n", "runs as root"),
        ("FROM x\nUSER 0:0\nHEALTHCHECK CMD curl http://l/api/health\n", "runs as root"),
        ("FROM x\nUSER app\nHEALTHCHECK CMD curl http://l/api/health\n", "not a numeric uid"),
        # a later stage starts as root again even if an earlier one set USER
        ("FROM x AS b\nUSER 10001\nFROM y\nHEALTHCHECK CMD curl http://l/api/health\n", "no USER"),
        (
            "FROM x\nUSER 1\nRUN pip install -r r.txt\nHEALTHCHECK CMD curl http://l/api/health\n",
            "without --require-hashes",
        ),
        (
            "FROM x\nUSER 1\nRUN apt-get update && \\\n  python -m pip install foo\nHEALTHCHECK CMD curl http://l/api/health\n",
            "without --require-hashes",
        ),
        ("FROM x\nUSER 1\nENV PIP_REQUIRE_HASHES=0\nHEALTHCHECK CMD curl http://l/api/health\n", "hash checking off"),
        (
            "FROM x\nUSER 1\nRUN pip install --require-hashes --no-require-hashes -r r\nHEALTHCHECK CMD x /api/health\n",
            "hash checking off",
        ),
        ("FROM x\nUSER 1\nHEALTHCHECK CMD curl http://l/api/ready\n", "expected the liveness route"),
        ("FROM x\nUSER 1\nHEALTHCHECK CMD curl http://l/\n", "expected the liveness route"),
        ("FROM x\nUSER 1\n", "no HEALTHCHECK"),
    ],
)
def test_checker_catches_each_fault(dockerfile: str, message: str | None) -> None:
    problems = ci.check_dockerfile(dockerfile)
    if message is None:
        assert problems == []
    else:
        assert any(message in p for p in problems), problems


def test_image_config_checks() -> None:
    good = {"User": "10001:10001", "Healthcheck": {"Test": ["CMD", "python", "-c", "urlopen('http://x/api/health')"]}}
    assert ci.check_image_config(good) == []
    assert ci.check_image_config({**good, "User": ""})
    assert ci.check_image_config({**good, "User": "0"})
    assert ci.check_image_config({**good, "Healthcheck": None})
    assert ci.check_image_config({**good, "Healthcheck": {"Test": ["CMD", "curl", "http://x/api/ready"]}})


def test_cli_exit_codes(tmp_path: Path) -> None:
    script = ROOT / "scripts" / "check_image.py"
    ok = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, check=False)
    assert ok.returncode == 0, ok.stdout
    bad = tmp_path / "Dockerfile"
    bad.write_text("FROM x\nRUN pip install foo\n")
    r = subprocess.run(
        [sys.executable, str(script), "--dockerfile", str(bad)], capture_output=True, text=True, check=False
    )
    assert r.returncode == 1
    assert r.stdout.count("FAIL:") == 3


@pytest.mark.skipif(shutil.which("docker") is None, reason="needs docker")
def test_built_image_if_present() -> None:
    """When a built image is around (CI's image job, or a local build), inspect its real config."""
    out = subprocess.run(
        ["docker", "image", "inspect", "--format", "{{json .Config}}", "kharness:repro1"],
        capture_output=True,
        text=True,
        check=False,
    )
    if out.returncode != 0:
        pytest.skip("no kharness:repro1 image built here")
    assert ci.check_image_config(json.loads(out.stdout)) == []
