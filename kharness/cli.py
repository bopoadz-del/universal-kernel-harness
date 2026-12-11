"""Command line: run the server, make user tokens, check a config, smoke-test and score models, check the audit log."""

from __future__ import annotations

import argparse
import json
import os
import secrets
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .config import ConfigError, orchestrator_ready, read_config, resolve_dirs, resolve_token_hash
from .exitchecks import find_figures, same_quantity
from .harness import Harness, User, hash_token, load_config
from .logs import configure_logging
from .router import ModelRouter
from .types import PolicyError, ProviderError


def main(argv: Sequence[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="kharness")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="run the API and web UI")
    s.add_argument("--config", default="harness.json")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8080)
    s.add_argument("--log-level", default=os.environ.get("KHARNESS_LOG_LEVEL", "INFO"))
    sub.add_parser("token", help="make a new user token and its hash for the config")
    c = sub.add_parser("check-config", help="validate a config (schema, references, token hashes, data dir)")
    c.add_argument("--config", default="harness.json")
    c.add_argument(
        "--require-provider",
        action="store_true",
        help="also fail unless at least one orchestrator model can be called now (key set or keyless)",
    )
    k = sub.add_parser("smoke", help="ask one real question through the configured models and check the answer")
    k.add_argument("--config", default="harness.json")
    k.add_argument("--user", help="user id to ask as (default: first admin)")
    k.add_argument("--question", required=True)
    k.add_argument("--allow-no-sources", action="store_true", help="pass even when the answer cites no file or formula")
    e = sub.add_parser("eval", help="run a scored question set (expected answers) and report the score")
    e.add_argument("--config", default="harness.json")
    e.add_argument("--questions", required=True, help="question set JSON file")
    e.add_argument("--user", help="user id to ask as (default: first admin)")
    e.add_argument("--model", help="score this one model profile (it serves both roles)")
    e.add_argument("--min-score", type=float, default=1.0, help="pass mark, 0 to 1 (default 1.0)")
    e.add_argument("--report", help="write the full scored report as JSON to this file")
    v = sub.add_parser("verify-audit", help="check the audit log chain")
    v.add_argument("--config", default="harness.json")
    args = p.parse_args(argv)

    if args.cmd == "token":
        t = secrets.token_urlsafe(24)
        print(f"token (give to the user):        {t}")
        print(f"token_sha256 (put in config):    {hash_token(t)}")
    elif args.cmd == "check-config":
        raise SystemExit(check_config(Path(args.config), args.require_provider))
    elif args.cmd == "verify-audit":
        h = load_config(Path(args.config))
        ok, n, msg = h.audit.verify()
        print(f"{'OK' if ok else 'BROKEN'}: {n} entries, {msg}")
        raise SystemExit(0 if ok else 1)
    elif args.cmd == "smoke":
        raise SystemExit(smoke(Path(args.config), args.user, args.question, args.allow_no_sources))
    elif args.cmd == "eval":
        raise SystemExit(
            evaluate(
                Path(args.config),
                Path(args.questions),
                args.user,
                args.model,
                args.min_score,
                Path(args.report) if args.report else None,
            )
        )
    elif args.cmd == "serve":
        import uvicorn

        from .api import create_app

        configure_logging(args.log_level)
        uvicorn.run(create_app(load_config(Path(args.config))), host=args.host, port=args.port, log_config=None)


def check_config(path: Path, require_provider: bool) -> int:
    try:
        cfg = read_config(path)
        data_dir, state_dir = resolve_dirs(cfg, path)
        for u in cfg.users:
            resolve_token_hash(u)
    except ConfigError as exc:
        print(f"FAIL: {exc}")
        return 2
    ready = orchestrator_ready(cfg)
    print(
        f"OK: {cfg.enterprise_name}: {len(cfg.providers)} providers, {len(cfg.models)} models, "
        f"{len(cfg.users)} users; data {data_dir}; state {state_dir}"
    )
    print("orchestrator models callable now:", ", ".join(ready) or "none")
    if require_provider and not ready:
        print("FAIL: no orchestrator model can be called: set an API key for one of its providers")
        return 3
    return 0


def _pick_user(h: Harness, user_id: str | None) -> User | None:
    users = h.settings.users
    if user_id:
        return users.get(user_id)
    admins = [x for x in users.values() if x.admin]
    return admins[0] if admins else next(iter(users.values()))


def smoke(config: Path, user_id: str | None, question: str, allow_no_sources: bool) -> int:
    """Run one question end to end on the live providers. Returns a process exit code."""
    h = load_config(config)
    u = _pick_user(h, user_id)
    if u is None:
        print(f"FAIL: no user {user_id!r} in config")
        return 2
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
    for src in r.sources:
        print("source:", json.dumps(src))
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


def load_question_set(path: Path) -> list[dict[str, Any]]:
    """A question set: {"questions": [{"id", "question", "expect": {"figures", "contains", "declined", "cites"}}]}."""
    data = json.loads(Path(path).read_text())
    items = data.get("questions") if isinstance(data, dict) else None
    if not isinstance(items, list) or not items:
        raise ValueError(f'{path}: expected {{"questions": [...]}} with at least one question')
    allowed_expect = {"figures", "contains", "declined", "cites"}
    for i, q in enumerate(items):
        if not isinstance(q, dict) or not isinstance(q.get("question"), str) or not q["question"].strip():
            raise ValueError(f"{path}: question {i + 1} needs a non-empty 'question'")
        expect = q.get("expect", {})
        if not isinstance(expect, dict) or set(expect) - allowed_expect:
            raise ValueError(f"{path}: question {i + 1}: 'expect' may only hold {sorted(allowed_expect)}")
        q.setdefault("id", f"q{i + 1}")
    return items


def score_answer(q: dict[str, Any], answer: str, declined: bool, removed: list, sources: list) -> list[str]:
    """Reasons a turn misses its expected answer; empty when it passes."""
    expect = q.get("expect", {})
    misses = []
    if bool(expect.get("declined", False)) != declined:
        misses.append("declined" if declined else "expected to be declined")
    if declined:
        return misses
    if removed:
        misses.append(f"{len(removed)} figure(s) failed verification")
    stated = find_figures(answer)
    for want in expect.get("figures", []):
        targets = find_figures(str(want))
        if not targets or not all(any(same_quantity(f, t) for f in stated) for t in targets):
            misses.append(f"missing figure {want}")
    for text in expect.get("contains", []):
        if str(text).lower() not in answer.lower():
            misses.append(f"missing text {text!r}")
    if expect.get("cites", True) and not expect.get("declined") and not sources:
        misses.append("cites no file or formula")
    return misses


def restrict_router(router: ModelRouter, model: str) -> ModelRouter:
    if model not in router.profiles:
        raise ValueError(f"no model profile named {model!r}; profiles: {sorted(router.profiles)}")
    return ModelRouter(
        router.adapters,
        list(router.profiles.values()),
        {role: [model] for role in router.roles},
        router.allowed_providers,
        router.max_retries,
        router._sleep,
    )


def evaluate(
    config: Path, questions: Path, user_id: str | None, model: str | None, min_score: float, report: Path | None
) -> int:
    """Run every question in a question set and score the answers. Returns a process exit code."""
    items = load_question_set(questions)
    h = load_config(config)
    if model:
        h.router = restrict_router(h.router, model)
    u = _pick_user(h, user_id)
    if u is None:
        print(f"FAIL: no user {user_id!r} in config")
        return 2
    results = []
    for q in items:
        try:
            r = h.ask(u, q["question"], f"eval-{q['id']}")
            misses = score_answer(q, r.answer, r.declined, r.removed, r.sources)
            row = {"id": q["id"], "passed": not misses, "misses": misses, "answer": r.answer, "models": r.models}
        except (ProviderError, PolicyError, ValueError) as exc:
            row = {
                "id": q["id"],
                "passed": False,
                "misses": [f"{type(exc).__name__}: {exc}"],
                "answer": "",
                "models": [],
            }
        results.append(row)
        print(
            f"{'PASS' if row['passed'] else 'FAIL'} {row['id']}"
            + ("" if row["passed"] else ": " + "; ".join(row["misses"]))
        )
    passed = sum(r["passed"] for r in results)
    score = passed / len(results)
    print(
        f"SCORE {passed}/{len(results)} = {score:.2f} (pass mark {min_score:.2f})"
        + (f" for model {model}" if model else "")
    )
    if report:
        report.write_text(json.dumps({"model": model, "score": score, "results": results}, indent=1))
    return 0 if score >= min_score else 1


if __name__ == "__main__":
    main()
