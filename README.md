# Universal Kernel Harness

A chat assistant that answers work questions from a company's own files and formulas, on any LLM provider, local or cloud.
The harness ships empty. Each enterprise loads its own files, domain and enterprise kernels, and formulas.
Every figure in an answer is checked by code against the cell, page or formula call it came from; a figure that fails is removed.

Proprietary software, all rights reserved: see [LICENSE](LICENSE).

## What is in the box

| Module | Job |
| --- | --- |
| `kharness/adapters/` | One contract for every provider: OpenAI chat-completions compatible endpoints with bearer-token auth (OpenAI, vLLM, Ollama, llama.cpp, Together, Mistral), Anthropic, Gemini. Tool calls are translated per provider; a malformed provider response is a `bad_response` error the router falls back from. |
| `kharness/router.py` | Model profiles, roles (orchestrator, worker), provider allowlist, data residency by data class, retry and fallback, cost per call. |
| `kharness/formulas.py` | Formula registry: pure-arithmetic expressions run by a restricted interpreter (exponent cap 64, every intermediate value bounded to 1e18), units and ranges, required tests, enterprise and user namespaces, collision tiers 1 (name), 2 (quantity) and 3 (near-duplicate, held for review). |
| `kharness/kernels.py` | Domain, enterprise and user kernels: plain data, worked examples re-run by code, approval hash, layer precedence, merge and retirement candidates. A kernel whose examples stop passing after a formula changes is flagged (un-approved). |
| `kharness/catalogue.py` | Ingest CSV, TSV, XLSX, PDF, TXT, MD and JSON once, with a pointer on every cell and paragraph; permissions from the company's manifest; unknown data classes rejected; parse failures listed. |
| `kharness/sandbox.py` | Per-session read-only tools over the user's permitted files only; records every value shown to the model. |
| `kharness/orchestrator.py` | The model loop, tools (arguments validated against their schemas), workers in parallel, round/token/time budgets, a scope check that fails closed (one retry, then the question is declined). |
| `kharness/exitchecks.py` | Verifies every figure in the answer (digits, thousands separators, k/M/bn and word scales, number words, negatives, currency and unit adjacency, tables) against the values the session actually read, and that the user may still read the cited file. |
| `kharness/audit.py` | Append-only, hash-chained audit log; tampering is detected. |
| `kharness/config.py` | The config schema (pydantic, strict). |
| `kharness/state.py` | Versioned, atomically written state files with migrations. |
| `kharness/api.py`, `kharness/ui/` | HTTP API and the web UI. |

## Run it locally

Dependencies are pinned with hashes in lock files; install from them:

```
python3.12 -m venv .venv && . .venv/bin/activate
pip install --require-hashes --no-deps -r requirements-build.lock -r requirements-dev.lock
pip install --no-deps --no-build-isolation -e .
pytest
kharness token                                   # prints a user token and its hash
export KHARNESS_ADMIN_TOKEN_SHA256=<the hash>
export ANTHROPIC_API_KEY=...                     # and/or OPENAI_API_KEY, GEMINI_API_KEY
kharness check-config --config deploy/harness.json --require-provider
kharness smoke --config deploy/harness.json --question "What was total revenue in the sales file?"
kharness serve --config deploy/harness.json --port 8080
```

Open http://localhost:8080 and sign in with the token.

| Lock file | Holds | Regenerate with |
| --- | --- | --- |
| `requirements.lock` | runtime dependencies (used by the image) | `uv pip compile pyproject.toml --generate-hashes --python-version 3.12 --universal -o requirements.lock` |
| `requirements-dev.lock` | runtime + test + dev tools (ruff, mypy, zizmor) | the same with `--extra test --extra dev -o requirements-dev.lock` |
| `requirements-build.lock` | setuptools, to build the package without build isolation | edit the pin, then `uv pip compile` it with `--generate-hashes` |

`python scripts/check_licenses.py requirements.lock requirements-dev.lock requirements-build.lock` checks that every locked dependency is installed at its locked version under a permissive licence (MIT, BSD, Apache-2.0, PSF, ISC, MPL-2.0 used unmodified); CI runs it.

### Commands

| Command | Does |
| --- | --- |
| `kharness serve` | API and web UI (JSON logs on stderr) |
| `kharness token` | a new user token and its sha256 for the config |
| `kharness check-config [--require-provider]` | validates a config; exit 2 on an invalid config, 3 when `--require-provider` and no orchestrator model has a key |
| `kharness smoke --question ...` | one real question through the configured models; fails unless every figure verified and the answer cites a source |
| `kharness eval --questions example/questions.json [--model M] [--min-score 0.75] [--report r.json]` | runs a scored question set (below) |
| `kharness verify-audit` | checks the audit hash chain |

### The scored question set

`kharness eval` asks every question in a question-set file and scores each answer: expected figures must be present (compared as quantities, so `1.2M` matches `1,200,000`), expected text must be present, no figure may have been removed by the exit check, the answer must cite a file or formula, and out-of-scope questions must be declined. It prints a line per question and the score, writes the full report with `--report`, and exits 1 below `--min-score`. Use `--model` to score one model profile on its own before letting it answer real questions. Format:

```json
{"questions": [
  {"id": "revenue", "question": "What was Riyadh's revenue?", "expect": {"figures": ["1,200,000"], "contains": ["Riyadh"]}},
  {"id": "off-topic", "question": "A lasagne recipe?", "expect": {"declined": true}}
]}
```

`example/questions.json` is the set for the example data; CI's live-smoke job runs it.

## Configuration

`harness.json` is validated by `kharness/config.py` when it is loaded; anything wrong stops the process with a message naming the field. Unknown keys, unknown providers or models in roles or the allowlist, a role with no usable model, a model whose provider is not allowlisted, duplicate provider/model/user names, unknown data classes, out-of-range budgets or limits, a missing `data_dir`, malformed token hashes and a config with no admin are all errors.

| Key | |
| --- | --- |
| `enterprise_name`, `scope` | required; the scope is what the scope check compares questions with |
| `data_dir` | required, relative to the config file: shipped files, `permissions.json`, seed `formulas.json` and `kernels/` |
| `state_dir` | optional; see below |
| `providers`, `allowed_providers`, `models`, `roles` | providers (kind `openai_compat`, `anthropic` or `gemini`, `base_url`, `api_key_env`), model profiles with the data classes (`public`, `internal`, `confidential`, `restricted`) each may receive, and the `orchestrator` and `worker` roles |
| `users` | id, name, admin flag, and exactly one of `token_sha256` or `token_sha256_env` |
| `budgets` | per question: `max_rounds`, `max_tokens`, `max_seconds`, `worker_rounds`, `max_workers` |
| `limits` | `max_question_chars` (4000), `rate_limit_per_minute` per user (30), `max_upload_bytes` (50 MB) |

### Shipped files vs runtime state

The harness never writes into `data_dir` or anywhere in the source tree. Everything it writes (audit log, uploads, approved formulas and kernels, permission changes) goes to the state directory: `$KHARNESS_STATE_DIR` if set, else `state_dir` from the config, else `$XDG_STATE_HOME/kharness/<enterprise>` (default `~/.local/state/kharness/<enterprise>`). The image sets `KHARNESS_STATE_DIR=/var/lib/kharness`.

State files are JSON envelopes `{"schema_version": 2, "kind": ..., "items": [...]}` written atomically (temp file, fsync, rename). Older files (version 1, a bare list) are migrated on load; unknown fields are ignored, so a file from a newer harness can still be read (with a warning).

### Restart and recovery

- **Restart**: the process reloads formulas, kernels and permission changes from the state directory, re-verifies every kernel against the current formulas (a kernel that no longer passes is flagged and audited) and continues the audit chain.
- **Corrupt state file**: it is moved aside to `<name>.corrupt-<time>-<pid>`, an error is logged, and the shipped seed is used. To recover, fix or restore the moved file, put it back under its original name and restart.
- **Torn audit line** (a crash mid-write): the partial final line is moved to `audit.jsonl.torn-<time>-<pid>`, an `audit_recovered` entry recording its size and hash is appended, and `/api/admin/status` reports the recovery. Earlier entries are never dropped. `kharness verify-audit` checks the chain at any time; any other break in the chain is reported as tampering, not repaired.
- A crash during a state write leaves the previous file intact (the rename is atomic).

## HTTP API

| Route | |
| --- | --- |
| `GET /api/health` | liveness: 200 while the process serves; also says whether it is ready |
| `GET /api/ready` | readiness: 200 when an orchestrator model has a key and an allowed provider, else 503 |
| `GET /api/me` | the signed-in user |
| `GET /api/files`, `POST /api/files` | list files; upload (413 over the size cap, 400 for an unknown data class or bad name) |
| `GET /api/kernels`, `POST /api/kernels/{name}/approve`, `.../retire` | kernels |
| `GET /api/formulas`, `POST /api/formulas/drafts/{id}/approve` | formulas; only a draft's owner may approve it |
| `POST /api/formulas/review`, `POST /api/admin/formulas` | admin: clear near-duplicates; publish an enterprise formula (re-verifies dependent kernels and flags any that fail) |
| `POST /api/ask` | ask (413 over the length cap, 429 over the per-user rate limit, 409 policy refusal, 502 when every provider failed) |
| `GET /api/audit`, `GET /api/admin/status` | audit tail; admin status (audit chain, recovery, flagged kernels, versions) |

Malformed requests get 4xx answers, never 500. Every request is logged as one JSON line with `request_id` (from `X-Request-ID` when given, and echoed back), `user`, `method`, `route`, `status`, `latency_ms` and `error` when there was one.

## Run it in Docker

```
docker build --provenance=false --build-arg SOURCE_DATE_EPOCH=$(git log -1 --format=%ct) -t kharness .
docker run -p 8080:8080 -v kharness-state:/var/lib/kharness \
  -e KHARNESS_ADMIN_TOKEN_SHA256=<hash> -e ANTHROPIC_API_KEY=... kharness
```

The container runs as uid 10001 and keeps state in `/var/lib/kharness`; mount a volume there to keep it across restarts. Its `HEALTHCHECK` uses `/api/health`.

### Reproducible image

The base image is pinned by digest, Python dependencies are installed from the hash-locked files with `--require-hashes`, no bytecode is written at build time, and `SOURCE_DATE_EPOCH` (the commit time) plus BuildKit's `rewrite-timestamp` fix every file and layer timestamp:

```
docker buildx build --no-cache --provenance=false --build-arg SOURCE_DATE_EPOCH=$(git log -1 --format=%ct) \
  --output type=docker,name=kharness:a,rewrite-timestamp=true .
```

Two clean builds of the same commit give the same image ID; CI builds twice and fails if they differ. Provenance attestations are off because they embed build-specific metadata. Not covered: the Debian packages in the base image are whatever the pinned digest holds (bump the digest deliberately).

## Deploy to AWS (App Runner)

`scripts/deploy_aws.sh MODE`:

| Mode | |
| --- | --- |
| `validate` | checks tool versions, the config (with the package's own validator), the admin token hash (64 hex) and that a provider key is set; no AWS calls |
| `plan` | read-only: prints a unified diff of the running service's config against the desired one, whether the image needs building, and which SSM parameters would be written (names only) |
| `apply` | builds and pushes the image unless the tag is already in ECR, ensures the ECR repository and IAM roles, writes secrets to SSM, creates or updates the service, waits, then gates on `/api/ready` |
| `rollback [TAG]` | points the service at an image already in ECR: TAG, or by default the image that was live before the last change; no build |

Required tools: aws CLI >= 2.0, docker >= 20.10 (apply only), python3 >= 3.11, curl. The script checks them first. Validation runs before any AWS call in every mode.

**State backend.** AWS is the declared state: the App Runner service named `$KHARNESS_SERVICE` (default `kernel-harness`), the ECR repository of the same name (immutable tags), SSM parameters under `/$KHARNESS_SERVICE/` (secrets as SecureString), and `/$KHARNESS_SERVICE/deploy/previous-image`, which `apply` and `rollback` update when they switch images. `plan` reads these and diffs them against what `apply` would set.

**Secrets** are read from the environment and written to SSM through 0600 temp files (`--cli-input-json file://`), never on a command line; the temp directory is removed on exit. The service gets them as `RuntimeEnvironmentSecrets` references, not plain variables.

**Partial failure and re-running.** Every step checks before it acts, so re-running after a failure resumes: an image tag already in ECR is not rebuilt, existing roles and parameters are reused, an operation in progress is waited for, and a service stuck in `CREATE_FAILED` is deleted and recreated. If the service does not reach `RUNNING` or the readiness gate fails, the script exits non-zero and prints the rollback command; the previous image stays recorded, so `scripts/deploy_aws.sh rollback` restores it.

**Rollback.** `scripts/deploy_aws.sh rollback` (previous image) or `scripts/deploy_aws.sh rollback <tag>`; from GitHub, run the `deploy-aws` workflow with mode `rollback` and an optional `image_tag`. A second `rollback` without a tag undoes the first.

App Runner's own health check uses `/api/health` (liveness), so an instance that cannot reach a provider is not restarted in a loop; the deploy gate uses `/api/ready`. With `KHARNESS_ALLOW_NO_PROVIDER=1` the script deploys without provider keys and gates on `/api/health` instead.

App Runner storage is not persistent: the state directory resets when an instance is replaced. Mount persistent storage before a pilot with real users.

### From GitHub

| Secret | |
| --- | --- |
| `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` | an IAM user allowed ECR, App Runner, IAM role creation and SSM |
| `KHARNESS_ADMIN_TOKEN_SHA256` | from `kharness token` |
| `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY` | any you use |

Optional repository variable `AWS_REGION` (default `eu-central-1`).

- `ci.yml` runs lint (ruff, ruff format, mypy, zizmor, shellcheck), tests and licence checks, the reproducible image build with container checks, the live smoke and scored question set, and on a push to `main` the deploy (in the same run, after everything else passed). The live-smoke and deploy jobs are skipped at job level, and show as skipped, when their secrets are missing; a manual run of `ci` without provider keys fails.
- `deploy-aws.yml` is manual: `plan`, `apply` or `rollback` with an optional image tag. Missing secrets fail it.
- Actions are pinned to commit SHAs, workflows have least-privilege `permissions`, and every job has a timeout. The hosts each job reaches are listed at the top of each workflow file.

## Deploying for an enterprise

1. Point `providers` at the model servers or APIs it approves and list them in `allowed_providers`.
2. Give each model a profile with the data classes it may receive. Restricted files then go only to models allowed them.
3. Put the company's files in `<data_dir>/files/` and its permissions in `<data_dir>/permissions.json` (path or glob to owner, readers, data class).
4. Put enterprise formulas in `<data_dir>/formulas.json` and kernels in `<data_dir>/kernels/domain/` and `<data_dir>/kernels/enterprise/`.
5. Run `kharness check-config --require-provider`, then `kharness eval` with a question set for that company against each model before it answers real questions.
