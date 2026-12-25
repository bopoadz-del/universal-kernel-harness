"""Command line: run the server, make user tokens, check a config, smoke-test and score models, check the audit log."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx

from .audit import AuditLog
from .backup import restore_backup, write_backup
from .calculators import LOCK_NAME, verify, write_lock
from .company import LOCAL_URL, SCOPE, start_company
from .config import (
    ConfigError,
    HarnessConfig,
    check_device_key,
    orchestrator_ready,
    read_config,
    resolve_dirs,
    resolve_token_hash,
)
from .drawings import parse_zone, verify_zone
from .egress import device_proof
from .exitchecks import Figure, find_figures, same_quantity
from .formulas import FormulaError
from .harness import (
    Harness,
    User,
    added_people,
    build_messaging,
    build_sheets,
    hash_token,
    load_config,
    unknown_owners,
)
from .kernels import KernelError
from .logs import configure_logging
from .notebook import Notebook, NotebookError
from .people import new_token
from .router import ModelRouter
from .state import StateError, downgrade_state_dir, upgrade_state_dir
from .types import PolicyError, ProviderError, check_data_class

# what a bad config, seed, question set or state file raises: reported as one line, never as a traceback
USER_ERRORS = (NotebookError, ConfigError, ValueError, OSError, FormulaError, KernelError, StateError, PolicyError)


def main(argv: Sequence[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="kharness")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="run the API and web UI")
    s.add_argument("--config", default="harness.json")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8080)
    s.add_argument("--log-level", default=os.environ.get("KHARNESS_LOG_LEVEL", "INFO"))
    sub.add_parser("token", help="make a new user token and its hash for the config")
    i = sub.add_parser("init", help="start a new, empty company: its config, data folder and first admin")
    i.add_argument("folder", help="a new or empty folder")
    i.add_argument("--name", required=True, help="the company's name")
    i.add_argument("--scope", default=SCOPE, help="what may be asked; anything else is declined")
    i.add_argument("--admin", default="admin", help="the first admin's user id (default admin)")
    i.add_argument("--admin-token-env", help="make no token: this variable holds the sha256 of the admin's token")
    i.add_argument("--local-model", help="also use this model on your own machines, for every data class")
    i.add_argument("--local-url", default=LOCAL_URL, help=f"its OpenAI-compatible address (default {LOCAL_URL})")
    b = sub.add_parser("backup", help="archive the state directory (may run beside the server)")
    b.add_argument("--config", default="harness.json")
    b.add_argument("--out", required=True, help="the archive to write (.tar.gz); never replaces a file")
    b.add_argument("--server-stopped", action="store_true", help="only where files cannot be locked: nothing runs")
    o = sub.add_parser("restore", help="fill an empty state directory from a backup (stop the server first)")
    o.add_argument("--config", default="harness.json")
    o.add_argument("--from", dest="archive", required=True, help="the archive `kharness backup` wrote")
    d = sub.add_parser("device-proof", help="on your own device: approve an action whose policy asks for your device")
    d.add_argument("--key-env", required=True, help="the variable on this device that holds your device key")
    d.add_argument("--action", required=True, help="the action's id, as the page shows it")
    d.add_argument("--digest", required=True, help="the action's digest, as the page shows it")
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
    lc = sub.add_parser(
        "lock-calculators", help="record the sha256 of every file under calculators/ in the data folder, as it is now"
    )
    lc.add_argument("--config", default="harness.json")
    v = sub.add_parser("verify-audit", help="check the audit log chain and its anchored tail (read-only)")
    v.add_argument("--config", default="harness.json")
    m = sub.add_parser("migrate-state", help="upgrade the state files to this release's schema, or --down to v1")
    m.add_argument("--config", default="harness.json")
    m.add_argument("--down", action="store_true", help="rewrite the state as schema version 1 (kharness 0.1.0)")
    m.add_argument("--from-backup", action="store_true", help="with --down: restore the .v1.bak copies instead")
    n = sub.add_parser(
        "rekey-notebook", help="move permanent notebooks saved under an earlier enterprise name to the current one"
    )
    n.add_argument("--config", default="harness.json")
    n.add_argument("--from", dest="old_project", required=True, help="the earlier enterprise name")
    r = sub.add_parser("read-drawing", help="read one zone of a PDF drawing with the vision model, numbers checked")
    r.add_argument("--config", default="harness.json")
    r.add_argument("--pdf", required=True, help="the drawing (PDF)")
    r.add_argument("--page", type=int, required=True, help="page number, counted from 1")
    r.add_argument("--zone", required=True, help="x0,y0,x1,y1 in PDF points from the displayed page's top-left")
    r.add_argument("--name", required=True, help="a name for the zone, kept in the result")
    r.add_argument("--data-class", default="internal", help="the drawing's data class (default internal)")
    args = p.parse_args(argv)
    try:
        run(args)
    except USER_ERRORS as exc:
        message = "; ".join(line.strip() for line in str(exc).splitlines() if line.strip()) or type(exc).__name__
        print(f"kharness {args.cmd}: error: {message}", file=sys.stderr)
        raise SystemExit(2) from None


def run(args: argparse.Namespace) -> None:
    if args.cmd == "token":
        t = new_token()
        print(f"token (give to the user):        {t}")
        print(f"token_sha256 (put in config):    {hash_token(t)}")
    elif args.cmd == "device-proof":
        key = os.environ.get(args.key_env, "")
        if not key:
            raise ConfigError(f"environment variable {args.key_env} is not set")
        print(device_proof(key, args.action, args.digest))
    elif args.cmd == "init":
        path, token = start_company(
            Path(args.folder),
            args.name,
            args.scope,
            args.admin,
            args.local_model,
            args.local_url,
            args.admin_token_env,
        )
        print(f"config:                          {path}")
        if token:
            print(f"admin's token (shown only now):  {token}")
        print(f"next: set an API key, for one of {', '.join(key_variables(read_config(path)))}")
        print(f"then: kharness serve --config {path}")
    elif args.cmd == "backup":
        cfg = read_config(Path(args.config))
        _, state_dir = resolve_dirs(cfg, Path(args.config))
        made = write_backup(state_dir, Path(args.out), cfg.enterprise_name, args.server_stopped)
        print(f"OK: {len(made['files'])} files of {state_dir} are in {args.out}")
    elif args.cmd == "restore":
        cfg = read_config(Path(args.config))
        _, state_dir = resolve_dirs(cfg, Path(args.config))
        made = restore_backup(Path(args.archive), state_dir, cfg.enterprise_name)
        print(f"OK: {len(made['files'])} files are back in {state_dir}")
        if made["actions_ended"]:
            print(f"{made['actions_ended']} outward actions were still open; they will not be carried out from here")
        if not made["audit_intact"]:
            print(f"WARNING: the audit log was already damaged when it was backed up: {made['audit_message']}")
    elif args.cmd == "check-config":
        raise SystemExit(check_config(Path(args.config), args.require_provider))
    elif args.cmd == "lock-calculators":
        data_dir, _ = resolve_dirs(read_config(Path(args.config)), Path(args.config))
        files = write_lock(data_dir)
        for name, digest in files.items():
            print(f"{digest}  {name}")
        print(f"locked {len(files)} calculator file(s) in {data_dir / LOCK_NAME}; restart the server to use them")
    elif args.cmd == "verify-audit":
        cfg = read_config(Path(args.config))
        _, state_dir = resolve_dirs(cfg, Path(args.config))
        ok, n, msg = AuditLog.open_readonly(state_dir / "audit.jsonl").verify()
        print(f"{'OK' if ok else 'BROKEN'}: {n} entries, {msg}")
        raise SystemExit(0 if ok else 1)
    elif args.cmd == "migrate-state":
        if args.from_backup and not args.down:
            raise ConfigError("--from-backup only goes with --down")
        cfg = read_config(Path(args.config))
        _, state_dir = resolve_dirs(cfg, Path(args.config))
        lines = downgrade_state_dir(state_dir, args.from_backup) if args.down else upgrade_state_dir(state_dir)
        for line in lines:
            print(f"{state_dir}/{line}")
    elif args.cmd == "rekey-notebook":
        cfg = read_config(Path(args.config))
        _, state_dir = resolve_dirs(cfg, Path(args.config))
        moved = Notebook(state_dir / "notebook", cfg.enterprise_name).rekey(args.old_project)
        print(f"moved {moved} permanent notebook(s) from {args.old_project!r} to {cfg.enterprise_name!r}")
    elif args.cmd == "read-drawing":
        raise SystemExit(read_drawing(args))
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


def key_variables(cfg: HarnessConfig) -> list[str]:
    """The environment variables that hold the API keys of a config's providers."""
    return [p.api_key_env for p in cfg.providers if p.api_key_env]


def vision_client(timeout: float) -> httpx.Client:
    return httpx.Client(timeout=timeout)


def read_drawing(args: argparse.Namespace) -> int:
    """Print the verified reading as JSON; 1 when every vision model failed."""
    cfg = read_config(Path(args.config))
    if cfg.vision is None:
        raise ConfigError(f"{args.config} declares no vision section; the drawing reader needs one")
    check_data_class(args.data_class)
    zone = parse_zone(args.zone)
    with vision_client(cfg.vision.timeout_s) as client:
        try:
            result = verify_zone(Path(args.pdf), args.page, zone, args.name, cfg.vision, client, args.data_class)
        except ProviderError as exc:
            print(f"kharness read-drawing: {exc}", file=sys.stderr)
            return 1
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


def check_config(path: Path, require_provider: bool) -> int:
    try:
        cfg = read_config(path)
        data_dir, state_dir = resolve_dirs(cfg, path)
        for u in cfg.users:
            resolve_token_hash(u)
            check_device_key(u)
        people = {u.id for u in cfg.users} | added_people(state_dir)
        build_messaging(cfg.messaging, people)
        build_sheets(cfg.spreadsheet)
        owners = unknown_owners(data_dir, people)
        if owners:
            raise ConfigError(f"permissions.json names owners that are not users: {owners}")
        verify(data_dir)  # every calculator file is the one that was locked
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
        r = h.ask_once(u, question)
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
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ValueError(f"question set {path} does not exist") from None
    except ValueError as exc:
        raise ValueError(f"question set {path} is not valid JSON: {exc}") from None
    items = data.get("questions") if isinstance(data, dict) else None
    if not isinstance(items, list) or not items:
        raise ValueError(f'{path}: expected {{"questions": [...]}} with at least one question')
    allowed_expect = {"figures", "contains", "declined", "cites"}
    seen: set[str] = set()
    for i, q in enumerate(items):
        where = f"{path}: question {i + 1}"
        if not isinstance(q, dict) or not isinstance(q.get("question"), str) or not q["question"].strip():
            raise ValueError(f"{where} needs a non-empty 'question'")
        if set(q) - {"id", "question", "expect"}:
            raise ValueError(f"{where}: unknown keys {sorted(set(q) - {'id', 'question', 'expect'})}")
        expect = q.get("expect", {})
        if not isinstance(expect, dict) or set(expect) - allowed_expect:
            raise ValueError(f"{where}: 'expect' must be an object holding only {sorted(allowed_expect)}")
        for key in ("figures", "contains"):
            value = expect.get(key, [])
            if not isinstance(value, list) or not all(isinstance(x, (str, int, float)) for x in value):
                raise ValueError(f"{where}: expect.{key} must be a list of strings or numbers")
        for key in ("declined", "cites"):
            if key in expect and not isinstance(expect[key], bool):
                raise ValueError(f"{where}: expect.{key} must be true or false")
        qid = q.setdefault("id", f"q{i + 1}")
        if not isinstance(qid, str) or not qid or qid in seen:
            raise ValueError(f"{where}: 'id' must be a unique non-empty string")
        seen.add(qid)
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
        if not targets or not all(any(_states(f, t) for f in stated) for t in targets):
            misses.append(f"missing figure {want}")
    for text in expect.get("contains", []):
        if str(text).lower() not in answer.lower():
            misses.append(f"missing text {text!r}")
    if expect.get("cites", True) and not expect.get("declined") and not sources:
        misses.append("cites no file or formula")
    return misses


def _states(stated: Figure, wanted: Figure) -> bool:
    """The answer's figure is the expected one, to the precision of whichever of the two is written with fewer digits.

    A question set writes 21.2% and an answer may well say 21.22%, or the other way round. That the answer's figure is
    the source's own is not decided here: the exit check has done that already.
    """
    return same_quantity(stated, wanted) or same_quantity(wanted, stated)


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
    spent = {"tokens_in": 0, "tokens_out": 0, "usd": 0.0}
    for q in items:
        try:
            r = h.ask_once(u, q["question"])
            spent = {k: v + r.usage[k] for k, v in spent.items()}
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
            + ("" if row["passed"] else ": " + "; ".join(row["misses"]) + f"\n  answer: {row['answer']!r}")
        )
    passed = sum(r["passed"] for r in results)
    score = passed / len(results)
    print(
        f"SCORE {passed}/{len(results)} = {score:.2f} (pass mark {min_score:.2f})"
        + (f" for model {model}" if model else "")
    )
    print(f"spent: {spent['tokens_in']} tokens in, {spent['tokens_out']} out, {spent['usd']:.2f} USD")
    if report:
        report.write_text(json.dumps({"model": model, "score": score, "spent": spent, "results": results}, indent=1))
    return 0 if score >= min_score else 1


if __name__ == "__main__":
    main()
