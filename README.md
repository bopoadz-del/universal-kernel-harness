# Universal Kernel Harness

A chat assistant that answers work questions from a company's own files and formulas, on the LLM you choose, local or cloud: any model behind an OpenAI-compatible, Anthropic or Gemini API.
The model does the thinking; code runs the tools and the calculations, and checks and labels the figures.
The harness ships empty. Each enterprise loads its own files, domain and enterprise kernels, and formulas.
Figures in an answer are checked by code against the cell, page or formula call they came from, and a figure that fails is removed. A figure the model worked out itself or assumed is kept and marked so: `(own working)`, `(assumed)`. The check covers the forms of figure listed in [What the exit check verifies](#what-the-exit-check-verifies); a few kinds of number are exempt, vague quantities such as fraction words are always removed, and an amount written in other words ("several") is not checked.

See also [SECURITY.md](SECURITY.md) (threat model), [CHANGELOG.md](CHANGELOG.md) and [docs/RUNBOOK.md](docs/RUNBOOK.md) (operating the service).

Proprietary software, all rights reserved: see [LICENSE](LICENSE).

## Status

**Working, not deployed.** Release 0.6.0, checked on 1 January 2027 at commit `0b809b0`.

| | |
| --- | --- |
| CI on `main` | passed at `0b809b0`: lint and type checks, tests with a 92% coverage gate, a reproducible image built twice and scanned, the Store pack built and started twice. The live-smoke and deploy jobs were skipped |
| Deployment | none by this repository's workflows: no run has deployed anything, because the secrets it needs are not all set. The repository names no live address |
| Real models | the scored question set last ran on 23 December 2026 at commit `844f876` (release 0.3.0, before `work_out`, `assume`, checked calculators and kernels of practice) and passed its 0.9 pass mark, with one provider, DeepSeek. 0.4.0 and later have not been run on a real model in CI |
| Last change | 25 December 2026: kernels of practice, and calculators that take a choice or a list (0.6.0) |

**Works, and tested in CI:** the parts listed in [What is in the box](#what-is-in-the-box), with scripted models and stand-in services instead of real ones; starting an empty company; the container and its health and readiness routes; the lock command and child process of checked calculators; loading kernels of practice.

**Not proven, or off until set up:**

- The OpenAI, Anthropic and Gemini adapters are tested against scripted replies; CI has not called those providers with a key.
- WhatsApp and Google Sheets have not been used with a live account, and no shipped config turns them on.
- The drawing reader is tested against a stand-in; no shipped config has the `vision` section it needs.
- `scripts/deploy_aws.sh` is tested against stubbed `aws`, `docker` and `curl`, not in CI against a real AWS account.
- One running instance only, sign-in by bearer token only (no single sign-on). More limits are in [SECURITY.md](SECURITY.md#known-limits).

## What is in the box

| Module | Job |
| --- | --- |
| `kharness/adapters/` | One contract for every provider: OpenAI chat-completions compatible endpoints with bearer-token auth (OpenAI, DeepSeek, vLLM, Ollama, llama.cpp, Together, Mistral), Anthropic, Gemini. Tool calls are translated per provider; a malformed provider response is a `bad_response` error the router falls back from. |
| `kharness/router.py` | Model profiles, roles (orchestrator, worker), provider allowlist, data residency by data class, retry and fallback, cost per call. |
| `kharness/formulas.py` | Formula registry: pure-arithmetic expressions run by a restricted interpreter (exponent cap 64, every intermediate value bounded to 1e18, `round()` digits limited to ±18, expressions up to 2000 characters and 100 levels of nesting, rejected with a 400 rather than evaluated), units and ranges, required tests, enterprise and user namespaces, collision tiers 1 (name), 2 (quantity) and 3 (near-duplicate, held for review). It also runs the model's own working (`work_out`) under the same limits, and never saves it. |
| `kharness/calculators.py`, `kharness/calc_child.py` | Checked calculators: a company's own locked Python functions, each call in a child process. See [Checked calculators](#checked-calculators). |
| `kharness/kernels.py` | Domain, enterprise and user kernels: plain data, worked examples re-run by code, approval hash, layer precedence, merge and retirement candidates. A kernel whose examples stop passing after a formula changes is flagged (un-approved). |
| `kharness/knowledge.py` | Loads files of formulas and kernels for the admin page: tried on a copy first, then published whole or not at all. |
| `kharness/catalogue.py` | Ingest CSV, TSV, XLSX, PDF, TXT, MD and JSON once, with a pointer on every cell and paragraph; permissions from the company's manifest; unknown data classes rejected; parse failures listed. |
| `kharness/sandbox.py` | Per-session read-only tools over the user's permitted files only; records every value shown to the model. `grep` patterns are capped at 300 characters and each search at 2 seconds, so a pathological regex returns a tool error instead of stalling the server. |
| `kharness/company.py`, `kharness/backup.py` | Start an empty company; back up and restore the state directory. |
| `kharness/people.py` | Who may sign in: the config's users, and the people, groups and tokens an admin changes at run time (`users.json` in the state directory; token hashes only). |
| `kharness/orchestrator.py` | The model loop, tools (arguments validated against their schemas), workers in parallel, round/token/time budgets, a scope check that fails closed (one retry, then the question is declined). |
| `kharness/exitchecks.py` | Verifies the figures in the answer (digits, thousands separators, scale words and letters at full magnitude, number words, negatives, currency and unit adjacency, ratios stated as percents, tables) against the values the session actually read, and that the user may still read the cited file; an unknown word next to a figure makes it unverifiable. Details in [What the exit check verifies](#what-the-exit-check-verifies). |
| `kharness/doors.py`, `kharness/contract.py`, `kharness/egress.py` | The tools that act or look outside the files, the one contract their results keep, and the one way out: allowlist, consent, at most one execution, a trace. See [Messages, sheets, schedules and conversation memory](#messages-sheets-schedules-and-conversation-memory). |
| `kharness/messaging.py`, `kharness/sheets.py`, `kharness/scheduler.py`, `kharness/memory.py` | The four capabilities, with no service's name in them. |
| `kharness/providers/` | The services behind messages and spreadsheets, one module each. |
| `kharness/notebook.py` | The model's notes, per user and per chat. See [Model notebook](#model-notebook). |
| `kharness/drawings.py` | Reads one zone of a PDF drawing with a vision model and checks the numbers against the PDF's text. See [Drawing reader](#drawing-reader). |
| `kharness/history.py` | Conversations saved in the state directory, with the data classes and files behind each answer (a replayed answer counts with the class each of its files has now); bounded by turns per conversation, conversations per user (least recently used evicted) and idle expiry. |
| `kharness/audit.py` | Append-only, hash-chained audit log with a head anchor; what it does and does not detect is listed below. |
| `kharness/config.py` | The config schema (pydantic, strict). |
| `kharness/state.py` | Versioned, atomically written state files with migrations. |
| `kharness/api.py`, `kharness/ui/` | HTTP API and the web UI. |

## Start a new company

```
pip install .                                    # or use the image; see below for the pinned install
kharness init my-company --name "<the company's name>"
export ANTHROPIC_API_KEY=...                     # or OPENAI_API_KEY, GEMINI_API_KEY, DEEPSEEK_API_KEY
kharness serve --config my-company/harness.json
```

`init` writes a config, an empty data folder and the first admin, and prints the admin's token once. Nothing else is in it: no files, no formulas, no kernels, no people. Sign in with the token, upload files, add people. `--scope` says what may be asked, `--admin` names the first admin, `--admin-token-env VAR` makes no token and reads the hash of the admin's from that variable at every start, and `--local-model <model>` with `--local-url` adds a model on your own machines, which may read every data class. A hosted model without its key is skipped. The BOQ example below is a filled deployment to try things on; it is no part of a new company.

### The Store pack

`python scripts/build_store_pack.py` makes `dist/store/kernel_harness`: everything the product's image is built from, with the version, the wheel and the lock file filled in. That folder is what goes into the Store's `block_store/packs`. Its image starts an empty company on its volume at the first start, from `COMPANY_NAME` and the hash of the admin's token, and holds no company's data and no key ([its README](store/kernel_harness/README.md)). The build runs the pack's release gate, and CI builds it on every change.

## Run it locally

Dependencies are pinned with hashes in lock files; install from them:

```
python3.12 -m venv .venv && . .venv/bin/activate
pip install --require-hashes --no-deps -r requirements-build.lock -r requirements-dev.lock
pip install --no-deps --no-build-isolation -e .
pytest
kharness token                                   # prints a user token and its hash
export KHARNESS_ADMIN_TOKEN_SHA256=<the hash>
export ANTHROPIC_API_KEY=...                     # and/or OPENAI_API_KEY, GEMINI_API_KEY, DEEPSEEK_API_KEY
kharness check-config --config deploy/harness.json --require-provider
kharness smoke --config deploy/harness.json --question "What is the BOQ's total after adjustments?"
kharness serve --config deploy/harness.json --port 8080
```

Open http://localhost:8080 and sign in with the token.

| Lock file | Holds | Regenerate with |
| --- | --- | --- |
| `requirements.lock` | runtime dependencies (used by the image) | `uv pip compile pyproject.toml --generate-hashes --python-version 3.12 --universal -o requirements.lock` |
| `requirements-dev.lock` | runtime + test + dev tools (ruff, mypy, zizmor, cfn-lint, pip-audit) | the same with `--extra test --extra dev -o requirements-dev.lock` |
| `requirements-build.lock` | setuptools (>= 84.1, the release that fixes the known path-traversal advisory), to build the package without build isolation | edit the pin, then `uv pip compile` it with `--generate-hashes` |

`python scripts/check_licenses.py requirements.lock requirements-dev.lock requirements-build.lock` checks that every locked dependency is installed at its locked version under a permissive licence (MIT, MIT-0, BSD, Apache-2.0, PSF, CNRI-Python, ISC, Unlicense, MPL-2.0 used unmodified, and the permissive licences of the native libraries bundled in pypdfium2's wheels: Zlib, Libpng, IJG, FTL, libtiff, Unicode-3.0, BSL-1.0, HPND, Apache-2.0 with the LLVM exception); a package that declares free text instead of an SPDX expression passes only through `REVIEWED`, which maps the exact text of the reviewed release to the expression read from its licence files, so a new release with other text fails until reviewed; CI runs it. CI also runs `pip-audit --require-hashes --disable-pip -r requirements.lock -r requirements-dev.lock -r requirements-build.lock` and fails on any known vulnerability in a locked version.

The package version has one source, `kharness/__init__.py` (`__version__`); `pyproject.toml` reads it from there.

### Commands

| Command | Does |
| --- | --- |
| `kharness serve [--host H] [--port P] [--log-level L]` | API and web UI (JSON logs on stderr); by default on `127.0.0.1:8080`, at the level in `KHARNESS_LOG_LEVEL` or `INFO` |
| `kharness init FOLDER --name N` | starts a new, empty company in a new folder (above) |
| `kharness backup --out F.tar.gz`, `kharness restore --from F.tar.gz` | archives the state directory, also while the server runs; fills an empty state directory from an archive after checking every file ([runbook](docs/RUNBOOK.md#back-up-and-restore)) |
| `kharness token` | a new user token and its sha256 for the config |
| `kharness check-config [--require-provider]` | validates a config; exit 2 on an invalid config, 3 when `--require-provider` and no orchestrator model has a key |
| `kharness smoke --question ...` | one real question through the configured models; fails if the exit check removed any figure or the answer cites no source |
| `kharness eval --questions example/questions.json [--model M] [--min-score 0.9] [--report r.json]` | runs a scored question set (below) |
| `kharness device-proof --key-env V --action ID --digest D` | on a user's own device: the proof that approves an action whose policy asks for that device |
| `kharness lock-calculators` | records the sha256 of every file under `calculators/` in the data folder in `calculators.lock.json`, as the files are now; the server runs only files locked this way (see [Checked calculators](#checked-calculators)) |
| `kharness verify-audit` | checks the audit hash chain and its anchor, read-only (exit 1 on a break) |
| `kharness rekey-notebook --from "<earlier name>"` | moves the permanent notebooks to the current `enterprise_name` after it changed (see [Model notebook](#model-notebook)) |
| `kharness read-drawing --pdf F --page N --zone x0,y0,x1,y1 --name Z [--data-class C]` | reads one zone of a PDF drawing with the declared vision model and prints the verified JSON (see [Drawing reader](#drawing-reader)); exit 1 when every vision model failed |
| `kharness migrate-state [--down [--from-backup]]` | upgrades the state files to this release's schema; `--down` rewrites them for release 0.1.0 (see [Rolling back a release](#rolling-back-a-release)) |

A bad config, a bad question-set file or a broken seed file makes any command print one line, `kharness <command>: error: <what and where>`, and exit 2; no traceback.

### The scored question set

`kharness eval` asks every question in a question-set file and scores each answer: expected figures must be present (compared as quantities, so `1.2M` matches `1,200,000`), expected text must be present, no figure may have been removed by the exit check, the answer must cite a file or formula, and out-of-scope questions must be declined. It prints a line per question and the score, writes the full report with `--report`, and exits 1 below `--min-score` (1.0 when not given). Each question is asked on its own: no earlier turn is shown to the model, and no chat is kept. Use `--model` to score one model profile on its own before letting it answer real questions. Format:

```json
{"questions": [
  {"id": "grand-total", "question": "What is the BOQ's total after adjustments?", "expect": {"figures": ["534,000,000"], "contains": ["AED"]}},
  {"id": "off-topic", "question": "A lasagne recipe?", "expect": {"declined": true}}
]}
```

`example/questions.json` is the set for the example data; CI's live-smoke job runs it. The example data (`example/data/`) is one real BOQ, anonymised: `files/boq/boq.xlsx` keeps the bill's item codes, generic descriptions, units, quantities, rates, amounts (AED), bill and page structure, adjustments and totals, and nothing that names the project, its parties, places, references or dates (enforced by an allowlist that needs no secret and names nothing: every word of the pack must be in the committed generic vocabulary `example/vocabulary.txt`, checked by `python scripts/boq_pack.py --check` and `tests/test_example_anonymised.py`; the workbook's document properties are fixed to one epoch, so it carries no date or tool name). `example/data/SOURCE.md` says where every figure sits. The seed formulas (`line_amount`, `add_amount`, `share_of_total`), the four kernels' worked examples, the formula tests, `example/questions.json` and `example/data/findings.json` are generated by `python scripts/boq_pack.py --write` from the figures the document itself records, and the harness's own formula registry recomputes every line, page, bill and summary total; a figure the document records that its own arithmetic does not reproduce is listed in `findings.json`, never corrected (`--check` fails when a generated file is out of date, and the test suite runs it). Formulas and kernels carry an optional `source` (where the definition comes from), shown in `/api/formulas` and `/api/kernels` and, for a kernel, in the model's `load_kernel` result.

## Configuration

`harness.json` is validated by `kharness/config.py` when it is loaded; anything wrong stops the process with a message naming the field. Unknown keys, unknown providers or models in roles or the allowlist, a role with no usable model, a model whose provider is not allowlisted, duplicate provider/model/user names, unknown data classes, out-of-range budgets or limits, a missing `data_dir`, malformed token hashes and a config with no admin are all errors.

| Key | |
| --- | --- |
| `enterprise_name`, `scope` | required and not blank (a value of only spaces is rejected); the scope is what the scope check compares questions with |
| `data_dir` | required, relative to the config file: shipped files, `permissions.json`, seed `formulas.json` and `kernels/`. Read-only to the harness |
| `state_dir` | optional, relative to the config file; must not be blank and must not be inside `data_dir` (see [Shipped files vs runtime state](#shipped-files-vs-runtime-state)) |
| `providers`, `allowed_providers`, `models`, `roles` | providers (kind `openai_compat`, `anthropic` or `gemini`, `base_url`, `api_key_env`), model profiles with the data classes (`public`, `internal`, `confidential`, `restricted`) each may receive, and the `orchestrator` and `worker` roles. A provider with an `api_key_env` or `extra_headers` must use `https`, unless its host is loopback (`localhost`, `*.localhost`, `127.0.0.0/8`, `::1`): a key is never sent in clear text to another machine |
| `providers[].reasoning_field` | optional, for an `openai_compat` provider that refuses a request when an earlier assistant turn lacks its reasoning (DeepSeek): the message field it wants, `reasoning_content`, `reasoning` or `reasoning_details`. Its own turns carry the reasoning it sent, turns another model wrote carry an empty value |
| `models[].request_fields` | optional fields for one model, added to every request it gets: an object is merged into, `null` removes a field, anything else is set. Examples: `{"thinking": {"type": "disabled"}}`, `{"reasoning_effort": "low"}`, or, for a model that rejects `max_tokens`, `{"max_tokens": null, "max_completion_tokens": 16000}`. The conversation, the tools and `stream` are the harness's own and are refused here. A model that thinks counts its thinking in `max_output_tokens`: give it room (16000 or more) |
| `users` | id, name, admin flag, and exactly one of `token_sha256` or `token_sha256_env`; optional `token_expires` (ISO 8601 with a time zone, such as `2027-06-30T00:00:00+00:00`; after it the token is refused) and `tokens`, extra `{"sha256", "expires"}` entries that are accepted too, so a new token can be issued before the old one is retired. Tokens are compared in constant time. More people and tokens are added in the running server ([People and tokens](#people-and-tokens)) |
| `budgets` | per question: `max_rounds`, `max_tokens`, `max_seconds`, `worker_rounds`, `max_workers`, `correction_rounds` (1; how often the model is told which figures of its answer have no verified source, and may write it again, within the other budgets; the corrected answer is shown when it has fewer of them and still cites what it states; 0 turns it off) |
| `limits` | `max_question_chars` (4000), `rate_limit_per_minute` per user (30), `max_upload_bytes` (50 MB), `max_history_turns` (5; how many earlier turns of a chat a model is shown), `max_saved_turns` (200; how many its user can read back, never fewer than `max_history_turns`), `max_conversations_per_user` (50; the least recently used is dropped), `conversation_ttl_seconds` (2592000, 30 days, at most a year; idle conversations expire), `memory_max_items` (100) and `memory_max_chars` (32768) kept for one chat, `max_open_actions` (50 per user, waiting or scheduled), `approval_ttl_seconds` (86400; how long an action waits for its approval), `actions_kept_seconds` (90 days after it ended), `messages_kept` (500 received messages per user), `calc_time_limit_seconds` (5; one call of a checked calculator) and `calc_memory_mb` (512; the memory its process may use), `notebook_max_records` (200 live notes per notebook) and `notebook_max_bytes` (32 KiB per notebook), and caps on what one file may expand to when it is read: `max_cells` (2,000,000 spreadsheet cells), `max_pdf_pages` (2000) and `max_unzipped_bytes` (512 MiB for an XLSX's unpacked parts); a file over a cap is refused, not read in part |
| `messaging`, `spreadsheet`, `schedule` | the services behind messages and sheets, and the scheduler's pace; see [Messages, sheets, schedules and conversation memory](#messages-sheets-schedules-and-conversation-memory) |
| `users[].device_key_env` | optional: the environment variable that holds the key of this user's own device (32 characters or more, as `kharness token` makes), for consent `device` |
| `allow_missing_permissions` | default `false`: a missing `<data_dir>/permissions.json` stops the process. `true` starts without it, and then every file is readable by admins only |
| `allow_state_reset` | default `false`: a state file that cannot be read stops the process (see [Restart and recovery](#restart-and-recovery)). `true` moves it aside, records a `state_reset` audit entry and starts from the seed |

Numbers are strict: `true` is not accepted where an integer is expected, and a string is not a number.

### File permissions

`<data_dir>/permissions.json` maps paths to `{"owner", "readers", "data_class"}`. Every key is relative to the files folder, `<data_dir>/files/`: the file `<data_dir>/files/boq/boq.xlsx` has the key `boq/boq.xlsx`, never `files/boq/boq.xlsx`. A key is a file (`boq/boq.xlsx`), a folder (`boq/` or `boq/**`, which cover everything below it at any depth; a key without a wildcard that names an existing folder, such as `boq`, is a folder rule too), or a glob (`boq/*.xlsx`, `*/boq.xlsx`, `**/boq*.xlsx`). Absolute paths, `..` and empty segments are rejected at load. These keys all cover the example's one file, and `tests/test_permissions.py` checks that every key in this block does:

```json
{
  "boq/boq.xlsx":   {"owner": "admin", "readers": ["group:finance"], "data_class": "internal"},
  "boq/":           {"owner": "admin", "readers": ["group:finance"], "data_class": "internal"},
  "boq/**":         {"owner": "admin", "readers": ["group:finance"], "data_class": "internal"},
  "boq/*.xlsx":     {"owner": "admin", "readers": ["group:finance"], "data_class": "internal"},
  "*/boq.xlsx":     {"owner": "admin", "readers": ["group:finance"], "data_class": "internal"},
  "**/boq*.xlsx":   {"owner": "admin", "readers": ["group:finance"], "data_class": "internal"}
}
```

When several rules cover a file, exactly one order decides which applies:

1. An exact file path beats every other rule.
2. Otherwise the rule whose longer literal folder prefix wins: the plain folder names before the first wildcard (`boq/` and `boq/*.xlsx` have the prefix `boq`; `*/boq.xlsx` and `**/boq*.xlsx` have none). A literal prefix therefore always beats a wildcard rule, however deep the wildcard rule reaches.
3. Among equal literal prefixes, the deeper rule wins (more folder segments), then the one with more literal folders, then the one whose file-name pattern has more literal characters (`boq/*.xlsx` beats `boq/`).
4. Rules that still tie are combined into the most restrictive outcome: only the readers every tied rule allows (`*` allows everyone), the highest data class among them, and the owner of the most restrictive rule.

- A file no rule covers is readable by admins only (deny by default) and is listed in `/api/admin/status` under `files_without_permission_rule`.
- An upload gets an exact rule for itself in the state directory (owner the uploader); shipped rules never apply under `uploads/`, so an upload without its rule is admin-only too.

### Shipped files vs runtime state

The harness never writes into `data_dir` or anywhere in the source tree. Everything it writes (audit log, uploads, conversations, approved formulas and kernels, formula drafts waiting for approval in `drafts.json`, permission changes, received messages, actions, conversation memory) goes to the state directory: `$KHARNESS_STATE_DIR` if set, else `state_dir` from the config, else `$XDG_STATE_HOME/kharness/<enterprise>` (default `~/.local/state/kharness/<enterprise>`). The image sets `KHARNESS_STATE_DIR=/var/lib/kharness`.

This is enforced, not just a convention: the config schema rejects a `state_dir` inside `data_dir`, and at start-up (config load and `Harness` itself) the resolved state directory, symlinks followed, is refused with an error if it is `data_dir` or anything below it, whichever of the three sources chose it. Every write goes under that state directory, so nothing is ever written inside `data_dir`; `tests/test_config_schema.py` runs a whole session (upload, formula draft and approval, restart) and checks that `data_dir` is byte-for-byte unchanged.

Schema history: release 0.1.0 (commit c8bb64c) wrote each state file as a bare list or object with no `schema_version` (schema version 1). Commit 083b5c7 introduced schema version 2; it was never released, and there is no 0.2 release. Every release from 0.3.0 on, this one included, reads versions 1 and 2 and writes version 2.

State files are JSON envelopes `{"schema_version": 2, "kind": ..., "items": [...]}` written atomically (temp file, fsync, rename). Older files (version 1, a bare list) are migrated on load, and the original is first copied to `<name>.v1.bak` (for example `formulas.json.v1.bak`); unknown fields are ignored, so a file from a newer harness can still be read (with a warning).

### Rolling back a release

Releases from 0.3.0 on write schema version 2, which release 0.1.0 cannot read. To go back to 0.1.0:

1. Stop the service.
2. With the newer release still installed, run `kharness migrate-state --config <config> --down`. It rewrites `formulas.json`, `kernels.json` and `permissions.json` as version 1 and keeps the version 2 file as `<name>.v2.bak`. The other state files are left as they are. `--down --from-backup` restores the `<name>.v1.bak` copies made at upgrade time instead, which loses everything approved since.
3. Release 0.1.0 always keeps its state in `<data_dir>/state/` (it has no `state_dir` setting): copy the files there, then start the old release. Releases from 0.3.0 on refuse a state directory inside `data_dir`, so when going forward again copy them back out to the newer release's state directory.

Release 0.1.0 has no checked calculators: `--down` stops and names the formula while one that runs a calculator is saved, so withdraw those first. Release 0.1.0 has no uploads overlay, so upload permission rules are not carried back; uploaded files are then covered by the shipped rules only. Going forward again needs nothing: the next start migrates the files (and backs them up) as above.

### Restart and recovery

- **Restart**: the process reloads formulas, kernels and permission changes from the state directory, re-verifies every kernel against the current formulas (a kernel that no longer passes is flagged and audited) and continues the audit chain.
- **Corrupt state file**: the process refuses to start and names the file, so approved formulas, kernels or drafts are never silently replaced by the seed. Fix or restore the file and restart. To start over instead, set `allow_state_reset: true`: the file is moved aside to `<name>.corrupt-<time>-<pid>`, a `state_reset` entry is written to the audit log, and the shipped seed is used.
- **Torn audit line** (a crash mid-write): the partial final line is moved to `audit.jsonl.torn-<time>-<pid>`, an `audit_recovered` entry recording its size and hash is appended, and `/api/admin/status` reports the recovery. Earlier entries are never dropped. `kharness verify-audit` checks the chain at any time; any other break in the chain is reported as tampering, not repaired.
- **Audit anchor mismatch**: the log is shorter than, or its head differs from, `audit.jsonl.anchor`. The process keeps serving and appending, freezes the anchor, logs an error and reports it in `/api/admin/status` (`audit.tail_error`); `verify-audit` fails. Restore the log from a backup.

### What the audit log detects

Each entry carries the hash of the previous one, so editing, inserting, reordering or deleting an entry in the middle breaks the chain. Deleting entries from the end leaves a valid shorter chain, so every append also writes the entry count and head hash to `audit.jsonl.anchor` (atomically); `verify-audit` and the start-up check fail when the log does not reach the anchored head. `/api/admin/status` shows the anchor.

Out of scope: someone who can write the state directory can rewrite the log and the anchor together, or delete both; nothing on the same disk can prove otherwise. For that, ship the log or the anchor somewhere the service cannot write (a log service, object storage with object lock).

### What the exit check verifies

Every figure in an answer must be followed by a `[[src:...]]`, `[[calc:...]]`, `[[own:...]]` or `[[assume:...]]` tag this session produced, for a file the user may still read, whose value matches within half a unit of the figure's last written digit (`25.4%` matches 25.35 up to 25.45); otherwise the figure is removed. Exempt, so not checked: figures the question itself contains (defined exactly below), ISO dates and year-months, period labels (Q3, H1, FY2026), ordinals (3rd), list numbering 1, 2, 3 at line starts, and identifiers that appear in a pointer or file id the session saw.

**The model's own figures.** Two tools give a figure a source where the files and the registered formulas have none:

| Tool | For | Tag | In the answer | Source record |
| --- | --- | --- | --- | --- |
| `work_out` | arithmetic or a unit change no registered formula covers | `[[own:ID]]` | `[1] (own working)` | the expression, its inputs, the result and what it rests on |
| `assume` | a general factor, norm or fact, never this company's own quantities, prices, dates, names or terms | `[[assume:ID]]` | `[1] (assumed)` | what is assumed, its value and the reason |

Each input of `work_out` is checked like a figure of an answer: its value matches the source named with it, or the question states it. One that does not goes back to the model with the reason, and the turn goes on. The expression must use at least one input, and a number written in the expression itself is shown to the user, not checked. The result rests on the weakest of its inputs: a file or a user's choice, then a formula, then own working, then an assumption. A figure that is assumed, or worked out from an assumption, is refused in a message, a reminder or a sheet: the tags are taken out there, so nothing would mark it. Whether an assumption is about this company is the model's judgment; code does not decide it.

**Scaled figures** are compared at full magnitude only: `2.1 billion` matches 2,100,000,000, never 2.1. The scales are exactly these:

| Written | Scale | Where |
| --- | --- | --- |
| `thousand`, `thousands` | 1e3 | as a word after the figure, any letter case |
| `million`, `millions`, `mn`, `mln`, `mio` (also `Mio`) | 1e6 | as a word, any letter case |
| `billion`, `billions`, `bn`, `bln` | 1e9 | as a word, any letter case |
| `trillion`, `trillions`, `tn` | 1e12 | as a word, any letter case |
| `lakh`, `lakhs` | 1e5 | as a word, any letter case |
| `crore`, `crores` | 1e7 | as a word, any letter case |
| `k`, `K` | 1e3 | glued to the figure (`1.2k`) or next to a currency |
| `M` | 1e6 | glued to the figure (`3M`) or next to a currency |
| `B` | 1e9 | glued to the figure (`2B`) or next to a currency |
| `MM`, `m`, `b` | 1e6, 1e6, 1e9 | only next to a currency code or symbol (`USD 5MM`, `$5m`, `5MM USD`, `EUR 2b`) |
| `L`, `lac`, `lacs` (any case for `lac`) | 1e5 (lakh) | only next to a currency code or symbol (`INR 5 L`, `₹5L`, `INR 5 lac`) |
| `Cr`, `cr`, `CR` | 1e7 (crore) | only next to a currency code or symbol (`INR 2 Cr`, `₹2Cr`) |

Number words take the same scales (`two lakh`, `twelve thousand`). Lower-case `mm` is millimetres, a spaced `5 m` is five metres and a spaced `5 L` with no currency is five litres.

**Currencies.** A three-letter code is a currency only when it is an ISO 4217 code; the list ships in the package (`kharness/iso4217.py`), so `ABC-123` is an identifier, never currency `ABC` with the figure -123. The symbols are `US$`, `$`, `€`, `£`, `¥` and `₹`.

**Fail closed.** A word glued to a figure, or directly after it, must be one of those scales, a known unit or currency, or (when spaced) a plain word that cannot be a scale such as `in` or `for`. Anything else (`5 Cr` or `5MM` with no currency, a glued `2b`, `5m` or `5L` with no currency, `5 lacs` with no currency) makes the figure unverifiable: it never matches a source and is removed, and the removal reason starts `cannot be verified:` and names the word.

**Ratios and percents.** A figure with a percent sign or word (`%`, `percent`, `per cent`) is compared in exactly one way, decided by the value it cites:

| The cited value | `%` figure must equal | bare figure must equal | example for 0.25 / 25 |
| --- | --- | --- | --- |
| a formula result whose output unit is `ratio`, `fraction`, `proportion` or `decimal`, or a cell whose column header names one of these | value × 100 | value | 0.25: `25%` or `0.25`; never `0.25%` or `25` |
| a spreadsheet cell displayed as a percent: an XLSX number format with an unquoted `%` (`0%`, `0.0%`) | value × 100 | value | 0.25: `25%` or `0.25`; never `0.25%` or `25` |
| a formula result whose output unit names percent (`%`, `percent`, `pct`, `pp`), or a cell (CSV, TSV, or XLSX without a percent number format) whose column header has a `%` sign (`Margin %`, `Growth (%)`) or names `percent`, `pct` or `pp` | value | value | 12.5: `12.5%`; never `1250%` or `0.125%` |
| a value of any other named unit (`EUR`, `kg`) | never | value | |
| a value with no unit | value | value | |

The catalogue records each cell's display: `read_rows` returns `"display": "percent"` on a cell whose XLSX number format shows it as a percent (the stored fraction × 100). A `%` in a column header is a unit, not a display format: the cell holds the percent as written. A `%` that is quoted or escaped in an XLSX number format (`0"%"`) is a literal character and does not mark the cell.

**Figures from the question.** A figure in the answer is exempt when the question contains the same numeric value at the same magnitude (scale applied: `2.1 billion` and `2,100,000,000` are the same, `5` and `5 million` are not; `-5` is not `5`). A currency or unit (including `%`) must also match only when both the question's figure and the answer's figure carry one: `1,200 EUR` never restates `1,200 USD`, but `1,200 EUR` restates `1,200 units` or a bare `1,200`. Plain trailing words (nouns) do not matter: `5 sites` restates `5 projects`, and count words (`units`, `items`, `people`, `staff`, `pieces`) are nouns, not units. A figure whose magnitude is unknown (a scale-like word, such as `5 Cr` with no currency) is exempt only when the question states it in exactly the same words.

**Vague quantities** are found but never verified, so they are always removed with a reason that starts `cannot be verified`: vulgar fractions (`½`, `3⁄4`), fraction words (`a quarter`, `two thirds`, `half of`), dozens (`a dozen`), multiplier words (`doubled`, `tripled`, `twofold`) and Roman numerals stated as a quantity (next to a currency or a scale, as in `XII million`).

**Not checked.** The check covers the forms above. An amount written in any other way (`a couple of`, `several`, `most of`) is not a figure to it, is not removed and is not verified.

A crash during a state write leaves the previous file intact (the rename is atomic).

## Model notebook

The model keeps notes through four tools, each with a `scope`: `save_note`, `update_note` (replaces the whole record), `delete_note` (soft: the record stays on disk marked deleted) and `list_notes` (`permanent`, `chat` or `both`). The model decides what to note; the code only checks each write and refuses it with a plain reason.

| Scope | Belongs to | Ends |
| --- | --- | --- |
| `permanent` | the deployment (`enterprise_name` is the project) and the signed-in user | only when a note is deleted |
| `chat` | one conversation of that user | when the chat is ended (`DELETE /api/conversations/{id}`), expires or is evicted; when its first question fails; when its user loses a group or the admin flag, or is disabled |

A record is `{id, scope, type, content, created_turn, updated_turn}` plus `deleted` and the data classes and files the writing turn had been shown. Types and their fields: `user_correction {correction}`, `preference {preference}`, `verified_fact {fact, document}`, `source_note {figure_kind, document, location}` (where a kind of figure lives, never its value) and `user_choice {subject, chosen, chosen_source, over: [{value, source}]}`. A `document` must name a file the user can read and is stored as its path. `user_correction`, `verified_fact` and `source_note` refuse any digit outside the document name. The turn id, the user and the project come from the conversation; a tool call that sets them is refused as an unknown argument. Each scope holds at most `notebook_max_records` live notes and `notebook_max_bytes` bytes.

At the start of every turn the live notes of both scopes go to the model as a second system message, "Your notebook", after the fixed instructions, so the instructions stay a stable prefix. Notes carry the data classes and the files of the turns that wrote them, so a turn that sees them goes only to models allowed those classes and the class each of those files has now. A note that no configured model may receive is left out, and the model is told how many are. Only a `user_choice` is evidence: an answer may state its chosen figure with `[[note:ID]]`, and the exit check keeps it only when the value matches. A `user_choice` is saved or updated only when `chosen` states a figure and every figure in `chosen` and in each `over` value matches, by the exit check's figure matcher, a figure in the user's own messages of that chat or in an answer that chat already showed after its exit check; anything else is refused and the refusal is audited, so the model cannot mint evidence for its own answer. A stored choice is not re-checked when a later chat cites it. A figure tagged with any other note is removed. Saves, updates, deletes, refusals and cleared chat notebooks go to the audit log. The notebooks are JSON state files in the state directory's `notebook/` folder, one per project and user (permanent) and one per conversation (chat), fit for a single instance. Expired conversations are cleared before every notebook read, so `GET /api/notebook` never shows the chat notes of a chat that idled past `conversation_ttl_seconds`. The permanent notebook is keyed by the project name (`enterprise_name`) and the user. A notebook file whose stored project or user differs from its key is refused, never served. After `enterprise_name` changes, notebooks under the earlier name are not read; the service logs a warning at start with their count, and `kharness rekey-notebook --config harness.json --from "<earlier name>"` moves them to the current name (it refuses if any user already has a notebook under the current name).

## Messages, sheets, schedules and conversation memory

Nine tools the model has beside the files. Each is declared once in `kharness/doors.py`; the schema the model sees and the schema its result is checked against are generated from that, and are the same for every company, question and provider. Which service stands behind a tool is one setting. A tool whose service is not configured is not offered.

| Capability | Tools | Setting |
| --- | --- | --- |
| Conversation memory | `write_memory`, `read_memory` | none (sizes: `limits.memory_max_items`, `memory_max_chars`) |
| Scheduler | `schedule_step`, `list_actions`, `cancel_action` | `schedule` (optional) |
| Messages | `read_messages`, `send_message` | `messaging.provider`: `whatsapp_cloud` |
| Spreadsheets | `read_sheet`, `write_sheet` | `spreadsheet.provider`: `google_sheets` |

**One contract** (`kharness/contract.py`). Every result has a `status` and either `spans` (each cell or message with the pointer an answer cites) or `no_span`, the reason there is none:

| Status | |
| --- | --- |
| `OK` | it happened. For a message: the service took it, not that it was delivered or read |
| `DENIED` | a policy said no: the destination, the user's rights, a data class, or consent that is missing |
| `UNSUPPORTED` | nothing stands behind it: no provider, or a missing setting, which `reason` names |
| `INVALID` | the arguments cannot be carried out |
| `FAILED` | it was tried and did not happen |
| `UNKNOWN` | it was tried and nobody can tell whether it happened; it is never repeated by itself |

Every execution leaves one trace event in the audit log and in the answer's trace: the call, its arguments, its result, when and how long, and the consent it ran under.

**The way out** (`kharness/egress.py`). A message, a written row and a scheduled step are *actions*, one state file each. The order is always: check the arguments, the allowlist, every figure and the data classes; ask for consent where the policy says so, showing what will be done; check again just before; mark it started; call the service once. A refusal is an `egress_denied` row in the audit log.

- Consent is `none`, `user` or `device`. `user`: the person the model works for approves it on the page or through the API. `device`: only with a proof made on that person's own device, an HMAC-SHA256 of the action's id and digest under a key kept on that device and, to check it, in the server's variable `users[].device_key_env`; the key itself is never sent. The page makes the proof (it needs https or localhost), and so does `kharness device-proof`. An approval names the digest of what was shown, so nothing else can be carried out under it.
- Figures in an outgoing text, and numbers written to a sheet, need the same verified source as in an answer, and may be rounded as one may in an answer. What will be written is shown exactly.
- A write is never repeated. Reads are retried a few times. When a service does not answer a write, the action ends `unknown` and its user is told.
- An action rests on files. If its user may no longer read one, or a data class was raised above what the provider may receive, it is refused when it is due.

**Messages.** Only the config's `destinations` can be written to, and only the config's `senders` are listened to, each as the user it names. A delivery must carry the service's signature. A received message is kept once and read by the model as data; it starts nothing by itself. An attachment goes through the ordinary upload: read in full, given `inbound_data_class` and its owner, or refused with the reason kept.

**Sheets.** Only the config's `sheets`, with the columns and types it gives; the header is compared before every use. A change always needs its user's approval of a cell-by-cell before and after, and a row that changed meanwhile is not overwritten, and neither is anything once the config's columns changed after the approval was shown. What was written is read back; an answer cites a written cell as it stands when it is asked about. A sheet counts like a file behind an answer, a memory or an action: whoever may no longer read it no longer sees them.

**Schedules.** A step is `remind`, `send_message` or `write_sheet` at a time. The running server carries it out, without a model. The same step at the same time in a chat is one step. When the checks before a step cannot be made, they are tried again up to `max_attempts` times; the step itself runs once. A step found more than `max_late_seconds` after its time is missed, and says so.

**Conversation memory.** For one chat; it ends with the chat. Each item has its provenance (`user_stated`, `from_source`, `model_inference`), its retention, and the data classes and files its turn had seen, which every turn that reads it takes on. A memory is never a source: a figure is kept only with the pointer of the file it was read from, and is shown again only while the file still says so.

```json
"messaging": {
  "provider": "whatsapp_cloud",
  "settings": {
    "base_url": "https://graph.facebook.com",
    "api_version": "v23.0",
    "phone_number_id": "100200300400500",
    "access_token_env": "WHATSAPP_TOKEN",
    "app_secret_env": "WHATSAPP_APP_SECRET",
    "verify_token_env": "WHATSAPP_VERIFY_TOKEN"
  },
  "destinations": [{"name": "site-team", "address": "+15550100001", "groups": ["operations"]}],
  "senders": [{"address": "+15550100003", "user": "admin"}],
  "consent": "user",
  "data_classes": ["public", "internal"],
  "inbound_data_class": "internal"
},
"spreadsheet": {
  "provider": "google_sheets",
  "settings": {
    "base_url": "https://sheets.googleapis.com",
    "token_url": "https://oauth2.googleapis.com/token",
    "client_id_env": "GOOGLE_CLIENT_ID",
    "client_secret_env": "GOOGLE_CLIENT_SECRET",
    "refresh_token_env": "GOOGLE_REFRESH_TOKEN"
  },
  "sheets": [{
    "name": "register",
    "target": "SPREADSHEET_ID/Tab name",
    "columns": [{"name": "item", "type": "text"}, {"name": "amount", "type": "number"}],
    "groups": ["finance"],
    "data_class": "internal"
  }],
  "consent": "user"
},
"schedule": {"poll_seconds": 5, "max_attempts": 3, "retry_seconds": 60, "max_late_seconds": 86400}
```

The `*_env` settings name environment variables; a secret is never written in the config. A missing one stops the start and is named. Set the service's webhook to `https://<host>/api/messaging/webhook`; it must be able to reach that address, which the AWS deploy's `KHARNESS_ALLOWED_CIDR` may prevent.

Limits to know:

- The two provider modules are tested against a stand-in that speaks the services' documented HTTP. No live WhatsApp or Google account has been used with them yet.
- WhatsApp takes a free text only within 24 hours of the other side's last message; after that it wants an approved template, which `send_message` does not send. Delivery receipts are not kept.
- A date is written to Google Sheets as the text `YYYY-MM-DD`, and a text is never read as a formula.
- Between the last look at a row and the write there is a moment in which somebody else could change it; the service offers no lock for it.
- A schedule is one step at one time; there is no recurrence. It needs a running server. A step stays scheduled when its chat is deleted: cancel it on the page if it is no longer wanted.
- A memory cannot be taken back by itself: it goes at its date or with its chat.
- The trace holds the first 2000 characters of a result. It is in the audit log, which grows and is never trimmed.
- `kharness restore` ends actions that were open in the backup as `unknown`, so none is carried out a second time; they can be asked for again. A state directory put back any other way (a disk snapshot) has no such protection.

A new service is one module in `kharness/providers/` that implements `MessagingProvider` or `SheetProvider` (`base.py`) and one line in the registry. `tests/test_conformance.py` fails for a declared tool without a recorded round trip.

## Drawing reader

Python cuts the image, a vision model reads the text, Python and the kernels do the math. `kharness/drawings.py` renders one zone of a PDF page to PNG (pypdfium2, permissive licence), sends it to the vision model the config declares with an instruction to return only `{"extracted_items": [{"text", "type": "dimension" | "label" | "note", "confidence": "high" | "low" | "unreadable"}]}` (`response_format: json_object`), and holds the reply strictly to that shape: anything else is a `malformed_reply` failure, never a silent default. On an error or a malformed reply it tries each fallback model in order; the result and the audit record name the provider, the endpoint and the model that actually answered, plus every failed attempt.

Every item is then checked against the PDF's own text layer inside the same zone: each number in it must be present there, or the item is `unconfirmed` (with the missing numbers listed); an item with no number is checked word by word; items the model marked `unreadable` are kept and flagged. Numbers are compared as values under one declared rule: `.` and `,` are separators, either all grouping thousands (three-digit groups) or the last one the decimal mark, so `3,400` can be 3400 or 3.4 and `1.234,5` is 1234.5; a value also matches a text-layer value times any factor in `unit_scales` (default `[1, 1000]`: the same length in metres and in millimetres). The factor works both ways: a millimetre reading confirms against metres in the text layer and a metre reading against millimetres; a factor that is not declared never matches. This is deliberately generous on small numbers: with `[1, 1000]`, a bare `3` anywhere in the zone (a grid label, say) confirms a reading of `3000` or `0.003`, so cut zones tight around the dimension you mean to use, or declare `unit_scales: [1]` when a drawing uses one unit throughout. An item with neither a number nor a word (a lone symbol) is always `unconfirmed`: nothing in a text layer can vouch for it. A scanned page with no text layer confirms nothing (`text_layer_chars` is 0). Only `confirmed` numbers should feed a kernel.

Zones are `x0,y0,x1,y1` in PDF points from the top-left corner of the page as displayed (after the page's own rotation); pages count from 1. The drawing's data class must be one the vision provider may receive (the API uses the file's class from `permissions.json`; the CLI takes `--data-class`, default `internal`), and the vision provider must be in `allowed_providers`.

```json
"vision": {
  "provider": "deepseek",
  "base_url": "https://api.deepseek.com/v1",
  "api_key_env": "DEEPSEEK_API_KEY",
  "model": "deepseek-v4-flash-vision-exp",
  "fallback_models": ["deepseek-flash"],
  "data_classes": ["public", "internal"],
  "render_scale": 4,
  "timeout_s": 120,
  "max_zone_pixels": 16000000,
  "unit_scales": [1, 1000]
}
```

`api_key_env` names the environment variable that holds the key (never the key); a vision section without it, with a model listed twice, or with `unit_scales` lacking 1 fails at boot. The endpoint must speak the OpenAI chat-completions format with `image_url` content parts. `max_output_tokens` (default 4096) caps the reply.

## HTTP API

| Route | |
| --- | --- |
| `GET /api/health` | liveness: 200 while the process serves, with `ok` and `ready`; a signed-in caller also gets the file count, the models and which providers have a key |
| `GET /api/ready` | readiness: 200 when an orchestrator model has a key and an allowed provider, else 503; the body is `{"ready": ...}`, and only a signed-in caller gets the reason and the providers |
| `GET /api/me` | the signed-in user |
| `GET /api/files`, `POST /api/files` | list files; upload (413 over the size cap, 400 for an unknown data class, a bad name or a group you are not in, 422 for a file that cannot be read in full, is another kind of file than its name says, or holds no text or data). Text files are read as UTF-8, UTF-16 with a byte-order mark, or else Windows-1252 (with a warning). A file of the same name is replaced only after the new one has been read in full |
| `PUT /api/files/{id}` | new content for an uploaded file; its name, sharing and data class stay (422 and nothing changes when it cannot be read) |
| `PATCH /api/files/{id}`, `DELETE /api/files/{id}` | `{"data_class", "share_groups"}`: the file's whole new access; delete it for everyone. Only an upload's owner or an admin may (403); shipped files never change |
| `GET /api/kernels`, `POST /api/kernels/{name}/approve`, `.../retire` | kernels |
| `GET /api/formulas`, `POST /api/formulas/drafts/{id}/approve` | formulas; only a draft's owner may approve it |
| `POST /api/formulas/review`, `POST /api/admin/formulas` | admin: clear near-duplicates; publish an enterprise formula (re-verifies dependent kernels and flags any that fail; 400 when another enterprise formula's test cases would fail) |
| `POST /api/admin/knowledge` | admin: check files of formulas and kernels (multipart `files`), and with `publish=true` put them in use, whole or not at all; see [Loading formulas and kernels](#loading-formulas-and-kernels) |
| `GET /api/admin/knowledge`, `.../export` | admin: every enterprise formula and every domain and enterprise kernel, in any status; what is published now, as one file that can be loaded again |
| `POST /api/admin/formulas/{name}/withdraw`, `POST /api/admin/kernels/{layer}/{name}/withdraw` | admin: take one out of use (400 while another enterprise formula calls it); publishing it again brings it back |
| `GET /api/conversations`, `GET /api/conversations/{id}`, `DELETE /api/conversations/{id}` | the user's own chats, last used first; one chat with every turn as it was shown (404 when it is not theirs); end a chat (its history and chat notebook are deleted) |
| `GET /api/notebook?conversation_id=` | the user's live notes of both scopes |
| `POST /api/ask` | ask (413 over the length cap, 429 over the per-user rate limit, 409 policy refusal, 502 when every provider failed) |
| `GET /api/actions` | the user's own outward actions and scheduled steps, newest first: what each would do or did, its state, consent level and digest |
| `POST /api/actions/{id}/decide` | `{"approve": true or false, "device_proof"}`: the user's own answer to an action that waits (404 when it does not wait for them, 403 when this approval does not count) |
| `POST /api/actions/{id}/cancel` | cancel one that waits or is scheduled |
| `GET`, `POST /api/messaging/webhook` | for the messaging service only: its set-up check, and its signed deliveries (403 unsigned, 503 with no service configured) |
| `POST /api/drawings/read` | read one zone of a catalogued PDF the user may read: `{"file", "page", "zone": [x0, y0, x1, y1], "name"}` (404 for a file the user cannot read, 400 for a bad page or zone, 409 when the file's data class may not go to the vision provider, 502 when every vision model failed, 503 with no vision section); every attempt is audited: `drawing_read`, `drawing_read_failed`, or `drawing_read_refused` with the reason when the file, its type (only `.pdf` is opened), its data class, the page or the zone stopped the read before any model was asked |
| `GET /api/admin/users`, `POST /api/admin/users` | admin: everyone, with the ids and expiry of their tokens; add a person: `{"id", "name", "groups", "admin", "expires"}`. The answer holds their first token, shown this once (409 when the id is taken) |
| `PATCH /api/admin/users/{id}` | admin: change `name`, `groups`, `admin` or `disabled` (409 for a config user's fields other than `disabled`, and for a change after which no admin could sign in) |
| `POST /api/admin/users/{id}/tokens`, `DELETE /api/admin/users/{id}/tokens/{token}` | admin: issue one more token (optional `expires`), shown this once; revoke one by its id |
| `GET /api/audit`, `GET /api/admin/status` | audit tail (an admin sees everyone's, a user their own); admin status (audit chain and anchor, recovery, flagged kernels, files without a permission rule, versions) |

Every response carries `Content-Security-Policy` (no inline script or style except the page's own blocks, by hash; no framing), `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY` and `Referrer-Policy: no-referrer`; `Strict-Transport-Security` is added only when the request came over HTTPS (directly or, at the load balancer, by `X-Forwarded-Proto`).

An answer from `/api/ask` says how the model finished. A model that declines gets the reply `This question was not answered: the model declined to answer it.` (the answer counts as declined). A reply cut off at the output-token limit is never acted on: tool calls in it are not run, the model is asked to finish, and if the final answer is still cut off it carries `missing_note` saying part of it may be missing. Each turn of a conversation remembers the data classes it read, so a later turn goes only to models allowed every class the conversation has seen.

Chats are saved as each turn ends, one file each under `conversations/` in the state directory, so a page refresh or a restart keeps them. The chat routes serve a chat to its user alone. The audit log is separate: it holds every question and answer, and an admin reads it. Each turn also remembers the files behind its answer, including those behind the earlier turns it was written from. When the user may no longer read one of them, or it is gone, the answer is hidden (`"hidden": true`, with the question only), also in the user's own view of the audit log, and is no longer replayed to a model; it returns if the access does. A note the model saved is not hidden, nor is an answer in another chat that rests on such a note. A chat deleted while an answer is on its way stays deleted.

Malformed requests, including formulas too long or too deeply nested to evaluate, get 4xx answers. An unexpected error returns 500 with `{"detail": "internal error", "request_id": ...}` and is logged with its traceback under that id.

When every approved model fails, `/api/ask` returns 502 with `{"detail": {"message": ..., "failures": [{"provider", "model", "kind", "status", "reason"}]}}`. Each failure and each fallback is also logged (`provider call failed`, with provider, model, kind, status, a reason cut to 200 characters with API keys and bearer tokens redacted, and what happens next). Every request is logged as one JSON line with `request_id` (from `X-Request-ID` when given, and echoed back), `user`, `method`, `route`, `status`, `latency_ms` and `error` when there was one.

### Loading formulas and kernels

The admin page (`/admin`, linked from the chat page for admins) and `POST /api/admin/knowledge` take JSON files. A file is a list of formulas and kernels, one of them, or `{"formulas": [...], "kernels": [...]}`, in the format of `example/data/formulas.json` and `example/data/kernels/enterprise/*.json`:

```json
{
  "formulas": [{
    "name": "gross_margin", "quantity": "gross_margin", "unit": "ratio",
    "inputs": [{"name": "revenue", "unit": "USD", "min": 0}, {"name": "cost", "unit": "USD"}],
    "expression": "(revenue - cost) / revenue",
    "tests": [{"inputs": {"revenue": 100, "cost": 60}, "expected": 0.4}],
    "source": "Finance policy, section 2"
  }],
  "kernels": [{
    "name": "margin_by_region", "layer": "enterprise",
    "purpose": "Gross margin of one region", "when_to_use": "margin questions about a region",
    "steps": ["read the region's revenue and cost", "call enterprise.gross_margin"],
    "examples": [{"formula": "enterprise.gross_margin", "inputs": {"revenue": 200, "cost": 150}, "expected": 0.25}]
  }]
}
```

A formula is either an `expression` as above or a [checked calculator](#checked-calculators). The files are tried on a copy first: every formula's test cases and every kernel's worked examples run, formulas in the order they need each other. The answer lists each one as new, changed, unchanged or an error, with the kernels and the users' formulas the change would stop. With one error nothing is published. A user's formula that takes the same inputs as a newly published one waits for the admin's review, once: the review compares it with every company formula that takes those inputs, and after it is approved, neither a restart nor a new version of the company's formula asks again. A change that would break the test cases of another published formula is an error, until a corrected version of that one is loaded with it.

**A kernel of practice.** A kernel with `steps` and no `examples` says how a job is done: which source wins, in what order the work goes, what is never guessed.

```json
{"name": "which_copy_wins", "layer": "enterprise",
 "purpose": "Which of two copies is taken when they differ", "when_to_use": "two files give one figure differently",
 "steps": ["Take the signed copy over the draft.", "Say that the draft differs.", "Never guess a figure neither holds."],
 "examples": []}
```

It may name no formula. A step names a formula when it writes its full name (`enterprise.gross_margin`), or its short name the way a name is written and a word is not: with an underscore in it, between backticks, or followed by a bracket. A short name that is also an ordinary word ("margin") names nothing by standing in a sentence. A kernel that names a formula needs a worked example that runs it, as before; a practice that comes to name one, because a formula of that name is published later, stops being used until it has the example, and the load says so before anything is published. The kernel index (`GET /api/kernels`, and what the model is shown) gives each kernel's `kind`: `worked` or `practice`. A practice gives the model no figure: every figure in an answer still needs its own source.

**How long an expression may be.** 2000 characters and 100 levels of nesting. An expression past either is refused, and the error says which limit and by how much: `expression is longer than 2000 characters: it has 4868, 2868 over the limit`. The limits do not move: a formula past them is written as a [checked calculator](#checked-calculators).

### Checked calculators

A formula whose working is more than one expression can be a Python function of the company's own. It is the same record as any formula, with `calculator` in place of `expression`, and it gives one result:

```json
{"name": "area", "quantity": "area", "unit": "m2",
 "inputs": [{"name": "width", "unit": "m", "min": 0}, {"name": "height", "unit": "m", "min": 0}],
 "calculator": {"file": "calculators/surface.py", "function": "measure", "result": "area"},
 "tests": [{"inputs": {"width": 3, "height": 4}, "expected": 12, "tolerance": 0.005}],
 "source": "Calculation note 4"}
```

```python
# data/calculators/surface.py
def measure(width, height):
    return {"area": width * height, "border": 2 * (width + height)}
```

The function takes the formula's inputs by name and returns an object of `{result name: number}`. A formula has an expression or a calculator, never both. Several results of one function are several formulas that name the same function and a different `result`; for the same inputs the function runs once.

**Where the code comes from.** Only from `calculators/` in the data folder, as it is on disk when the server starts, with every file's sha256 in `calculators.lock.json` beside it. The lock file is written by a command, never by the page or the API:

```
kharness lock-calculators --config harness.json
```

A file under `calculators/` that is not listed, a listed file that is missing, and a file that differs from its hash each stop the start, with the file's name (`kharness check-config` reports the same). So the order is: put the file on disk, read it, lock it, restart, then load its formulas (in `data/formulas.json` for a first start, or on the admin page). `POST /api/admin/knowledge` and `POST /api/admin/formulas` refuse a formula whose `calculator` names a file that was not locked on disk at the start. No request carries code, and neither does the model: it cannot propose a calculator formula, and nothing it sends is run as code.

**How it runs.** In a child process, never in the server's own: `python -I -S -B kharness/calc_child.py <file> <function>`, with no environment variables, in an empty folder that is deleted afterwards. The inputs are checked against their declared units and ranges first, exactly as for an expression. The child drops what it does not need before it reads the company's file: at most `calc_memory_mb` of memory, `calc_time_limit_seconds` of time, no file with anything in it and, where the kernel has Landlock, no change to any folder but its own and no TCP connection (`GET /api/admin/status` shows `calculators.confined`). It checks that the file is the one that was locked, calls the function and writes one JSON object back. The server takes the named result and checks it is a finite number within the allowed magnitude. A timeout, a crash, an error raised by the function and a result that is not a number each come back to the model as a failed call with the reason, like any failed `call_formula`.

**More than numbers.** An input of a calculator formula may be a choice or a list, where an expression takes numbers only:

```json
"inputs": [{"name": "service", "choices": ["standard", "express"]},
           {"name": "parcels", "list_of": [{"name": "weight", "unit": "kg", "min": 0}, {"name": "length", "unit": "m"}]},
           {"name": "distance", "unit": "km", "min": 0}]
```

A choice is one of the texts listed. A list holds any number of items (1000 at most), each with exactly the fields named, and a field is a number in a unit, with its range, or a choice. The function receives the choice as a text and the list as a list of objects. In a test case and in a kernel's example they are written plainly: `{"service": "express", "parcels": [{"weight": 12, "length": 0.5}], "distance": 6}`. In a call the model gives a number as `{value, unit}`, a choice as `{value}` and a list as `{value: [{field: {value, unit}}, ...]}`. A choice outside the list, an item with a field missing or one too many, and a field with the wrong unit or out of its range are refused before the child starts, with the input's name (`input parcels[2].weight has unit 'g', expected 'kg'`). The audit record of the turn and the source shown for the `[[calc:ID]]` tag carry the choice and the list as they were given. The formula index shows each input with its `unit`, its `choices` or its `list_of`.

**Tests are the gate.** A calculator formula with no test case is refused. Its test cases run through the child process whenever it is loaded; one that fails stops a shipped `formulas.json` from loading, with the formula's name, and makes an upload an error.

**For the model nothing changes:** `call_formula` with the same arguments, the same call id and the same `[[calc:ID]]` tag. The formula index (`GET /api/formulas`) shows `"kind": "calculator"` or `"expression"`. An expression cannot call a calculator formula; the model calls it by itself.

A calculator may import the standard library and the packages the image installs (`requirements.lock`). A company that needs another package builds its own image on top and installs it there. A calculator is a function of its inputs alone: the same file, function and inputs are run once and the results remembered until the next start.

## People and tokens

An admin manages people in the page's People block, or through `/api/admin/users`, with no restart: add a person with their groups, change groups and the admin flag, disable and enable, issue and revoke tokens. A change counts from the person's next request, and each one is in the audit log. Whoever loses a group or the admin flag, or is disabled, also loses their saved chats, for good, and the notes kept in them, whose earlier answers may rest on what they can no longer read.

- The users of the config stay in the config: their name, groups and admin flag change there. At run time they can be disabled, and given or denied tokens. If an added person's id later appears in the config, the config takes them over: taken out of it again, they are gone, though a token issued at run time works while they are in it.
- A person is disabled, not deleted, because their files, notes and formulas belong to their id. Do not give an old id to a new person. Enabling someone brings back their tokens that were not revoked.
- A token is shown once, when it is issued. Only its hash is kept.
- A change that would leave no admin able to sign in is refused. If every admin token has expired all the same, add an admin with a new id to the config and restart.
- The changes are in `users.json` in the state directory. If that file is unreadable the server does not start, also under `allow_state_reset`, because without it everyone who was disabled could sign in again. An older release does not know the file and lets everyone in the config sign in: before going back to one, put the changes in the config. `check-config` knows added people, who may own files in `permissions.json`, only where it finds the state directory.

## Run it in Docker

```
docker buildx build --provenance=false --sbom=false --build-arg SOURCE_DATE_EPOCH=$(git log -1 --format=%ct) \
  --output type=docker,name=kharness,rewrite-timestamp=true .
docker run --read-only --cap-drop ALL --tmpfs /tmp:mode=1777 -p 8080:8080 -v kharness-state:/var/lib/kharness \
  -v "$PWD/example/data:/app/example/data:ro" \
  -e KHARNESS_ADMIN_TOKEN_SHA256=<hash> -e ANTHROPIC_API_KEY=... kharness
```

The image holds no data by default: mount the data directory the config names (`deploy/harness.json` reads
`/app/example/data`), read-only, as above. A build with `--build-arg EXAMPLE_DATA=include` copies `example/` into the
image instead; CI's image job builds that way because the image a deploy would push serves the BOQ example, and
`scripts/check_image.py` refuses a Dockerfile whose runtime stage copies a data directory from the build context or
whose data staging defaults to anything but `exclude`.

The container runs as uid 10001 and keeps state in `/var/lib/kharness`; mount a volume there to keep it across restarts. Its `HEALTHCHECK` uses `/api/health`. It needs no writable root filesystem and no Linux capability: run it `--read-only --cap-drop ALL` with `/tmp` (scratch) and `/var/lib/kharness` (state) as its only writable mounts. CI runs the image this way, and the CloudFormation task definition declares the same: `ReadonlyRootFilesystem: true`, `LinuxParameters: Capabilities: Drop: [ALL]`, and a task-local `tmp` volume on `/tmp` next to the EFS state volume (`tests/test_container_hardening.py` checks both).

The build has two stages: the builder installs setuptools from `requirements-build.lock`, builds the wheel and records its hash, and installs the runtime lock plus that wheel into a separate prefix; the runtime image gets only that prefix, and pip, setuptools and wheel are removed from it, so no build or packaging tool ships. `scripts/check_image.py` checks the Dockerfile, read the way Docker reads it (a `\` line continuation joins across empty, whitespace-only and comment lines; the body lines of every `RUN`, `COPY` and `ADD` heredoc are never instructions, so a `USER` or `FROM` line inside a heredoc counts for nothing): every `FROM` pinned by an `@sha256:` digest, with `ARG` defaults substituted and earlier stages and `scratch` exempt; numeric non-root `USER` in the final stage; `--require-hashes` on every `pip install` in every stage, however it is spelled: pip found by its executable's base name (`pip`, `pip3`, `pip3.12`, a full path such as `/usr/local/bin/pip`) or as `python -m pip`, with options before the subcommand (`pip --no-cache-dir install`), in shell-form `RUN`, exec-form `RUN ["pip", "install", ...]` (after any `RUN --mount=...` flags), and `RUN` heredoc bodies, read as scripts, with any delimiter spelling (`<<EOF`, `<<-EOF`, `<< EOF`, `<<'EOF'`, `<<"EOF"`, `<<\EOF`, `<<-\EOF`, `RUN bash <<'EOF'`, several heredocs on one line); inside those scripts it follows the command string of any shell (`sh`, `bash`, `dash`, `ash`, `zsh`, `ksh`, `mksh`, `posh`, `yash`, by base name, so full paths such as `/bin/sh` too) whose options include `c`, combined or separate and in any order before the script (`sh -c`, `sh -e -c`, `sh -ec`, `bash -lc`, `bash -euo pipefail -c`, `bash --rcfile FILE -c`, `sh -c -- 'script'`), including exec form (`["sh", "-ec", "..."]`); a here-string fed to a shell (`bash <<< 'script'`); `eval "script"`; and text `echo` or `printf` pipes into a shell that reads its script from stdin (`echo '...' | sh`, `printf '...' | bash -e`, `... | sh -s`), nested inside one another; nothing turning hash checking off (`--no-require-hashes`, or `PIP_REQUIRE_HASHES` set to `0`, `false`, `no` or `off` in `RUN`, `ARG` or `ENV`, including the legacy `ENV PIP_REQUIRE_HASHES 0` form); a `HEALTHCHECK` on `/api/health`. It does not see into scripts a `RUN` writes to a file and runs later, or into text another command (`curl ...`, `cat FILE`) pipes into a shell. With `--image NAME` it also checks the built image: its config, and its contents, by running the image's own Python with no network and failing if any site-packages directory holds `pip`, `setuptools`, `wheel`, `pkg_resources`, `_distutils_hack` or `distutils` (package or dist-info), or `pip`, `pip3` or `wheel` is on the `PATH`. CI runs both and `tests/test_dockerfile.py` tests the checker and that `/api/health` is the API's liveness route.

### Reproducible image

The base image is pinned by digest, Python dependencies are installed from the hash-locked files with `--require-hashes`, no bytecode is written at build time, and `SOURCE_DATE_EPOCH` (the commit time) plus BuildKit's `rewrite-timestamp` fix every file and layer timestamp:

```
docker buildx build --no-cache --provenance=false --sbom=false --build-arg SOURCE_DATE_EPOCH=$(git log -1 --format=%ct) \
  --output type=docker,name=kharness:a,rewrite-timestamp=true .
```

Two clean builds of the same commit give the same image ID; CI builds twice and fails if they differ. Provenance and SBOM attestations are off because they embed build-specific metadata. The image job in `checks.yml` builds with these flags; `scripts/deploy_aws.sh` never builds, it only pushes and deploys the image that job verified. The runtime stage applies the Debian security updates published since the pinned digest was built (`apt-get upgrade`, with apt's lists, logs and caches removed), so two builds compared in the same job match, while a build on a later day may pick up newer fixes. The image job then scans the image with Trivy (a pinned release, checksum-verified) and fails on any HIGH or CRITICAL vulnerability that has a fix; the deploy jobs run only when that scan passed.

## Deploy to AWS (ECS Fargate)

```
ALB (internet-facing, ingress from KHARNESS_ALLOWED_CIDR; :443 + redirect from :80 with a certificate, or :80 alone as an opt-in trial)
  └─ target group: health check /api/ready
       └─ ECS Fargate service: exactly 1 task (image by digest from ECR; public IP for egress)
            ├─ /var/lib/kharness  ← EFS access point (uid/gid 10001), encrypted, TLS + IAM on mount, AWS Backup on
            ├─ secrets            ← SSM SecureString /<stack>/..., read by the task execution role
            └─ logs               → CloudWatch Logs /ecs/<stack>
```

Everything except the ECR repository and the SSM parameters is one CloudFormation stack, `deploy/cloudformation.yaml`, deployed into the default VPC (its default subnets in two availability zones, passed as parameters; set `KHARNESS_VPC_ID` and `KHARNESS_SUBNET_IDS` to use others). The template contains no account ids: ARNs are built from `AWS::AccountId`, `AWS::Region` and `AWS::Partition`.

**One task, on purpose.** The harness writes its state (audit log, approved formulas and kernels, uploads) as files and assumes it is the only writer. The service runs `DesiredCount: 1` with `MaximumPercent: 100` and `MinimumHealthyPercent: 0`, so a deploy stops the old task before starting the new one and two tasks never write at once; a deploy therefore has a short outage. There is no autoscaling. Do not raise the count.

**State** lives on EFS at `KHARNESS_STATE_DIR=/var/lib/kharness` and survives task replacement and redeploys. The file system and the log group have `DeletionPolicy: Retain`, so deleting the stack keeps them (see Delete and recreate below), and AWS Backup's default daily plan covers the file system.

**HTTPS.** Without a certificate the load balancer would serve plain HTTP on port 80, and bearer tokens would cross the internet in clear text, so `validate`, `plan` and `apply` refuse unless `KHARNESS_ALLOW_HTTP=1` is set (exactly `1`), for a trial. With `KHARNESS_CERTIFICATE_ARN` (an ACM certificate in the same region) and `KHARNESS_DOMAIN_NAME` (the host it covers), port 443 serves HTTPS (TLS 1.2+/1.3 policy) and port 80 redirects to it; point a DNS record for the domain at the `LoadBalancerDns` stack output. The readiness gate checks the certificate for the domain while connecting to the load balancer, so it works before DNS has propagated.

**Ingress and logs.** `KHARNESS_ALLOWED_CIDR` (default `0.0.0.0/0`) is the one IPv4 range the load balancer accepts traffic from; set it to the office or VPN range for an internal service. `KHARNESS_LOG_RETENTION_DAYS` (default 30, one of the values CloudWatch Logs accepts) is how long the task's logs are kept. Both are checked by `validate` before any AWS call.

`scripts/deploy_aws.sh MODE`:

| Mode | |
| --- | --- |
| `validate` | tool versions, the config (with the package's own validator), the admin token hash (64 hex), a provider key, the HTTPS settings, and `cfn-lint` on the template when it is installed; no AWS calls |
| `plan` | creates a CloudFormation change set with what `apply` would deploy, prints every change and marks replacements and removals `DESTRUCTIVE`, then deletes the change set (and the empty stack shell a first plan creates); nothing changes. It says which image `apply` would deploy: a tag already in ECR (and whether it is on the verified record), or, for a tag not in ECR, that `apply` pushes it only inside the CI run that holds its verified image archive; outside CI it says `apply deploys only a CI-verified tag, so here it would refuse`, never that apply will push |
| `apply` | pushes the CI-verified image (or takes a tag a CI run already verified) and resolves its digest, refuses any digest not on the verified record or whose CI run the GitHub API does not confirm, writes the secrets to SSM, creates and executes a change set, waits for the stack and for the ECS service to be stable, records the image, then gates on `<url>/api/ready` |
| `rollback [TAG]` | the same change-set flow with only the image changed: TAG from ECR, or by default the image that ran before the last change, and only a digest on the verified record whose CI run the GitHub API confirms; every other parameter keeps its value, no build, no provider secrets needed (a GitHub token is) |

Required tools: aws CLI >= 2.0, docker >= 20.10 (apply with an image archive), python3 >= 3.12, curl (apply, rollback; also the GitHub API reads). `apply` and `rollback` also need `GITHUB_TOKEN` (or `GH_TOKEN`): a token that can read this repository's Actions runs and check-run annotations (in the workflows, the job's own read-only `github.token`; on a workstation, for example `gh auth token`). The script checks them first, and validation runs before any AWS call in every mode.

**Images are deployed by digest, and only digests a CI run verified.** `apply` deploys `<account>.dkr.ecr.<region>.amazonaws.com/<stack>@sha256:...`, never a tag: it refuses any image reference that is not `repository@sha256:<64 hex>`. The record of verified digests is SSM: one String parameter `/<stack>/deploy/verified/sha256-<hex>` per digest, holding the image id, the CI run's URL and the commit. Environment variables prove nothing: anyone can set `GITHUB_ACTIONS=true` and a `GITHUB_RUN_ID`. So every CI run is checked through the GitHub API (`api.github.com`, read-only) against the repository the committed `pyproject.toml` names (`[project.urls] Repository`), never against `GITHUB_REPOSITORY`. The run must exist in that repository and build code from it (not a fork), have been started by a push or a manual dispatch, be for the commit (and the checkout must be a git checkout at that commit: a tree that is not a git checkout of its own is refused, never waved through), have concluded `success` (any other conclusion, such as `neutral`, `skipped` or `action_required`, is refused; only the run the deploy job itself belongs to, inside GitHub Actions, may still be queued or in progress, since it cannot conclude while its own deploy job runs), and its image job must have succeeded and annotated exactly the image id (`::notice title=kharness-verified-image::<id>`, written by the image job in `checks.yml`; only a workflow run of the repository can create that annotation). If the token is missing, GitHub cannot be reached, or any of this does not hold, nothing is pushed, recorded or deployed (fail closed). The record is written only by `deploy_aws.sh apply` for the image that run's image job built twice, compared, checked and ran:

- **CI** (`ci.yml` deploy, `deploy-aws.yml` apply): `KHARNESS_IMAGE_ARCHIVE` is that image's `docker save` artifact and `KHARNESS_EXPECT_IMAGE_ID` its image id. The loaded image must have that id and pass `scripts/check_image.py`; it is pushed as `IMAGE_TAG` (default: the 12-character commit sha). When `IMAGE_TAG` is already in ECR (tags are immutable, so it is not pushed again), the image ECR holds under it must be that same image (its manifest's config digest equals the verified id); a tag that holds any other image is refused. Then the digest is recorded as verified.
- **Anywhere else**: there is no archive; `IMAGE_TAG` must already be in ECR and its digest on the verified record. Nothing is built or pushed outside CI, and an archive with a run the GitHub API does not confirm (an invented `GITHUB_RUN_ID`, a run of another repository, a run whose image job verified another image) is refused before it is loaded.

Every apply then refuses, before the stack is touched, a digest that is not on the record, and checks the record itself again: its CI run is re-verified through the GitHub API for the record's image id and commit, and ECR's manifest for the digest must name that same image id. A hand-written record, or one naming a run GitHub does not confirm, is refused. `rollback` (with or without a tag) does the same. Only CI-verified digests are ever deployed.

**Destructive changes.** `apply` refuses a change set that would replace or remove the state file system or the log group, deletes it and changes nothing, unless `KHARNESS_ALLOW_DESTRUCTIVE=1`.

**Delete and recreate.** A stack in `ROLLBACK_COMPLETE`, `ROLLBACK_FAILED` or `DELETE_FAILED` cannot be updated, so `apply` deletes and recreates it. Only a first creation that never completed, a `ROLLBACK_COMPLETE` stack whose events show no completed create or update and that holds no state, is deleted without the flag. Every other recreate is DESTRUCTIVE: a `ROLLBACK_FAILED` or `DELETE_FAILED` stack, a stack that was ever deployed (its events show a completed create or update), or one that holds state (a state file system or log group). Then `plan` prints `DESTRUCTIVE Delete and recreate stack ...` with what is deleted (load balancer and its DNS name, service, roles) and what is kept, and `apply` refuses before touching anything unless `KHARNESS_ALLOW_DESTRUCTIVE=1`. The decision fails closed: if the stack, its resources or its event history cannot be read, `plan` and `apply` stop with an error and nothing is deleted, flag or no flag. State is never lost either way: the EFS file system and the log group have `DeletionPolicy: Retain` and `UpdateReplacePolicy: Retain` (a `DELETE_FAILED` stack is deleted with `--retain-resources` for them), and the new stack reattaches them through the template parameters `ExistingFileSystemId` and `ExistingLogGroupName`, which the script fills from the old stack, from `KHARNESS_EXISTING_FILE_SYSTEM_ID`, or from the file system tagged `Name=<stack>-state` and the log group `/ecs/<stack>`. Two candidate file systems, or a named one that no longer exists, stop the script with a message instead of guessing; the retained file system is checked before the old stack is deleted, so a missing one stops the recreate with nothing deleted. A file system or log group lookup that fails (permissions, throttling) stops the script with its own message (`cannot read the EFS file systems ...`) and a non-zero exit.

**State backend.** AWS is the declared state: the stack, ECS cluster and service, ECR repository and SSM prefix are all named `$KHARNESS_STACK` (default `kernel-harness`). Secrets are SSM SecureString parameters `/<stack>/KHARNESS_ADMIN_TOKEN_SHA256`, `/<stack>/ANTHROPIC_API_KEY` and so on; `/<stack>/deploy/current-image` and `/<stack>/deploy/previous-image` record the image digests `apply` and `rollback` switch between, and `/<stack>/deploy/verified/sha256-<hex>` the digests a CI run verified.

**Secrets** are read from the environment and written to SSM through 0600 temp files (`--cli-input-json file://`), never on a command line; the temp directory is removed on exit. The task definition references them (`Secrets` / `ValueFrom`); the execution role may read only `/<stack>/*`, and decrypt only through SSM.

**Partial failure and re-running.** Re-running resumes: an operation in progress is waited for, change sets left by an interrupted run are deleted, a tag already in ECR is not pushed again, an empty change set is a no-op, and a stack that cannot be updated is deleted and recreated as described under Delete and recreate. A failed stack update is rolled back by CloudFormation; a task that never becomes healthy is rolled back by the ECS deployment circuit breaker. If the stack, the service or the readiness gate fails, the script exits non-zero and prints the rollback command. `UPDATE_ROLLBACK_FAILED` needs `aws cloudformation continue-update-rollback` first; the script says so.

**Recovery.** A crashed task is replaced by ECS with the same state. A lost or damaged state file system is restored from AWS Backup into a new file system; point the stack at it by restoring into the retained one, or by replacing it deliberately with `KHARNESS_ALLOW_DESTRUCTIVE=1` and copying the restored files in. Bad application state is handled as in [Restart and recovery](#restart-and-recovery).

**Rollback.** `scripts/deploy_aws.sh rollback` (previous image) or `scripts/deploy_aws.sh rollback <tag>`; from GitHub, run the `deploy-aws` workflow with mode `rollback` and an optional `image_tag`. Both deploy only a digest on the verified record. A second `rollback` without a tag undoes the first. Rolling back across a state schema change also needs `kharness migrate-state --down` (see [Rolling back a release](#rolling-back-a-release)).

The load balancer's target health check is `/api/ready`, so a task without a usable provider is taken out of service. With `KHARNESS_ALLOW_NO_PROVIDER=1` the script deploys without provider keys and uses `/api/health` for the health check and the gate instead.

Not tested against a real AWS account in this repository's CI: no run has deployed anything, because the secrets it needs are not all set; `tests/test_deploy_script.py` runs every mode against stubbed `aws`, `docker` and `curl`.

### From GitHub

| Secret | |
| --- | --- |
| `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` | an IAM principal allowed CloudFormation, ECR, ECS, EC2 (describe, security groups), ELB, EFS, IAM role creation for the stack's roles, CloudWatch Logs and SSM |
| `KHARNESS_ADMIN_TOKEN_SHA256` | from `kharness token` |
| `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY`, `DEEPSEEK_API_KEY` | any you use |

Optional repository variables: `AWS_REGION` (default `eu-central-1`), `KHARNESS_CERTIFICATE_ARN` and `KHARNESS_DOMAIN_NAME` (HTTPS), `KHARNESS_ALLOW_HTTP` (`1` to deploy a trial without a certificate), `KHARNESS_ALLOWED_CIDR` and `KHARNESS_LOG_RETENTION_DAYS`.

- `checks.yml` is a reusable workflow (`workflow_call`) with the lint job (ruff, ruff format, mypy, zizmor, shellcheck, cfn-lint, the Dockerfile checks, pip-audit), the test job (pytest and licence checks) and the image job (the reproducible build twice from scratch with the two image IDs compared, the image config and contents checks, and the container's `/api/health` 200 and, with no keys, `/api/ready` 503). Both `ci.yml` and `deploy-aws.yml` call it, so a deploy always runs the same gates.
- `ci.yml` runs `checks.yml`, on a manual run, or before a deploy, the live smoke and scored question set (they cost money, so no other run starts them; the scored report is kept as the `eval-report` artifact), and on a push to `main` the deploy, in the same run after everything else passed; the deploy job needs the lint, test and image jobs and the live smoke with its scored question set. The image job saves the image it built and checked as an artifact; the deploy job loads exactly that image, checks its id, pushes it and deploys it by digest, so nothing is rebuilt between test and deploy. The live-smoke and deploy jobs are skipped at job level, and show as skipped, when their secrets are missing; a manual run of `ci` without provider keys fails.
- `deploy-aws.yml` is manual: `plan`, `apply` or `rollback` with an optional image tag. It runs `checks.yml` first; `apply` deploys only the image that run's image job built and verified (loaded from its artifact, its ID checked, the run confirmed through the GitHub API, recorded as verified) and never rebuilds; an `image_tag` already in ECR is deployed only if it holds that same image, otherwise apply refuses. `rollback` deploys only a digest on the verified record. Missing secrets fail it.
- `tests/test_workflows.py` parses the workflow files and checks these properties: job timeouts, the deploy's dependencies, the secrets gate, the twice-built image comparison, the image ID check, the image artifact saved by the image job and consumed by each deploy job, the pinned live-smoke minimum score, the readiness 503 check, pip-audit, least-privilege permissions and SHA-pinned actions.
- Actions are pinned to commit SHAs, workflows have least-privilege `permissions`, and every job has a timeout.

### Egress

The hosts each CI job reaches are listed at the top of each workflow file. The deployed task reaches: ECR (`api.ecr.<region>.amazonaws.com`, `<account>.dkr.ecr.<region>.amazonaws.com` and its S3 layer storage) and SSM to start, CloudWatch Logs (`logs.<region>.amazonaws.com`), EFS through the mount targets inside the VPC, and the model providers in the config (`api.anthropic.com`, `api.openai.com`, `generativelanguage.googleapis.com`, `api.deepseek.com` in `deploy/harness.json`). It needs nothing else.

### Model prices

The shipped configs price each cloud model per million tokens, for the cost figures in the audit log and `kharness eval`. The Claude price was checked against Anthropic's published list on 2026-12-13; the others are the providers' published list prices and should be checked before relying on them. `tests/test_round8_persist.py` checks that the configs match this table.

| Model | Input USD per million tokens | Output USD per million tokens | In |
| --- | --- | --- | --- |
| `claude-sonnet-5-5` | 2.0 | 10.0 | `deploy/harness.json` |
| `gpt-4.1` | 2.0 | 8.0 | `deploy/harness.json`, `example/harness.json` |
| `gemini-2.5-pro` | 1.25 | 10.0 | `deploy/harness.json` (prompts up to 200K tokens) |
| `deepseek-v4-pro` | 1.32 | 3.96 | `deploy/harness.json` (peak-hour price; half of it off-peak) |
| `deepseek-flash` | 0.3 | 1.2 | `deploy/harness.json` (peak-hour price; half of it off-peak) |

## Deploying for an enterprise

1. Point `providers` at the model servers or APIs it approves and list them in `allowed_providers`.
2. Give each model a profile with the data classes it may receive. Restricted files, and every later turn of a conversation that read one, then go only to models allowed them.
3. Put the company's files in `<data_dir>/files/` and its permissions in `<data_dir>/permissions.json` (file, folder or glob to owner, readers, data class; see [File permissions](#file-permissions)). Check `files_without_permission_rule` in `/api/admin/status`: those files are admin-only.
4. Load the company's formulas and kernels on the admin page (`/admin`), or ship them with the deployment: formulas in `<data_dir>/formulas.json`, kernels in `<data_dir>/kernels/domain/` and `<data_dir>/kernels/enterprise/`. Shipped ones are read at the first start only; afterwards the state directory holds them, and changes go through the admin page.
5. Run `kharness check-config --require-provider`, then `kharness eval` with a question set for that company against each model before it answers real questions.
