# Security

This is the threat model for the harness: what it protects, from whom, and where each control lives. Report a
suspected vulnerability privately to the repository owner, not in a public issue.

## What is protected

- **Company files and their data classes.** Every file has one data class (`public`, `internal`, `confidential`,
  `restricted`) from `permissions.json`. A model receives a file's content, or anything derived from it, only if its
  profile lists that class. The class follows the conversation: each recorded turn and each note stores the classes
  and the files it read, and whatever replays it goes only to models allowed all of those classes and the class each
  file has now, checked again before every model call, retry and fallback (`kharness/history.py`,
  `kharness/notebook.py`, `kharness/orchestrator.py`, `kharness/router.py`). A kernel or a formula is not covered:
  once its user has approved it, its text and worked examples go to any model, whatever was read when it was drafted.
- **Answers.** Every figure in an answer is checked by code against the cell, page or formula call it came from, or is
  marked as the model's own working or assumption; a figure that fails, and every vague quantity, is removed (`kharness/exitchecks.py`).
- **The audit log.** Each entry is hash-chained to the one before and the tail is anchored, so a deleted or edited
  entry is detected (`kharness/audit.py`, `kharness verify-audit`).
- **Approved formulas, kernels and drafts.** A state file that cannot be read stops the process rather than being
  replaced by the seed, unless `allow_state_reset` is set (`kharness/state.py`).

- **What runs as code.** The package's own code, and a company's checked calculators: Python files under
  `calculators/` in the data folder, each listed with its sha256 in `calculators.lock.json`. That file is written by
  `kharness lock-calculators` on the machine, never by the server. A file that is not listed or differs from its hash
  stops the start. No request and no model reply is ever run as code: an upload of formulas can name a locked file, a
  function and a result, and nothing more (`kharness/calculators.py`, `kharness/calc_child.py`).

- **What leaves the harness.** A message, a sheet's row and a scheduled step go through one path (`kharness/egress.py`):
  an allowlist in the config, the data classes the provider may receive, figures with a verified source, and the
  user's consent where the policy asks for it, bound to the exact content by its digest. Each refusal and each
  execution is in the audit log.

## Who it is protected from

| Actor | Controls |
| --- | --- |
| A signed-in user without rights to a file | per-file readers in `permissions.json`, checked when a tool reads and again at the exit check |
| A model provider not cleared for a data class | router filters models by data class, including classes from earlier turns of the conversation |
| A prompt-injected or misbehaving model | tool arguments are schema-validated; expression formulas run in a restricted AST interpreter with magnitude, exponent, depth and time caps; grep has a regex time budget; a reply cut off at the token limit is never acted on |
| A calculator that is wrong, slow or greedy | it runs in a child process of its own (`python -I -S -B`), never in the server: no environment variables, an empty working folder deleted afterwards, a memory limit (`calc_memory_mb`, 512), a time limit (`calc_time_limit_seconds`, 5) after which its whole process group is killed, no core file and no file with anything in it; where the kernel has Landlock it can change nothing outside that folder and open no TCP connection; its output is capped and only one finite number within the magnitude limit is taken from it; its test cases run at every load |
| A model that calls a calculator with a text or a list | an input takes text only as one of the choices its formula lists, and a list only of items with the fields its formula names, each a number in its unit and range or a choice; anything else is refused before the child starts, so no free text of the model's reaches the company's code |
| Someone who uploads formulas | a formula may name a calculator file only if it was locked on disk when the server started; the path must lie under `calculators/`; unknown fields are refused, so no code travels in an upload |
| A message, a sheet or a file that gives orders | it is data to the model; what the model then asks for still meets the allowlist and, with consent `user` or `device`, its user |
| Someone who sends messages to the webhook | the service's signature over the whole body, checked before it is read; only the config's senders are kept, each for one user |
| Someone who has a user's token but not their device | consent `device`: an approval without a proof made with that device's key is rejected and audited |
| An anonymous caller | bearer tokens (only their SHA-256 hashes are kept, compared in constant time, optional expiry); health and readiness give details only to a signed-in caller |
| A hostile upload | size cap, and caps on spreadsheet cells, PDF pages and unzipped bytes; a file over a cap is refused, not read in part |
| A browser attacker | Content-Security-Policy with hashed inline blocks, no framing, `nosniff`, `no-referrer`, HSTS over HTTPS |
| A network observer | provider keys are sent only over `https` (or to a loopback host), and so are the messaging and spreadsheet services' secrets; the AWS deploy refuses plain HTTP unless `KHARNESS_ALLOW_HTTP=1`; the load balancer accepts traffic only from `KHARNESS_ALLOWED_CIDR` |

## Known limits

- A checked calculator is the company's own code and is trusted as such: the limits above contain mistakes, they are
  not a jail for hostile code. It can read whatever the server's user can read, including the state directory. On a
  kernel without Landlock (before 5.13, or with it switched off; `calculators.confined` in `/api/admin/status` is then
  `false`) it could also create an empty file, delete a file the server's user may delete, or open a network
  connection; blocking TCP needs kernel 6.7. Whoever can write to the data folder and run the lock command decides
  what runs, so protect both like the config. On Windows a calculator is refused, because these limits do not exist.
- With `messaging.consent` set to `none`, a misled model can write to an allowed destination without anyone seeing it
  first. `user` is the default.
- The page keeps a device key in that browser's local storage; whoever can use that browser profile can use the key.
- Received messages, actions and conversation memory are plain files in the state directory, like uploads.

- Sign-in is by bearer token; there is no single sign-on. Users come from the config and from an admin's changes in
  `users.json` in the state directory. Whoever can write to that directory can let themselves in.
- One task serves the deployment; state is on one EFS file system.
- The deploy uses AWS access keys held as repository secrets. Scope them to the deploy role and rotate them.
- Nothing in CI runs against a real AWS account or real model keys unless those secrets are set.
