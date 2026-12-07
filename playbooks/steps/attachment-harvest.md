# Attachment harvest

When to use it: a scope has filings, and each filing has attachment URLs.

## Inputs

A scope key such as `ecfs.docket.23-320`, and `registry.source` key `fcc.ecfs`.

## Steps

1. `regintel harvest plan --scope <scope> --url <url>` records each URL as `planned`. Checkpoint cursors that already list `attachment_urls` are included. Check: `workflow.harvest_item` has one row per URL. A second plan does not duplicate the row.
2. `regintel harvest run --scope <scope> --source fcc.ecfs` downloads each planned URL. Plain GET first, then Playwright (headless, then headed under Xvfb). When the bytes are saved, that same URL is updated to `stored` with the sha256. `--dry-run` counts planned rows and does not fetch. With `REGINTEL_LIVE_HTTP=0` a real run stops with `live_http_disabled`.
3. `regintel ingest document --file <path> --item <harvest_item_id> --source fcc.ecfs` stores a file you already hold for that item. The item's URL is the link. Do not choose the item by comparing file contents to other filings.

## Done

Every expected URL is `stored` or `gap` with a reason. The same bytes under two submissions are two rows with one sha256.

## Stop conditions

A CAPTCHA, login wall, or browser 403 is a gap for that URL and opens `gate:fcc_access_request` on the VM network. Do not match a directory of loose files to filings afterwards. Pace is the published limit (ECFS 7.2s). Honor 429 and `Retry-After`.

## Lessons

- **2026-12-06.** Matching downloads to filings after the fact put 51 files on the wrong filings. The URL is recorded when GET or Playwright saves the bytes.
