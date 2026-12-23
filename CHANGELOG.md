# Changelog

## Unreleased

### Added
- Chats are kept through a page refresh and a restart. The page lists them, opens one with its sources, starts a new
  one and deletes one. An answer is hidden, and not replayed to a model, once its user may no longer read a file
  behind it.
- `kharness eval` and `kharness smoke` ask each question on its own and keep no chat.

### Changed
- An idle chat is kept for 30 days by default (`conversation_ttl_seconds`), not one, with up to `max_saved_turns` turns.

### Providers
- DeepSeek is in the shipped deploy config, the CI live smoke and the AWS deploy (`DEEPSEEK_API_KEY`).
- `models[].request_fields` adds what one model needs to its requests.
- `providers[].reasoning_field` names the reasoning field a provider demands on every earlier turn; DeepSeek's is set.

### Security
- A conversation remembers the data classes each turn read; later turns go only to models allowed all of them.
- A file that becomes more restricted takes what was written from it along: old answers and notes go only to models
  allowed the class the file has now, checked before every model call, retry and fallback.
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
