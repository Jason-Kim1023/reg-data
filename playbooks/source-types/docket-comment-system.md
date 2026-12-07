# Docket comment system

When to use it: a docket has filings and attachments. ECFS is this type.

## Inputs

A scope key `ecfs.docket.<number>`. The acceptance docket is **26-302** (MB, Television Broadcasting Services Odessa, Texas). A public filing tracker listed 2 formal filings in November 2026, so the live run is small enough to finish and to include a scanned or Word file if one is filed. Confirm the source total with the ECFS API on the VM before calling the load complete. CI uses the checked-in fixtures, not this docket.

## Steps

1. `regintel onboard ecfs.docket.<number>` loads filings. Pace is one request every 7.2 seconds. Check: loaded count versus the source's reported total. A capped smoke test uses `regintel enqueue ecfs.docket.<number> --max-filings <N> --max-documents <N>`, then `regintel worker` until `regintel status` shows an empty queue. The cap is a limit, not the source total.
2. `regintel harvest plan --scope ecfs.docket.<number>` records every attachment URL.
3. `regintel harvest run --scope ecfs.docket.<number> --source fcc.ecfs` downloads them. GET, then Playwright. The URL is stored when the bytes are saved.
4. `regintel extract ocr --scope fcc.ecfs` for empty PDF text, then `regintel extract backfill-locators --scope fcc.ecfs`.
5. `regintel audit attachments --scope ecfs.docket.<number>`, `regintel coverage --run <run_id>`, `regintel report --run <run_id>`.

## Done

The same checks as `onboard-source.md`. The same bytes under two submissions are two ledger rows and one object.

## Stop conditions

See `steps/access-blocks.md`. Do not match a directory of files to filings afterwards.

## Lessons

- **2026-12-06.** Matching downloads to filings after the fact put 51 files on the wrong filings. The ledger is the link.
