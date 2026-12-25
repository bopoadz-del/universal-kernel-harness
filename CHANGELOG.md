# Changelog

## Unreleased

## 0.6.0

### What the first company could not carry
- A kernel of practice: `steps` and no `examples`, for how a job is done. It may name no formula; one that names a
  formula still needs a worked example that runs it. The kernel index shows `kind`: `worked` or `practice`.
- An input of a calculator formula may be a choice (`choices`) or a list (`list_of`, each field a number in a unit or
  a choice). A choice outside the list, a wrong unit or a value out of range in a list item is refused before the
  child starts, with the input's name. Expressions stay numbers only. The audit record and the source of a calc tag
  carry the choice and the list.
- An expression past a limit says which limit and by how much, and that it is written as a calculator. The limits
  are unchanged.
- The Store pack's release gate loads a calculator with a choice and a list, and a kernel of practice, in the built
  image.

## 0.5.0

### Checked calculators
- A formula's working can be a Python function of the company's own: `calculator` (`file`, `function`, `result`) in
  place of `expression`. Same record, one result each; `call_formula`, the call id, the `[[calc:ID]]` tag and the exit
  check are unchanged. The formula index shows `kind`.
- The code comes only from `calculators/` in the data folder, locked by `kharness lock-calculators` in
  `calculators.lock.json`. A file not listed, missing or changed stops the start with its name. An upload can only
  name a locked file; no request and no model reply carries code.
- It runs in a child process with no environment, an empty folder, memory and time limits
  (`limits.calc_memory_mb`, `limits.calc_time_limit_seconds`) and, where the kernel has Landlock, no write outside
  its folder and no TCP. A timeout, a crash or a result that is not a number is a failed call with its reason.
- Its test cases run through the child at every load; none, or one that fails, and it is refused.
- The Store pack's release gate runs a calculator in the built image.

## 0.4.1

### Neutral in every field
- What the model reads (its rules, the scope check, the drawing reader) names no trade. A test holds every such text to it.
- `load_kernel` says how a method is read: its worked figures are examples, and where a worked answer names a source in
  words, a real answer has the source's tag.

## 0.4.0

### The model thinks, code checks and labels
- `work_out`: arithmetic or a unit change no registered formula covers. Every input is checked against its source or the
  question, code runs it under a formula's limits, and nothing is saved. Shown as `(own working)`, with the expression.
- `assume`: a general factor, norm or fact with the model's reason. Shown as `(assumed)`. Neither an assumption nor what
  was worked out from one may leave the chat in a message, a reminder or a sheet.
- A failed `call_formula` names `work_out` as the way out.
- The model's rules say that it does the thinking, where a figure comes from and in which order, and to say so when a
  source is plainly wrong. A figure with no tag, or one that does not verify, is removed as before.
- Two harnesses on one state folder no longer undo each other's changes of people.

### Messages, sheets, schedules and conversation memory
- `send_message` and `read_messages` through a messaging service, WhatsApp's Cloud API first, with a signed webhook.
- `read_sheet` and `write_sheet` for typed rows, Google Sheets first. A write is shown and approved before it is made.
- `schedule_step`, `list_actions` and `cancel_action`: reminders, messages and sheet writes at a set time, once.
- `write_memory` and `read_memory`: what the model keeps for one chat, with its provenance, retention and taint.
- One contract for all of them, one path out with an allowlist and consent (`none`, `user` or `device`), an Actions
  block on the page, `/api/actions`, and `kharness device-proof`. Tool arguments are now checked against `enum` too.
- A restored backup ends the actions that were open in it, so none is carried out twice.

### Live test
- An answer with figures that have no verified source goes back to the model once, with the reasons, before the exit
  check removes them (`budgets.correction_rounds`). The check itself is unchanged and has the last word,
  and a correction that is empty, breaks off or cites nothing leaves the first answer.
- `kharness eval` takes a figure written with more digits than the expected one for what it is: 21.22% is 21.2%.
- The live smoke runs by hand and before a deploy only, scores the whole question set also when its first question fails,
  and keeps the report. `kharness eval` prints what it spent and the answer to each question that failed.
- The model is told to tag a number inside a name it quotes, and to write each value once, a ratio as a percent.

### Set-up
- `kharness init` starts a new, empty company: config, data folder and first admin.
- `kharness backup` and `kharness restore` archive the state directory and bring it back, every file checked.

### Store
- `scripts/build_store_pack.py` makes the product's Store pack. Its image starts an empty company on its volume.
- `kharness init --admin-token-env` takes the admin's token hash from a variable and prints no token.

### Added
- An admin page at `/admin`: load formulas and kernels from files, review near-duplicates, see what needs attention,
  withdraw a formula or kernel, and download everything published. Until now kernels could only ship with a deployment.
- Chats are kept through a page refresh and a restart. The page lists them, opens one with its sources, starts a new
  one and deletes one. An answer is hidden, and not replayed to a model, once its user may no longer read a file
  behind it.
- `kharness eval` and `kharness smoke` ask each question on its own and keep no chat.
- An uploaded file can be replaced (`PUT`), shared or reclassified (`PATCH`) and deleted (`DELETE /api/files/{id}`) by
  its owner, from the page or the API, or by an admin through the API.

### People
- An admin adds and disables people, sets their groups and admin flag, and issues and revokes tokens while the server
  runs, in the page or through `/api/admin/users`. Saved in `users.json`; only token hashes are kept.

### Changed
- An idle chat is kept for 30 days by default (`conversation_ttl_seconds`), not one, with up to `max_saved_turns` turns.
- A user's formula close to a newly published enterprise one waits for review at once, no longer only after the next
  restart. One review compares it with every enterprise formula that takes the same inputs, and once approved it stays
  approved after a restart. A user's formula stops at once when one it calls is no longer in use or gives another result.
- Formulas loaded together count as one change: kernels and users' formulas are checked against all of them at once.
- An input bound in a formula, shipped seeds included, must be within +/- 1e18; a seed beyond it is refused at start.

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
- The state files are saved together: an error part-way (a full disk) leaves all of them as they were, and a review,
  an approval or a retirement that could not be saved is not in use either.
- A user's formulas that call one another in a circle are refused; they used to stop at the next restart.
- Changing an enterprise formula could leave another one failing its own test cases, and the service then refused to
  start again. Such a change is refused, saved formulas load in the order they need each other, and a saved formula that
  fails its re-check is suspended and listed for the admin.
- An upload that cannot be read no longer destroys the stored file of the same name: the new file is read in full first.
- An upload that is another kind of file under a `.csv`, `.tsv`, `.txt` or `.md` name, or that holds no text or data, is
  refused; it used to be stored and read as gibberish. So is a PDF or a workbook with a damaged page, font or sheet, which was
  read without it. Files stored earlier stay listed as they were. A Windows-1252 or UTF-16 text file is read properly.
- A change to an upload's access is saved before the content changes, so a failed save or a crash never leaves new
  content readable by someone only the old content was shared with.
- Sharing an upload with a group you are not in is refused; it used to be dropped without a word.
- Reading a large upload no longer stops the server from answering other requests.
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
