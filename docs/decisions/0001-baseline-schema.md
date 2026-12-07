# ADR 0001 — Baseline ontology and registry schema

Status: accepted (recorded 2026-12-07 for the schema that shipped as migration `0001_baseline`).

## Why

The platform stores every source in one ontology: raw rows, shared concepts (party, filing, proceeding, authorization, asset, spectrum, event), documents, and the workflow tables. A per-source database would make "all filings by entity X" a union. The baseline is that shared model.

## Alternatives

- One schema per source (ECFS tables, ICFS tables, auction tables). Rejected: queries across sources would not stay one query, and names would drift.
- Document store only. Rejected: identifiers, bitemporal versions, and citations need tables.

## Overlap

This ADR records the schema that already existed. Later additions go through `regintel schema review` and a new ADR.
