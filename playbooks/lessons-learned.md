# Lessons learned

Newest first. Each line is a rule that already has a home in a playbook.

- **2026-12-07.** A tabular spec that sets `price_currency` fills that currency on current authorizations that have none, including a re-import that inserts no rows. A successful `browser_download` import completes every waiting `BLOCKED_NEEDS_HUMAN` onboard for that scope. A live `regintel spec probe` of a tabular file writes `registry.access_observation` for the GET, including a 200. See `sources/fcc.md`, `sources/ofcom.md`, and `steps/access-blocks.md`.
- **2026-12-07.** A home list that shows file numbers as table text, and a capture that stores them in a JSON field inside an XHR body, still has to be crawled. `fetch.enumeration.discover` names the fields and the exact pattern. A comment or an attachment name is not a field. See `source-types/filing-portal.md`.
- **2026-12-07.** A file number typed in page prose is not a crawl target. Link targets and structured fields are. A portal page that says the number does not exist is `not_found` and is not opened again. See `source-types/filing-portal.md`.
- **2026-12-07.** OCR claims the next low-text PDF with `SKIP LOCKED` and commits that document. `--workers` or `--shard i/n` uses the other CPUs. A row already `method = ocr` is left alone, so a new run resumes from a process that is still committing. See `steps/extract.md`.
- **2026-12-07.** A `missing_url` harvest row is closed when a stored file has the same filename. A portal filing with no applicant is not a finished record: pass those ids to `regintel crawl portal --recapture`. See `steps/import-existing.md` and `source-types/filing-portal.md`.
- **2026-12-07.** Party merge commits in batches and looks up a normalized name by the `party_name_lookup` index. A name of two characters or fewer is not one party. A title-case name with a public-company suffix is an organization. The review queue compares parties that share a token. See `sources/fcc.md`.
- **2026-12-07.** A filing with no FRN must not create a new party when that normalized name already exists and the FRNs do not conflict. `regintel resolve parties` merges the duplicates already stored. See `sources/fcc.md`.
- **2026-12-07.** Ofcom notice page text puts a fee above the rest of that winner's ranges. Those ranges stay with the winner, and the document title is not a winner. `fetch.parse.version` 2 rewrites a stored row whose `parser_version` is older, even when the file sha matches. See `sources/ofcom.md`.
- **2026-12-07.** A file saved in a normal browser, with no challenge interaction, is `regintel import --file --source-url --obtained-via browser_download`. The scripted stop waits on `gate:access_block`. See `steps/access-blocks.md`.
- **2026-12-07.** `regintel extract ocr --scope icfs.sat --only-low-text` OCRs nearly empty exhibits, commits each document, and skips `method = ocr`. Probe with `--limit 20` before the full run. See `steps/extract.md`.
- **2026-12-07.** A zip or Access file is `unsupported_format` and is not retried. The type is the bytes, not the extension. A captcha stop leaves the run `waiting` on `gate:access_block` even when some records were already stored. See `steps/import-existing.md` and `steps/access-blocks.md`.
- **2026-12-07.** `canonical.spectrum_auction_award.price_amount` is numeric. `SUM(price_amount)` counts a bidder fee once per range. `SUM(price_for_total)` counts that fee once and a per-licence price on every row. Group by `price_currency`. See `sources/ofcom.md`.
- **2026-12-07.** Ofcom's 700 MHz award notice is a PDF table, so the spec names `parse.parser`. The writer is still `tabular_file`. GET and headless Chrome from the cloud agent got a Cloudflare challenge; that is an access gap, not a second client. The cross-country query is `canonical.spectrum_auction_award`. See `sources/ofcom.md`.
- **2026-12-07.** The PRS navigation link for a results zip returns the HTML shell. The file GET is that path plus `/download`. Do not POST the download form. See `sources/fcc.md`.
- **2026-12-07.** OCR is Tesseract, not `ocrmypdf`. See `steps/extract.md`.
- **2026-12-07.** The harvest ledger is migration `0004_harvest_item` because `0003` already shipped. See `steps/attachment-harvest.md`.
- **2026-12-07.** Rows and files loaded before the harvest ledger come in through `regintel import`, driven by the spec. An empty capture is a gap. `regintel coverage` with no `--run` is the completeness list. See `steps/import-existing.md`.
- **2026-12-07.** An import run left `running` blocks the next onboard of that scope (`one_live_onboarding_per_scope`). Import closes the run, and a later import closes a stale `import-run:%` row first. A capture's `file_number` is kept even when it contains `/`. A form field's `display_value` is the applicant. A skipped record still supplies exhibit URLs.
- **2026-12-06.** Record the URL when the bytes are saved. Never match a loose file to a filing by content. That mismatch put 51 of 668 files on the wrong filings.
- **2026-12-06.** Byte-identical exhibits under two submissions are one object and two ledger rows.
- **2026-12-06.** A file count is not verification. `regintel report` and `regintel audit attachments` are.
- **2026-12-06.** Affiliates stay separate parties linked by `affiliated_with`. The pairs come from the spec, not from a name in Python.
- **2026-12-05.** ICFS file numbers appear only after the public UI renders. Do not query the ServiceNow table API. See `source-types/filing-portal.md`.
- **2026-12-05.** A 403 on one network is not a 403 on another. Record `egress`.
