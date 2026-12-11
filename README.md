# Universal Kernel Harness

A chat assistant that answers work questions from a company's own files and formulas, on any LLM provider, local or cloud.
The harness ships empty. Each enterprise loads its own files, domain and enterprise kernels, and formulas.
Every figure in an answer is checked by code against the cell, page or formula call it came from; a figure that fails is removed.

## What is in the box

| Module | Job |
| --- | --- |
| `kharness/adapters/` | One contract for every provider: OpenAI-compatible (OpenAI, Azure, vLLM, Ollama, llama.cpp, Together, Mistral), Anthropic, Gemini. Tool calls are translated per provider. |
| `kharness/router.py` | Model profiles, roles (orchestrator, worker), provider allowlist, data residency by data class, retry and fallback, cost per call. |
| `kharness/formulas.py` | Formula registry: pure-arithmetic expressions run by a restricted interpreter, units and ranges, required tests, enterprise and user namespaces, collision tiers 1 to 3, re-check on enterprise publish. |
| `kharness/kernels.py` | Domain, enterprise and user kernels: plain data, worked examples re-run by code, approval hash, layer precedence, re-verify, merge and retirement prompts. |
| `kharness/catalogue.py` | Ingest CSV, TSV, XLSX, PDF, TXT, MD and JSON once, with a pointer on every cell and paragraph; permissions from the company's manifest; parse failures listed. |
| `kharness/sandbox.py` | Per-session read-only tools over the user's permitted files only; records every value shown to the model. |
| `kharness/orchestrator.py` | The model loop, tools, workers in parallel, budgets, round ceiling, scope check. |
| `kharness/exitchecks.py` | Verifies every figure against its pointer or formula call record before the answer is shown. |
| `kharness/audit.py` | Append-only, hash-chained audit log. |
| `kharness/api.py`, `kharness/ui/` | HTTP API and the web UI: document upload, files and kernels on the left, chat in the middle, sources, removed figures, trace and audit on the right. |

## Run it locally

```
pip install -e .[test]
pytest
kharness token                                   # prints a user token and its hash
export KHARNESS_ADMIN_TOKEN_SHA256=<the hash>
export ANTHROPIC_API_KEY=...                     # and/or OPENAI_API_KEY, GEMINI_API_KEY
kharness smoke --config deploy/harness.json --question "What was total revenue in the sales file?"
kharness serve --config deploy/harness.json --port 8080
```

Open http://localhost:8080 and sign in with the token. `/api/health` shows which providers have a key and can answer.

## Run it in Docker

```
docker build -t kharness .
docker run -p 8080:8080 -e KHARNESS_ADMIN_TOKEN_SHA256=<hash> -e ANTHROPIC_API_KEY=... kharness
```

## Deploy to AWS (App Runner)

`scripts/deploy_aws.sh` builds the image, pushes it to ECR, stores the token hash and provider keys as SSM SecureString parameters, creates the two IAM roles App Runner needs, creates or updates the App Runner service, waits for it and checks `/api/health`.

From GitHub: set these repository secrets and every green push to `main` deploys.

| Secret | |
| --- | --- |
| `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` | an IAM user allowed ECR, App Runner, IAM role creation and SSM |
| `KHARNESS_ADMIN_TOKEN_SHA256` | from `kharness token` |
| `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY` | any you use; the CI live smoke test runs when one is set |

Optional repository variable `AWS_REGION` (default `eu-central-1`).

App Runner storage is not persistent: uploads, approved drafts and the audit log reset when the service is replaced. Mount persistent storage before a pilot with real users.

## Deploying for an enterprise

1. Point `providers` at the model servers or APIs it approves and list them in `allowed_providers`.
2. Give each model a profile with the data classes it may receive. Restricted files then go only to models allowed them.
3. Put the company's files in `data/files/` and its permissions in `data/permissions.json` (path or glob to owner, readers, data class).
4. Put enterprise formulas in `data/formulas.json` and kernels in `data/kernels/domain/` and `data/kernels/enterprise/`.
5. Run the scored question set against each model before it answers real questions.
