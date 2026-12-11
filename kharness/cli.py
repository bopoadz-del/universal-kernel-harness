"""Command line: run the server, make user tokens, check the audit log."""
from __future__ import annotations

import argparse
import json
import secrets
from pathlib import Path

from .harness import hash_token, load_config


def main(argv=None):
    p = argparse.ArgumentParser(prog="kharness")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="run the API and web UI")
    s.add_argument("--config", default="harness.json")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8080)
    sub.add_parser("token", help="make a new user token and its hash for the config")
    k = sub.add_parser("smoke", help="ask one real question through the configured models and check the answer")
    k.add_argument("--config", default="harness.json")
    k.add_argument("--user", help="user id to ask as (default: first admin)")
    k.add_argument("--question", required=True)
    k.add_argument("--allow-no-sources", action="store_true",
                   help="pass even when the answer cites no file or formula")
    v = sub.add_parser("verify-audit", help="check the audit log chain")
    v.add_argument("--config", default="harness.json")
    args = p.parse_args(argv)

    if args.cmd == "token":
        t = secrets.token_urlsafe(24)
        print(f"token (give to the user):        {t}")
        print(f"token_sha256 (put in config):    {hash_token(t)}")
    elif args.cmd == "verify-audit":
        h = load_config(Path(args.config))
        ok, n, msg = h.audit.verify()
        print(f"{'OK' if ok else 'BROKEN'}: {n} entries, {msg}")
        raise SystemExit(0 if ok else 1)
    elif args.cmd == "smoke":
        raise SystemExit(smoke(Path(args.config), args.user, args.question, args.allow_no_sources))
    elif args.cmd == "serve":
        import uvicorn
        from .api import create_app
        uvicorn.run(create_app(load_config(Path(args.config))), host=args.host, port=args.port)


def smoke(config: Path, user_id: str | None, question: str, allow_no_sources: bool) -> int:
    """Run one question end to end on the live providers. Returns a process exit code."""
    from .types import PolicyError, ProviderError
    h = load_config(config)
    users = h.settings.users
    if user_id:
        if user_id not in users:
            print(f"FAIL: no user {user_id!r} in config")
            return 2
        u = users[user_id]
    else:
        admins = [x for x in users.values() if x.admin]
        u = admins[0] if admins else next(iter(users.values()))
    ready = h.versions()["providers_ready"]
    print("providers ready:", json.dumps(ready))
    try:
        r = h.ask(u, question, "smoke")
    except (ProviderError, PolicyError) as exc:
        print(f"FAIL: {type(exc).__name__}: {exc}")
        return 1
    print("models:", ", ".join(r.models))
    print("tokens:", json.dumps(r.usage))
    print("answer:\n" + r.answer)
    for s in r.sources:
        print("source:", json.dumps(s))
    problems = []
    if r.declined:
        problems.append("the question was declined as out of scope")
    if r.removed:
        problems.append(f"{len(r.removed)} figure(s) failed verification and were removed")
    if not r.sources and not allow_no_sources:
        problems.append("the answer cites no file or formula")
    if problems:
        print("FAIL: " + "; ".join(problems))
        return 1
    print("PASS")
    return 0


if __name__ == "__main__":
    main()
