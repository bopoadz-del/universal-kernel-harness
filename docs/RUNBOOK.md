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
| Corrupt state file | the process refuses to start and names the file | restore the file from EFS backup, or set `allow_state_reset: true` to start from the seed (audited) |
| Torn audit line | `audit_recovered` entry, shown in admin status | nothing; the partial line is kept beside the log |
| Audit anchor mismatch | `audit.tail_error` in admin status, `verify-audit` fails | restore `audit.jsonl` from backup; treat as possible tampering |
| Flagged kernel | listed in admin status | correct it and load it on the admin page (`/admin`), or withdraw it; a user's own kernel is theirs to re-approve |

## Deploy and roll back

- Deploy: push to `main` (CI deploys after every gate and the live smoke pass), or run the `deploy-aws` workflow
  with `plan` then `apply`.
- Roll back: run the `deploy-aws` workflow with `rollback` (the previous verified image) or `rollback` with a tag.
  `scripts/deploy_aws.sh rollback [TAG]` does the same from a workstation. Only CI-verified digests deploy.
- State migrations: `kharness migrate-state` upgrades the state files; `kharness migrate-state --down` returns them
  to release 0.1.0's schema before rolling back across a schema change (README, Rolling back a release).

## Tokens

- Issue, revoke, disable a person: in the page's People block as an admin, or `/api/admin/users` (README, People and
  tokens). It counts at once.
- The first admin's token comes from the config: `kharness token` prints a token and its hash. To rotate it there, add
  the new hash under the user's `tokens` with an `expires`, deploy, hand over the token, then remove the old hash.
- Unreadable `users.json`: the process refuses to start. Restore it from backup; it is never reset by itself.
