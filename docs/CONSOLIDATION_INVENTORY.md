# Consolidation inventory

Status: **complete** through consolidation PR 10. PR 1 (hygiene) deleted `design/` (tag `design-approved-v1`), deduped ULS samples to `samples/uls/`, moved planning notes to `docs/history/`, and deleted `extract_probe.py`. PR 2 landed locators, Tesseract OCR, and office extraction. PR 3 records each attachment URL in `workflow.harvest_item` when the bytes are saved. PR 4 adds `audit attachments`, `audit apply-moves`, `coverage`, and `report`. PR 5 moved ICFS onto `portal_crawl`. PRs 6–8 split ingest, added full-text search, the command allow-list, and spec-driven affiliates. PR 9 wrote the playbooks and named MB Docket 26-302. PR 10 confirmed `live/` and `main-src/` were never tracked and ignored them.
Surveyed 2026-12-06: `pr5-src` (PR #5 tree), `main-src` (older hand-synced copy), `live/` (scratch scripts that actually loaded the data).
This file is the survey of the trees that existed on 2026-12-06. It stays as history. The end state is `docs/ARCHITECTURE.md`.

Fates: **KEEP** as is · **MERGE INTO** `<module>` (logic survives, file goes) · **MOVE TO** `<path>` · **DELETE** (git history or an archive keeps it).

## 1. Where things stand

| Tree | What it is | Problem |
|---|---|---|
| `pr5-src` | Real repo, 206 tracked files, ~13k lines of Python (`worker.py` 1082, `pipelines.py` 2031) | Never used the real FCC path end to end; several connectors only work on fixtures |
| `main-src` | Older merged `main`, no git, ~2,100 differing lines vs `pr5-src` | A hand-synced copy. It is a strict subset of PR #5 plus drift |
| `live/` | 2,867 lines of scripts, ~190 batch/requeue JSON files, a Chrome profile | **Did the real load.** Sits beside the repo, patches around it, and is not tested or versioned |

The repo's design is sound. The failure is that every time a planned path was blocked or incomplete, a script was written beside it instead of fixing it.

## 2. Duplicates inside the repo itself

| Duplicate | Copies | Fate |
|---|---|---|
| Approved design files | `design/*` was byte-identical to the runtime copies (10 files, `cmp`) | **DONE.** Deleted. Tag `design-approved-v1` keeps the snapshot |
| ULS samples | zips and top-level `samples/l_mw_fri/` and `samples/l_mi_fri/` duplicated `samples/uls/` | **DONE.** Only `samples/uls/<name>/` remains |
| OCR | `runtime/worker.py::try_ocr` needed `ocrmypdf` and skipped when it was absent | **DONE.** `extract/ocr.py` uses Tesseract TSV word boxes. `try_ocr` is gone |
| Non-PDF attachments | `worker.handle_document` recorded "attachment was not a PDF" | **DONE.** `extract/office.py` reads docx, rtf, txt, and doc when LibreOffice is installed |
| Attachment storage | `worker._store_attachment` vs `live/docs/ingest_ecfs_docs.py::store_other/link` | **DONE.** `ingest/documents.py` stores a file against a `harvest_item`; the worker binds the URL when it saves the bytes |
| Locators | page boxes for native PDFs; word boxes for OCR; a whole-document box for office files | **DONE.** `extract/locators.py`, `regintel extract backfill-locators`. Chunks with no locator still get `loc_ordinal=1` |
| Probe | `extract_probe.py` + `samples/extract_probe_results.json` | **DONE.** Deleted. Acceptance totals are constants in `tests/test_acceptance.py` |

## 3. Repo code (`src/regintel/`)

| Item | Does | Duplicates live? | Fate |
|---|---|---|---|
| `runtime/pipelines.py` | ULS writer, ECFS ingest, ICFS ingest, official PDFs, coverage | Overlaps `main_ecfs.py`, `run_live.py` | **DONE as a split.** Logic is in `uls_ingest.py`, `ecfs_ingest.py`, `icfs_ingest.py`, and `ingest_shared.py`. `pipelines.py` re-exports them so existing imports keep working |
| `runtime/worker.py` (1082) | Queue loop, job handlers, harvest ladder, completion, notify | Partly `live/docs/*` | **KEEP** as the executor, but shrink to dispatch only. Handlers move next to the tool they call |
| `runtime/onboard.py`, `platform.py` | Fixture-driven `onboard_target`, seed ontology | `run_live.py` shims around it | **KEEP**, fix the sync path to share worker code (one onboarding path, not two) |
| `runtime/supervise.py` + `worker --ensure` | Pidfile keep-alive for the test box | Duplicates systemd | **DELETE** when the VM runs (test-box only; code says so) |
| `connectors/ecfs_paging.py`, `ecfs.py` | Window math, 400/429 handling, filter echo | `live/fetch_ecfs.py`, `main_ecfs.py` | **KEEP.** PR #5 already fixed the `.000Z` bug, 429 sleep and resume that the live scripts worked around |
| `connectors/icfs_page.py`, `pipelines.ingest_icfs_live` | Parse ICFS pages from home lists | `live/crawl_icfs.py`, `enumerate_icfs_sat.py` | **DONE.** `ingest_icfs_live` calls `connectors/templates/portal_crawl.py`. `icfs_page.py` stays the parser. No crafted ServiceNow query |
| `connectors/document_harvest.py`, `document_fetch.py`, `fetch/browser.py` | Access ladder, Playwright download via `expect_download` | `crawl_ecfs_docs*.py`, `probe1.py` | **KEEP.** `expect_download` already maps URL to bytes. On the Grok Bot box it got an Akamai 403 (datacenter egress, likely IP reputation). Jason has scraped ECFS and ICFS with Playwright from his own network. The first VM step is a re-test of this path on a few 23-320 attachment URLs (`registry.access_observation`, egress=`vm`). The 23-320 desktop-browser harvest is a one-time bench exception, history only, not a harvest mode |
| `fetch/guard.py`, `http.py`, `store.py`, `secrets.py` | Egress guard, GET, content-addressed store, redaction | `live/common.py` (`Polite`) | **KEEP.** `common.py` is a weaker copy: delete it |
| `fetch/display.py` | Private Xvfb | `run_ecfs_docs.sh` starts its own | **KEEP**, delete the shell wrapper |
| `extract/pdf.py`, `persist.py` | Native text, chunks, writes `doc.*` | `ocr_db.py`, `ingest_ecfs_docs.py` | **KEEP**, absorb the OCR and non-PDF paths (above) |
| `ingest/canonical.py` (848) | Bitemporal writes | `patch_live_bug4_canonical.diff` | **KEEP.** `clamp_valid_to` already fixes the bug the patch fixed |
| `resolution/entities.py` | Exact-ID merges, name queue | none | **DONE.** Exact FRN still merges. `affiliated_with` pairs come from spec `mapping.relationships`. No party name is hard-coded in Python |
| `search/qa.py` | `regintel qa` | none | **REPLACE.** It is bound to a fixture (`document_ref="FCC-24-52A1"`, `del question`). It does not search. The tool `search` is needed |
| `agents/runtime.py`, `runner.py`, `notify.py` | Grok CLI runner (`--max-turns 1`, tools denied), fixture runner, notify sink | none | **KEEP, change in PR 7:** worker Grok steps may call an allow-listed set of `regintel` tools (decided 2026-12-06; not one-shot). Verify argv flags against the installed CLI and test with a fake. See ARCHITECTURE §6 and §11 |
| `validation/drift.py` | Drift detection | none | **KEEP.** Coverage, audit, completion move beside it |
| `workflow/*`, `policy/loader.py`, `db.py`, `config.py`, `api/app.py`, `contracts/*` | Engine, gates, queue, config | none | **KEEP** |
| `cli.py` | `onboard`, `qa`, `enqueue`, `worker`, `status` | none | **KEEP, grow** into the tool surface (ARCHITECTURE §4) |
| `deploy/*`, `Dockerfile`, `docker-compose.yml`, `.github/workflows/ci.yml` | VM unit, bench env, CI | none | **KEEP.** `box-worker.env.example` goes with `supervise.py` |
| `PLAN.md`, `PHASE4_BRIEF.md`, `fcc_source_research.md` | Planning docs | none | **DONE.** Frozen in `docs/history/`. Facts a session follows are `playbooks/sources/fcc.md` |
| `README.md` | Setup + architecture + worker, 174 lines | Overlaps new docs | **KEEP, shrink** to what/quickstart/links |

## 4. `live/` scripts: what was battle-tested

| Script | Does | Fate |
|---|---|---|
| `common.py` | GET-only polite fetch, JSONL fetch log | **DELETE.** `fetch/guard.py` + `fetch/http.py` own this. Port the JSONL fetch log if the repo's `raw.fetch` rows lack it |
| `fetch_ecfs.py`, `main_ecfs.py`, `patch_main_ecfs.diff`, `patch_orig/` | Prefetch ECFS to a cache, then ingest with monkeypatches against merged `main` | **DELETE.** Written against the old `main`. PR #5's `ingest_ecfs_live` covers it. Prove it by re-running 23-320 metadata in the acceptance test |
| `fetch_uls.py` | ULS zip download | **DELETE.** `pipelines.load_uls_items` already downloads the zip live |
| `run_live.py`, `finish_live.sh`, `patch_live_bug4_*.diff` | Shims around `main`'s ten bugs; keep-alive loop | **DELETE** after a check that each of the ten items in `NOTES.md` is fixed in PR #5. Items 1–5, 7, 8 and 10 look fixed on a code read; item 6 (all ULS record types) is not verified; item 9 (generic entity matching) is not fixed |
| `crawl_icfs.py` (+ 2 `.bak_*`) | UI-equivalent ICFS crawl, resumable state, 429 handling, exhibit GET | **MERGE INTO** `connectors/portal_crawl.py` (battle-tested; replaces repo's home-list approach). Delete `.bak` files |
| `enumerate_icfs_sat.py` | Advanced Search UI enumeration (373 pages) | **MERGE INTO** the same module as `enumerate` step. Needs policy sign-off to stay: it observes widget XHRs the UI issues |
| `explore/` | Probe scripts, screenshots | **DELETE** (keep findings in the playbook) |
| `docs/enumerate_attachments.py` | List attachments from cached filings | **MERGE INTO** `regintel harvest plan` |
| `docs/crawl_ecfs_docs.py`, `crawl_ecfs_docs_headed.py`, `run_ecfs_docs.sh`, `probe1.py` | Scripted download attempts | **DELETE.** Superseded by `fetch/browser.py`. Both 403'd on this network |
| `docs/ingest_downloads.py` (+ `.bak_mtime`), `next_batch.sh` | Matches GUI downloads to filings **after the fact** by filename/content score | **DELETE as an ingest path.** This is what put 51 files on the wrong filings. The scoring ideas (filer names in text head, filename tokens, date) **MERGE INTO** `validation/attachment_audit.py` as a verifier, never as the mapper |
| `docs/audit_extract.py`, `audit_ocr.py`, `audit_score.py`, `audit_score2.py`, `audit_classify.py`, `audit_assign.py`, `audit_assign2.py`, `audit_assign3.py`, `audit_sid.py`, `audit_plan.py`, `audit_repair.py`, `show.py` | Content-vs-metadata audit built up in 12 passes (`score` → `score2`, `assign` → `assign3`) | **MERGE INTO** one `regintel audit attachments` (extract, score on head/tail/title with IDF weights, detect byte-identical groups, report). `audit_repair.py` becomes `regintel audit apply-moves`: idempotent, dry-run first, quarantine instead of delete. `audit_plan.py` held hand-verified moves: that is data, not code. Archive it |
| `docs/ingest_ecfs_docs.py` | Non-PDF handling, link to filing via provenance, coverage row | **MERGE INTO** `ingest/documents.py` (see §2) |
| `docs/ocr_db.py` | Tesseract on scanned pages, `ocr`/`hybrid` text versions, retires old text | **MERGE INTO** `extract/ocr.py` + `regintel extract ocr` |
| `docs/backfill_chunk_loc.py` | Bulk locator backfill | **MERGE INTO** `regintel extract backfill-locators` (§2) |
| `docs/batch*_urls.json`, `batch*_names.txt`, `requeue*.json`, `solo_*`, `browser_queue*.json`, `needs_download*.json`, `hard_items.json`, `attachments.jsonl`, `audit/*.json`, `audit/text*`, `db_backup_*` | Run state: ~190 files | **MOVE TO** `/workspace/regintel-data/archive/23-320-load/`. Not code. Its job (URL→file) moves into Postgres (`raw.fetch` + `harvest_item`) |
| `docs/chrome_profile/` | Browser profile (cookies) | **MOVE TO** archive, never into git. Add to `.gitignore` |

## 5. `main-src`

A strict older copy of PR #5: no worker, queue, browser, OCR or locator code, and an older policy and specs. Its only unique value is that it was the tree the live scripts ran against.

**Never tracked.** `.gitignore` lists `main-src/`. Do not recreate the copy. Work from one clone of the real repo.

## 6. Where the repo is still weaker than `live/`

1. OCR. **DONE.** `extract/ocr.py` uses Tesseract. `try_ocr` is gone.
2. Non-PDF attachments. **DONE.** `extract/office.py`.
3. Whole-portal enumeration and crawl for ICFS. **DONE.** `connectors/templates/portal_crawl.py`.
4. Content-vs-filing audit. **DONE.** `regintel audit attachments` scores ok, weak, and suspicious. `regintel audit apply-moves` quarantines suspicious files and does not delete them.
5. Bulk locator backfill and OCR word boxes. **DONE.** `regintel extract backfill-locators` and `extract ocr`.
6. Download-time URL→file mapping in a harvest ledger. **DONE.** `workflow.harvest_item` (migration `0004_harvest_item`) is written when GET or Playwright saves the bytes, and `regintel ingest document` uses the URL already on that row. The after-the-fact matcher is not ported. The 23-320 desktop harvest stays history only. The egress=`vm` re-test of a few attachment URLs is still a manual step on the production VM.

Items 1–6 are done in the repo. The remaining manual step is that VM re-test. Do not invent `registry.access_observation` rows for it.
