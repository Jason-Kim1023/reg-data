# Bulk database

When to use it: the source publishes pipe-delimited or CSV files. ULS daily files are this type.

## Inputs

Scope `uls.microwave` and `specs/fcc/uls_microwave.spec.yaml`.

## Steps

1. `regintel onboard uls.microwave` downloads the zip and writes records. There is no extra delay: ULS publishes no rate limit.
2. Check: `workflow.backfill_checkpoint` moves forward, and a second run does not duplicate a natural key.
3. `regintel report --run <run_id>` after coverage exists.

## Done

Loaded count equals the source total, or the difference is a gap with a reason. No attachment harvest unless the spec lists documents.

## Stop conditions

A non-200 on the zip is a gap. Do not invent a courtesy delay. ELS (`apps.fcc.gov`) stays parked.

## Lessons

- **2026-12-06.** Free-text ULS members contain raw newlines. Records are joined until the field count matches. A too-wide row is quarantined and does not shift the next record.
