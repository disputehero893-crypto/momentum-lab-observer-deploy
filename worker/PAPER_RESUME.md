# Paper resume after a latched kill switch

Paper only. The ordinary halt endpoints (`POST /api/halt`, `POST /api/kill-switch`)
still refuse `enabled=false` with `remote_resume_is_not_supported`. Choose an
authenticated `resume_crypto_exits` or `resume_entries` command as described below.

## How it is authenticated

A `resume_entries` or `resume_crypto_exits` row in `public.paper_commands`. The browser insert policy
(`paper_commands_insert`) still allows queued `halt_new_entries` rows only, so a
signed-in dashboard user cannot queue a resume. Only a server-side writer (service
role / database owner) can insert one. The worker reads it with its own owner-scoped
server key, filtered to its `OWNER_USER_ID`.

For a deployment with hosted crypto recovery, use the migration in
[Crypto orphan recovery](CRYPTO_ORPHAN_RECOVERY.md). Older deployments that
only support halt and resume use this one-time constraint change:

```sql
alter table public.paper_commands drop constraint paper_commands_kind_check;
alter table public.paper_commands add constraint paper_commands_kind_check
  check (kind = any (array['halt_new_entries'::text, 'resume_entries'::text]));
```

To clear a historical `cloud_command_dispatch_failed` latch after the worker
fix is deployed, confirm the halt queue is reachable, the broker account and
open orders match the intended paper account, no operator halt remains queued,
and `flatten_requested` is false. Queue a fresh resume as the authorized
server-side writer using the existing worker owner's UUID:

```sql
insert into public.paper_commands (id, owner_id, kind, nonce, status)
values (gen_random_uuid(), '<owner uuid>', 'resume_entries', gen_random_uuid(), 'queued');
```

## When the worker resumes

During a `serve-paper` or `serve-observe` cycle, the worker clears a latch only
after both halt polls and the paper account, positions and open orders reads
succeeded in that same cycle and all of these checks hold:

- mode is `paper`, and the trading hosts are `paper-api.alpaca.markets` (never live);
- `PAPER_REVIEWED_CONFIG_HASH` matches `Config.review_hash()` and `paper_blockers()` is empty;
- the broker paper check passed this cycle;
- no halt command arrived in the same cycle (a halt always wins);
- no crypto reconciliation ran in the same cycle, and the request was created after any prior reconciliation or exits-only receipt;
- the request is at most 15 minutes old and not from the future;
- the latch is readable and is not an emergency flatten request.

Otherwise the row is marked `failed` with one refusal code in `error`, and the latch
stays. Any channel or validation error leaves the latch unchanged. An unreadable
halt queue blocks further execution in the affected cycle and is retried on the
next cycle. A validated halt is durably latched even if its cloud acknowledgment
fails.

Confirm the fresh resume is acknowledged, `/health` shows the latch cleared,
and the SQLite control journal has the `kill_switch_changed` event keyed by
`kill:resume:<command id>`. Investigate a refused request through its error
code. Emergency flatten requests require separate operator review.

## Allow only protective crypto exits after recovery

After reviewing an acknowledged recovery apply report with
`protective_exits_review_required=false` and `remaining_order_count=0`, either
leave the halt in place or submit a fresh server-role command using the same
owner UUID. The report must belong to the current ordinary halt and verified
paper account. An isolated broker excess can still require position review
while eligible protective exits proceed. A broker shortage or an unresolved
order keeps protective exits halted. Round 3 reports use the original
`remaining_review_required=false` requirement.

```sql
insert into public.paper_commands (id, owner_id, kind, nonce, status)
values (gen_random_uuid(), '<owner uuid>', 'resume_crypto_exits', gen_random_uuid(), 'queued');
```

On acknowledgment, `/health` shows `kill_switch.enabled=true`,
`kill_switch.flatten_requested=false`, and `crypto_exits_only=true` for the
authorization. Current broker evidence and the other paper execution gates still apply.
The latch keeps new entries and equity execution paused. The crypto loop
can submit broker-verified protective sells only for its journal-owned,
broker-available quantities. A new halt or a newer recovery report invalidates
the authorization and restores `crypto_exits_only=false`. A full resume uses the separate `resume_entries`
SQL above with a fresh ID and timestamp. Unreviewed realized P&L still gates
crypto buys until the authorized recovery command records its conservative
loss debit. The debit participates in the normal daily risk limit.

If `/health.crypto_reconciliation_status` is `crypto_reconciliation_schema_missing`,
apply the recovery migration and verify that PostgREST sees its columns. A normal
resume can still run for a legacy schema when a second owner/kind/status query
using only old columns verifies an empty recovery queue. Malformed responses,
queued recovery or a sustained command channel outage hold execution and both
resumes until the database connection or migration is repaired.

## What is reported (no secrets)

- `worker_state.payload.kill_switch`: `enabled`, `flatten_requested`, bounded `reason`.
- `worker_state.payload.paper_config`: `hash_status` (`match`/`mismatch`/`unset`/`unavailable`),
  `computed_hash` (digest of non-secret settings, for the owner to approve), `blockers`.
- `/health` exposes `kill_switch`, `crypto_exits_only`, `crypto_reconciliation_status`, and `paper_config_hash_status`.
- Logs: one startup line with the latch reason and hash status, and one line per resume request.
