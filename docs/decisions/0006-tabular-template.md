# A header-row file is a template

Status: accepted (recorded 2026-12-07 for migration `0006_tabular_template`).

## Question

Where does a public CSV, or a zip of one CSV, get loaded?

## Decision

Add `tabular_file` to the template check on `registry.integration_version`, and `template_tabular` to the extraction-method check on `evidence.provenance`. The spec names the file URL, the columns, and which shared concept each column fills. Bid amounts and other source fields that are not their own concept stay in `attrs` on the concept the spec names. No new table.

A changed `attrs` payload closes the current authorization version and writes a new one. That matches the existing rule that a changed authorization payload is a new belief.

## Why this and not a new table

Party, authorization, proceeding, filing, event, asset, and spectrum assignment already cover a results file. A per-source table would make a cross-source query a union. A second file loader beside this template would leave two writers for the same columns.

## What this does not replace

Pipe-delimited files whose columns are positions, not a header, stay on `bulk_file`. That path is still the one the positional license files use.
