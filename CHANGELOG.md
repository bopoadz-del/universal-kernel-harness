# Changelog

## Unreleased

### Set-up
- `kharness init` starts a new, empty company: config, data folder and first admin.
- `kharness backup` and `kharness restore` archive the state directory and bring it back, every file checked.

### Store
- `scripts/build_store_pack.py` makes the product's Store pack. Its image starts an empty company on its volume.
- `kharness init --admin-token-env` takes the admin's token hash from a variable and prints no token.

### People
- An admin adds and disables people, sets their groups and admin flag, and issues and revokes tokens while the server
  runs, in the page or through `/api/admin/users`. Saved in `users.json`; only token hashes are kept.

### Providers
- DeepSeek is in the shipped deploy config, the CI live smoke and the AWS deploy (`DEEPSEEK_API_KEY`).
- `models[].request_fields` adds what one model needs to its requests.
- `providers[].reasoning_field` names the reasoning field a provider demands on every earlier turn; DeepSeek's is set.

### Security
- A conversation remembers the data classes each turn read; later turns go only to models allowed all of them.
- Provider keys and extra headers are refused over plain `http` to a non-loopback host.
- Tokens can expire and can be rotated (`token_expires`, `tokens`); comparison is constant time.
- Health and readiness give details only to a signed-in caller; every response carries security headers.
- Uploads are capped after decompression (`max_cells`, `max_pdf_pages`, `max_unzipped_bytes`).
- The AWS deploy refuses plain HTTP unless `KHARNESS_ALLOW_HTTP=1`; ingress CIDR and log retention are settable.

### Fixed
- An OpenAI-compatible model that thinks (DeepSeek and others) gets its reasoning back with the turns it wrote; without
  it the provider refuses the second request of any question that uses a tool.
- A reply the provider aborted part-way is a failed call, retried or passed to the next model, never an answer.
- A reply cut off at the token limit, or a refusal, is no longer taken as the final answer.
- The Anthropic adapter keeps thinking blocks and never sends an empty text block.
- Shared state is locked against concurrent requests; the per-question time budget reaches provider calls.
- A corrupt state file stops the process instead of being replaced by the seed (`allow_state_reset` to override).
- Formula drafts are kept in the state directory and survive a restart.
- Vague quantities (fractions, dozens, multiplier words, Roman numerals as amounts) are removed by the exit check.
- The deploy on `main` waits for the live smoke and scored question set.

## 0.3.0 and earlier
- Releases up to 0.3.0: model adapters (OpenAI-compatible, Anthropic, Gemini), formula registry, kernels, exit
  check, hash-chained audit log, state schema v2 with `migrate-state`, web UI, Docker image, AWS deploy and CI.
  See the git history for detail.
