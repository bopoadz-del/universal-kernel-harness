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


if __name__ == "__main__":
    main()
