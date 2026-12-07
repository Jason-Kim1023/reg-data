# ADR 0002 — Worker queue columns and completion

Status: accepted (recorded 2026-12-07 for migration `0002_worker_queue`).

## Why

The worker needs a payload on each job, a host pace slot, and one completion row per run. Those are workflow columns, not a new source concept. Coverage and "is this run done" stay on the shared workflow tables.

## Alternatives

- JSON files beside the worker for queue state. Rejected: a restart would not resume, and the state would not be queryable with the rest of the run.
- A new table per source for completion. Rejected: completion is one shape for every source.

## Overlap

`workflow.job` already existed; `payload` is a column on it. `workflow.host_slot` and `workflow.completion` are new workflow tables, not copies of canonical.filing or canonical.party.
