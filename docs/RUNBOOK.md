# Runbook

How to operate a running harness. Commands assume the deploy config at `deploy/harness.json` and the stack name
`kernel-harness`; see the README for every setting.

## Is it up?

- `GET /api/health` returns 200 while the process serves. `GET /api/ready` returns 200 only when an orchestrator
  model has a key and an allowed provider; the load balancer health check uses it.
- `GET /api/admin/status` (admin token) shows the audit chain and anchor, recovery events, flagged kernels and files
  with no permission rule.
- Logs are one JSON line per request in CloudWatch Logs, with `request_id`, `user`, `route`, `status`,
  `latency_ms`; provider failures are logged as `provider call failed`.

## Common events

| Event | What you see | What to do |
| --- | --- | --- |
| Not ready (503) | `/api/ready` 503 | check the provider key parameters in SSM and `allowed_providers`; run `kharness check-config --require-provider` |
| Every provider failed | `/api/ask` 502 with `failures` | read the logged reasons; check provider status and quotas |
| Corrupt state file | the process refuses to start and names the file | restore the file from a backup (below), or set `allow_state_reset: true` to start from the seed (audited) |
| Torn audit line | `audit_recovered` entry, shown in admin status | nothing; the partial line is kept beside the log |
| Audit anchor mismatch | `audit.tail_error` in admin status, `verify-audit` fails | restore the state from backup (below); treat as possible tampering |
| A message or sheet write ended `unknown` | the action on its user's page, `trace` in the audit log | look in the service whether it happened, then ask for it again if it did not; it is never repeated by itself |
| `UNSUPPORTED` or a webhook 503 | the reason names the setting or variable | set it and restart; `kharness check-config` names it too |
| Scheduled steps `missed` | the server was down longer than `schedule.max_late_seconds` | ask for them again |
| Flagged kernel | listed in admin status | correct it and load it on the admin page (`/admin`), or withdraw it; a user's own kernel is theirs to re-approve |

## Deploy and roll back

- Deploy: push to `main` (CI deploys after every gate and the live smoke pass), or run the `deploy-aws` workflow
  with `plan` then `apply`.
- Roll back: run the `deploy-aws` workflow with `rollback` (the previous verified image) or `rollback` with a tag.
  `scripts/deploy_aws.sh rollback [TAG]` does the same from a workstation. Only CI-verified digests deploy.
- State migrations: `kharness migrate-state` upgrades the state files; `kharness migrate-state --down` returns them
  to release 0.1.0's schema before rolling back across a schema change (README, Rolling back a release).

- Roll back past the release that brought `users.json`: older releases do not read it, so everyone in the config can
  sign in again and added people cannot. Put those changes in the config first.

## Back up and restore

- Back up: `kharness backup --config <config> --out <new file>.tar.gz`, also beside the running server. It holds the
  whole state directory (uploads, audit log, people, notebooks, received messages, actions, formulas, kernels), so
  store it like the files themselves. Keep the config and the data folder with it; they are not in it. On AWS the file system also has AWS
  Backup.
  The server is held only while the files are linked. On Windows, or a file system without locks, stop the server and
  add `--server-stopped`. A backup that was killed leaves a `.backup-...` folder in the state directory; delete it.
- Restore: stop the server, move what is in the state directory aside (for a mounted volume, mount an empty one), then
  `kharness restore --config <config> --from <file>.tar.gz`, then start. Every file is checked before any is put in
  place, and the audit log records the restore. Messages, sheet writes and scheduled steps that were still open in the
  backup end `unknown`, so none is carried out twice; ask again for those still wanted.
  A disk snapshot (AWS Backup) put back does not do this: before the start, delete `actions/open/` in it, or steps
  carried out after the snapshot may be carried out again. `kharness verify-audit` checks the log.

## Tokens

- Issue, revoke, disable a person: in the page's People block as an admin, or `/api/admin/users` (README, People and
  tokens). It counts at once.
- The first admin's token comes from the config: `kharness token` prints a token and its hash. To rotate it there, add
  the new hash under the user's `tokens` with an `expires`, deploy, hand over the token, then remove the old hash.
- Unreadable `users.json`: the process refuses to start. Restore it from backup; it is never reset by itself.
