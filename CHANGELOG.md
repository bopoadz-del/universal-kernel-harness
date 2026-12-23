# Changelog

## Unreleased

### Added
- An uploaded file can be replaced (`PUT`), shared or reclassified (`PATCH`) and deleted (`DELETE /api/files/{id}`) by
  its owner, from the page or the API, or by an admin through the API.

### Security
- A conversation remembers the data classes each turn read; later turns go only to models allowed all of them.
- Provider keys and extra headers are refused over plain `http` to a non-loopback host.
- Tokens can expire and can be rotated (`token_expires`, `tokens`); comparison is constant time.
- Health and readiness give details only to a signed-in caller; every response carries security headers.
- Uploads are capped after decompression (`max_cells`, `max_pdf_pages`, `max_unzipped_bytes`).
- The AWS deploy refuses plain HTTP unless `KHARNESS_ALLOW_HTTP=1`; ingress CIDR and log retention are settable.

### Fixed
- An upload that cannot be read no longer destroys the stored file of the same name: the new file is read in full first.
- A file that holds no text or no data (another kind of file under a `.csv` or `.txt` name, an empty document) is
  refused; it used to be stored and read as gibberish. A Windows-1252 or UTF-16 text file is read properly.
- Sharing an upload with a group you are not in is refused; it used to be dropped without a word.
- Reading a large upload no longer stops the server from answering other requests.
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
