# Discovery completion

## When to use it

Use this when the discover command has finished and you are deciding whether the inventory is complete.

## Inputs

The JSON printed by `regintel source discover`, including the inventory, plus `regintel status` for the run.

## Steps

1. Read the inventory. Every observed line has a status, a media type, and a sha256. Every other seed is a lead or a gap.
2. `regintel status` shows the run `completed` and state `DISCOVERED`, or `waiting` and state `BLOCKED_NEEDS_HUMAN` with a `gate:access_block` step.
3. Do not call `regintel report`. That command checks the onboard `definition_of_done` and writes `workflow.completion`. Discovery does not.
4. A second `regintel source discover` of the same input adds no `SourceDiscoverySpec` version. It also returns the existing waiting run and does not read newly imported files.
5. After a desktop-browser save, `regintel source import-saved <run-id> --file PATH --source-url URL --obtained-via browser_download` stores that URL's bytes, content type, and sha256, and clears that URL's blocked gap. The same URL and sha256 changes nothing.
6. `regintel source discover --resume <run-id>` continues the waiting run from those fetches, recomputes the coverage gaps, and closes `gate:access_block` when the blocked URLs are now fetched.
7. For a new jurisdiction, human review of the first results is the future default. `discovery_review` in `policy/autonomy_policy.yaml` stays `auto` while this database is the test database. Flip that switch later; do not change it in a discovery run.

## Done

The acceptance list in `docs/plans/discovery-phase1-scope.md` holds for this target: index items accounted, observed URLs backed by fetches, blocks recorded, no `verified` or `validated` marks.

## Stop conditions

A recorded block passes the access check and fails recall until `regintel source import-saved` supplies the file. Phase 1 recall against the answer key is a separate live run. This command does not score that key, and the agent does not open it.

## Lessons

- 2026-12-10: Japan MIC, when that trial is run, is spectrum and telecommunications licensing only. ADR 0011.
- 2026-12-10: ELS is not part of the FCC four-family check. A 403 on that host is still recorded. ADR 0011.
