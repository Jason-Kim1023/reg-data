# ADR 0004 — Download-time attachment ledger

Status: accepted (recorded 2026-12-07 for migration `0004_harvest_item`).

## Why

An attachment must be bound to its URL when it is saved. Matching files to filings afterwards put bytes on the wrong filings. `workflow.harvest_item` is one ledger for every source: scope, URL, filing reference, status, hash, and document version.

## Alternatives

- A JSON manifest per source on disk. Rejected: that is how the bench lost the link between file and filing.
- `ecfs_attachment` and `icfs_exhibit` tables. Rejected: attachment counts would be a union, and a new source would need another table for the same fact.

## Overlap

`doc.document` and `doc.document_version` already store the bytes and the text. The ledger does not copy them. It points at the version and remembers the URL that produced it.
