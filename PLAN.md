# Phase 4 plan

Authoritative scope is `PHASE4_BRIEF.md`.

## Status

The slice is implemented on this branch. `pytest -q -m "not live"` — 16 passed, including the ten acceptance tests and `tests/smoke_test.sql`.

| ID | Test | Result |
|---|---|---|
| AT1 | ULS widths, CP join, extra-pipe quarantine | pass |
| AT2 | Bitemporal close, recorded_at kept, overlap rejected | pass |
| AT3 | Backfill resume, no duplicate natural keys | pass |
| AT4 | GET-only, aggregation reconcile, filter-echo, DEMO_KEY | pass |
| AT5 | Markdown, page locators, Rcd rendition, filer uploads reported as `browser_download` | pass |
| AT11 | Attachment coverage (total, downloaded, extracted, OCR, gaps). Live E2E: at least 5 filer-upload PDFs via `browser_download` | planned; the harvest is not implemented |
| AT6 | ELS parked, zero fetches | pass |
| AT7 | ICFS override, crafted widget blocked, coverage gap | pass |
| AT8 | FRN merge, review queue, affiliated_with | pass |
| AT9 | Dockets 23-320 and 17-108 from chunks, page 1 | pass |
| AT10 | 52-field LO is breaking drift, version not switched | pass |
| smoke | `tests/smoke_test.sql` via psql | pass |

Deviations and open items are in the README and the pull request.
