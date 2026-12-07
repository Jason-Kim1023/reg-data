# Validation and done

When to use it: attachments for a scope are stored, and you need to know whether the load is finished.

## Inputs

A scope key such as `ecfs.docket.99-1`, and the `workflow.workflow_run` id for that load.

## Steps

1. `regintel audit attachments --scope <scope>` scores each stored file against the filing the ledger already linked. Check: the JSON has `counts` for `ok`, `weak`, and `suspicious`, and `identical_groups` lists sha256 values shared by more than one URL. A shared sha256 is one object filed twice, not a failed download. `--dry-run` scores without writing `audit.event`.
2. `regintel audit apply-moves --scope <scope>` quarantines every `suspicious` file. Check: `audit.event` has `attachment.quarantine` for that document version, and `doc.document_version` still has the row. Run it again: `quarantined` is 0. `--dry-run` lists the moves and writes nothing. This command never deletes a file.
3. `regintel coverage --run <run_id>` counts total, downloaded, extracted, OCR'd, and gaps with reasons into `quality.coverage_report`. A second run updates that report instead of adding another.
4. `regintel report --run <run_id>` checks every item in `definition_of_done` (`policy/autonomy_policy.yaml`) and writes one `workflow.completion` row. The checklist is stored on that row under `attachments.definition_of_done`. A second run does not insert a second row. Exit code is 1 when any item fails.

## Done

`report` prints `"ok": true`. `audit attachments` shows zero `suspicious`. Weak files are counted, not hidden. Coverage and the completion row both exist.

## Stop conditions

A suspicious file is quarantined, not reassigned to another filing by content. Do not delete it. A missing source total fails `records`. A waiting human gate fails `intermediate_human_check_ins`.

## Lessons

- **2026-12-06.** Matching downloads to filings after the fact put 51 files on the wrong filings. The audit reads the ledger link. It does not choose a new one.
