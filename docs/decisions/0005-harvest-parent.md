# Harvest items point at their parent record

Status: accepted (recorded 2026-12-07 for migration `0005_harvest_parent`).

## Question

Where does the link from an attachment to the filing or application it belongs to live?

## Decision

Add `parent_record_id` on `workflow.harvest_item`, a nullable foreign key to `raw.source_record`. The row is written when the file is saved or when an existing document is imported. The URL stays the unique key. A missing or empty capture is a `gap` row, not a missing parent and not a crash.

## Why this and not a new table

`workflow.harvest_item` is already the URL→file ledger for every source. A second link table would make "attachments of this filing" a join the ledger already is. The column is shared, so ECFS filings and ICFS applications use the same query.

## Alternatives

- Match files to filings later by content. Rejected. That mismatch is why the ledger exists.
- A per-source attachment table. Rejected. The parent is a source record either way, and coverage counts would become a union.
