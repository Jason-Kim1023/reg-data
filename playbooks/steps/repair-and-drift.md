# Repair and drift

When to use it: a file's shape changed, or a check failed and the same stage might be retried.

## Inputs

The source key and the failed check from `regintel report` or the drift detector.

## Steps

1. Read the failure. A suspicious attachment is quarantined with `regintel audit apply-moves`. It is not reassigned by content and it is not deleted.
2. A format drift opens a repair run. The pilot allows 3 tries for a stage, then the run is parked with the evidence.
3. `regintel status` shows the parked step. Do not start a fourth try.

## Done

The repair is either fixed and `regintel report` passes, or the run is parked with the evidence still in Postgres.

## Stop conditions

Three failed tries. A block in `steps/access-blocks.md`. Do not patch a script beside the repo.

## Lessons

- **2026-12-06.** Numbered copies (`audit_score2`, `audit_assign3`) were how the 23-320 audit grew. One command, `regintel audit attachments`, replaces that pile.
