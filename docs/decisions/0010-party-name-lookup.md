# ADR 0010 — Indexed party name lookup

Status: accepted (2026-12-07).

## Why

Importing a filing looked up the applicant by scanning every current party in Python. At a few hundred thousand parties that is about one record a second. `party_name_trgm` is a trigram index for resemblance. Equality on `normalized_name` needs a btree.

`party_name_lookup` is a partial btree on `canonical.party_v (normalized_name) WHERE superseded_at IS NULL`. The finder and the duplicate-name merge both filter with that equality. No new column and no new table.

A name of two characters or fewer is not a merge key and is not reused by name. An identifier that already exists still finds its party.

## Alternatives

- Keep the full scan and only batch the merge. Rejected: the import lookup is the per-record scan.
- Add a stored hash column. Rejected: `normalized_name` is already the lookup key.

## Overlap

The index is on the existing Party name. It is not a second party table.
