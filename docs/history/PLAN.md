> Frozen 2026-12-07. Planning history only. Current rules are `docs/ENGINEERING.md`, `docs/ARCHITECTURE.md`, and `AGENTS.md`.

# Phase 4 plan

Authoritative scope is `PHASE4_BRIEF.md` in this directory.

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

## Standing policy (Jason, 2026-12-06)

Encoded in `policy/autonomy_policy.yaml` (and `design/autonomy_policy.yaml`).

- Production onboarding is `full_history` for every source, with full-text attachments. `sample` is CI only.
- Pace at the published or legal limit. No courtesy cap where no limit is published. Back off on 429. Do not add keys to go faster.
- The access ladder runs without a prompt. Stop only on a CAPTCHA, a login wall, or a 403/challenge to the browser.
- `www.fcc.gov/ecfs/document` stays `browser_download`, pending a re-test from the production VM network. On the box network (2026-12-06) plain GET, headless Playwright Chrome, and headed Playwright Chrome under Xvfb all got Akamai 403. A hand-driven desktop Chrome session is served and is not a harvest mode. A browser 403 is a coverage gap. If the VM network is also 403, the remedy is an FCC allowlist request for a declared bot UA and IP, tracked as a human gate. Observations are recorded per network. Do not imitate a human or hide automation.
- Retries, timeouts, restarts, resume, and pacing are automatic.
- A human is required for a hard access block, spend, or a large ontology change. A medium extension gets one pilot sign-off. Small source-specific attributes proceed.
- Done means: records versus the source total, attachment coverage, a coverage report, and one completion report. No intermediate check-in.
- The always-on worker is `regintel worker` on a Linux VM. systemd is its supervisor. Playwright runs in-process (headless, then headed under a private Xvfb when configured). `AGENT_RUNTIME=grok_cli` invokes the Grok CLI as a subprocess; CI uses `fixture`. Completion goes to a log, file, webhook, or email sink. The current box and `regintel worker --ensure` are a test bench, not the design. Deploy notes are in the README.

Deviations and open items are in the README and the pull request.
