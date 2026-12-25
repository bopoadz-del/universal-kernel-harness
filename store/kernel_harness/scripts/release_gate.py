"""The image's release gate: start an empty company the way a customer does, and use it. A failure stops the build."""

import hashlib
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from typing import Any

ENTRYPOINT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "entrypoint.sh")
TOKEN = secrets.token_urlsafe(24)  # this run's own, so no other server can answer for this one


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


BASE = f"http://127.0.0.1:{free_port()}"


def get(path: str, token: str | None = None) -> tuple[int, str]:
    request = urllib.request.Request(BASE + path, headers={"Authorization": f"Bearer {token}"} if token else {})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()


def post(path: str, token: str, **fields: str) -> tuple[int, str]:
    """A form upload: every field but `publish` is a file of that name."""
    mark, parts = secrets.token_hex(16), []
    for name, value in fields.items():
        file = "" if name == "publish" else f'; filename="{name}.json"'
        field = "publish" if name == "publish" else "files"
        parts.append(f'--{mark}\r\nContent-Disposition: form-data; name="{field}"{file}\r\n\r\n{value}\r\n')
    headers = {"Authorization": f"Bearer {token}", "Content-Type": f"multipart/form-data; boundary={mark}"}
    request = urllib.request.Request(BASE + path, data=("".join(parts) + f"--{mark}--\r\n").encode(), headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()


# a calculator of the gate's own: the image must run a company's function in its child process, from a locked file
CALCULATOR = (
    "def total(a, b):\n    return {'sum': a + b, 'difference': a - b}\n\n\n"
    "def tally(mode, items):\n    values = [i['n'] for i in items]\n"
    "    return {'tally': sum(values) if mode == 'add' else max(values)}\n"
)
# a calculator takes a choice and a list; a kernel of practice holds steps and no example
TALLY: dict[str, Any] = {
    "name": "tally",
    "quantity": "tally",
    "unit": "n",
    "inputs": [
        {"name": "mode", "choices": ["add", "top"]},
        {"name": "items", "list_of": [{"name": "n", "unit": "n", "min": 0}]},
    ],
    "calculator": {"file": "calculators/gate.py", "function": "tally", "result": "tally"},
    "tests": [{"inputs": {"mode": "add", "items": [{"n": 2}, {"n": 5}]}, "expected": 7}],
}
PRACTICE: dict[str, Any] = {
    "name": "gate_practice",
    "layer": "enterprise",
    "purpose": "how the gate's job is done",
    "when_to_use": "the gate asks",
    "steps": ["Take the newer of two copies.", "Never guess what neither holds."],
}


def calculator_formula(result: str, expected: float, file: str = "calculators/gate.py") -> str:
    inputs = [{"name": "a", "unit": "n"}, {"name": "b", "unit": "n"}]
    working = {"file": file, "function": "total", "result": result}
    tests = [{"inputs": {"a": 7, "b": 5}, "expected": expected}]
    return json.dumps(
        {"name": result, "quantity": result, "unit": "n", "inputs": inputs, "calculator": working, "tests": tests}
    )


def wait_until_up(server: subprocess.Popen[bytes]) -> None:
    for _ in range(150):
        if server.poll() is not None:
            sys.exit(f"release gate: the server stopped with code {server.returncode}")
        try:
            if get("/api/health")[0] == 200:
                return
        except OSError:
            time.sleep(0.2)
    sys.exit("release gate: the server did not answer")


def check(what: str, ok: bool) -> None:
    print(f"release gate: {'ok' if ok else 'FAILED'}: {what}")
    if not ok:
        sys.exit(1)


def main() -> None:
    with tempfile.TemporaryDirectory() as home:
        env = os.environ | {
            "KHARNESS_HOME": home,
            "PORT": BASE.rsplit(":", 1)[1],
            "COMPANY_NAME": "Release gate",
            "KHARNESS_ADMIN_TOKEN_SHA256": hashlib.sha256(TOKEN.encode()).hexdigest(),
        }
        for start in ("first start", "second start"):
            server = subprocess.Popen(["sh", ENTRYPOINT], env=env)
            try:
                wait_until_up(server)
                check(f"{start}: the page is served", "<html" in get("/")[1])
                check(f"{start}: a stranger is refused", get("/api/me")[0] == 401)
                check(f"{start}: the admin signs in", json.loads(get("/api/me", TOKEN)[1])["admin"] is True)
                check(f"{start}: no files are shipped", json.loads(get("/api/files", TOKEN)[1]) == [])
                check(f"{start}: no formulas are shipped", json.loads(get("/api/formulas", TOKEN)[1])["formulas"] == [])
                check(f"{start}: no kernels are shipped", json.loads(get("/api/kernels", TOKEN)[1])["kernels"] == [])
            finally:
                server.terminate()
                server.wait(timeout=20)
        company = os.path.join(home, "company")
        os.makedirs(os.path.join(company, "data", "calculators"))
        with open(os.path.join(company, "data", "calculators", "gate.py"), "w", encoding="utf-8") as fh:
            fh.write(CALCULATOR)
        refused = subprocess.run(["sh", ENTRYPOINT], env=env, capture_output=True, text=True, timeout=60, check=False)
        check("calculators: a file that is not locked stops the start", refused.returncode != 0)
        lock = ["kharness", "lock-calculators", "--config", os.path.join(company, "harness.json")]
        subprocess.run(lock, env=env, check=True, stdout=subprocess.DEVNULL)
        server = subprocess.Popen(["sh", ENTRYPOINT], env=env)
        try:
            wait_until_up(server)
            unlocked = post(
                "/api/admin/knowledge", TOKEN, a=calculator_formula("sum", 12, "calculators/absent.py"), publish="true"
            )
            check("calculators: an upload naming an unlocked file is refused", '"published":false' in unlocked[1])
            loaded = post(
                "/api/admin/knowledge",
                TOKEN,
                a=calculator_formula("sum", 12),
                b=calculator_formula("difference", 2),
                publish="true",
            )
            check("calculators: two formulas of one locked function are published", '"published":true' in loaded[1])
            kinds = [f["kind"] for f in json.loads(get("/api/formulas", TOKEN)[1])["formulas"]]
            check("calculators: the index shows their kind", kinds == ["calculator", "calculator"])
            took = post("/api/admin/knowledge", TOKEN, a=json.dumps(TALLY), publish="true")
            check("inputs: a calculator with a choice and a list is published", '"published":true' in took[1])
            shown = [
                f["inputs"] for f in json.loads(get("/api/formulas", TOKEN)[1])["formulas"] if "tally" in f["name"]
            ]
            as_shown = [TALLY["inputs"][0], {"name": "items", "list_of": [{"name": "n", "unit": "n"}]}]
            check("inputs: the index shows the choices and the list", shown == [as_shown])
            outside = TALLY | {"tests": [{"inputs": {"mode": "other", "items": []}, "expected": 0}]}
            refused_choice = post("/api/admin/knowledge", TOKEN, a=json.dumps(outside), publish="true")
            check("inputs: a choice outside the list is refused", '"published":false' in refused_choice[1])
            practice = post("/api/admin/knowledge", TOKEN, a=json.dumps(PRACTICE), publish="true")
            check("practice: a kernel with steps and no example is published", '"published":true' in practice[1])
            kernels = {k["name"]: k["kind"] for k in json.loads(get("/api/kernels", TOKEN)[1])["kernels"]}
            check("practice: the index shows its kind", kernels == {"gate_practice": "practice"})
            naming = PRACTICE | {"name": "gate_naming", "steps": ["Work it out with enterprise.tally."]}
            named = post("/api/admin/knowledge", TOKEN, a=json.dumps(naming), publish="true")
            check("practice: one that names a formula needs an example of it", '"published":false' in named[1])
        finally:
            server.terminate()
            server.wait(timeout=20)


if __name__ == "__main__":
    main()
