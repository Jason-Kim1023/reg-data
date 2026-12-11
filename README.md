# reg-data

Phase 4 slice of the Autonomous Regulatory Intelligence Platform. One `onboard(target)` path loads a sample of ULS microwave, ECFS docket 23-320, ICFS SAT, FCC Auction 105, and the Ofcom 700 MHz award from fixtures into bitemporal Postgres, extracts document text to versioned Markdown, and records a cross-source relationship with evidence. ELS Part 5 stays parked.

The approved design snapshot is git tag `design-approved-v1`. The runtime copies are the only ones in the tree:

| What | Where |
|---|---|
| Schema | `migrations/baseline/schema.sql` (Alembic revision `0001_baseline`) |
| Artifact models | `src/regintel/contracts/artifacts.py` |
| Autonomy policy | `policy/autonomy_policy.yaml` |
| Source specs | `specs/fcc/`, `specs/ofcom/` |
| Smoke SQL | `tests/smoke_test.sql` |

How the repo is built and how a session should act: `AGENTS.md`, `docs/ARCHITECTURE.md`, `docs/ENGINEERING.md`. FCC hosts and limits: `playbooks/sources/fcc.md`.

## Setup

Postgres 17 with pgvector, pg_trgm, and btree_gist, plus MinIO. The application code is the same one production will run; config is the only difference.

```bash
docker compose up -d
python -m pip install -e ".[dev]"    # or: uv sync
export DATABASE_URL=postgresql+psycopg://regintel:regintel@127.0.0.1:5432/regintel
export OBJECT_STORE_URL="file://$PWD/.data/objects"
export AGENT_RUNTIME=fixture
export REGINTEL_LIVE_HTTP=0
export REGINTEL_HISTORY_MODE=sample
alembic upgrade head
regintel onboard --fixtures --confirm-sample-backfill
```

`--fixtures` reads `samples/`, allows `DEMO_KEY` for the mock ECFS request builder, and does not open a socket to the FCC. Production onboarding starts `full_history` on its own. `--confirm-sample-backfill` is optional and does not gate the run. The same command resumes after a crash and, once that run has completed, starts a delta from the frozen window end:

```bash
export DATABASE_URL=postgresql+psycopg://regintel:regintel@127.0.0.1:5432/regintel
export OBJECT_STORE_URL="file://$PWD/.data/objects"
export REGINTEL_LIVE_HTTP=1
export REGINTEL_HISTORY_MODE=full_history
export FCC_API_DATA_GOV_KEY=...          # registered api.data.gov key, not DEMO_KEY
export REGINTEL_ECFS_MIN_INTERVAL_S=7.2  # optional; 7.2 is the default (the published 500/hour ceiling)
regintel onboard ecfs.docket.23-320
```

Run that command again to resume. The planned `date_disseminated` windows, their frozen end, and the next page offset are in `workflow.backfill_checkpoint`. A completed run does not exit early: the next live onboard opens a delta from that frozen end through a new frozen end. ULS and ICFS use the same command, with no approval flag:

```bash
regintel onboard uls.microwave
regintel onboard icfs.sat
```

ICFS live render needs a browser: `pip install -e ".[browser]" && python -m playwright install chromium`. The connector opens the public home lists and SAT summary pages, then downloads exhibits with plain GETs, at most 6 requests a minute. SES, ITC, and SCL numbers on those lists are left as a coverage gap. It does not build ServiceNow queries or an Advanced Search crawl, and it stops on a CAPTCHA, a login wall, or HTTP 403.

ECFS sends `date_disseminated=[gte]2023-09-01T00:00:00.000Z[lt]...000Z` and pages each window under the 10,000 offset cap. Filings commit every `REGINTEL_ECFS_COMMIT_EVERY` rows (default 2000) and again at the end of each page. A 429 waits for `Retry-After` or backs off exponentially, and every wait is an `audit.event` with action `fetch.backoff`. HTTP 400 `Failed to get filing` is a format bug and is not retried. Other non-JSON bodies stay retryable. Exhibit downloads log `raw.fetch.response_headers.byte_size` from the bytes received, not from a zero `Content-Length`.

To point object storage at the compose MinIO instead of the filesystem:

```bash
pip install boto3
export OBJECT_STORE_URL=s3://regintel:regintelregintel@127.0.0.1:9000/regintel
```

Production swaps `DATABASE_URL`, `OBJECT_STORE_URL`, `AGENT_RUNTIME=grok_cli`, and `FCC_API_DATA_GOV_KEY`. CI keeps `AGENT_RUNTIME=fixture`. `DEMO_KEY` is rejected unless `REGINTEL_ALLOW_DEMO_KEY=1`.

Ask a question that was already extracted (no PDF is opened):

```bash
regintel qa "Which dockets does FCC 24-52 cover?"
```

## Tests

```bash
pytest -q -m "not live"
```

Tests are offline. Nothing is marked `live` in this slice; the marker is how a future capped ULS/ECFS smoke would be selected. `tests/test_acceptance.py::test_smoke_sql` runs the approved `tests/smoke_test.sql` through `psql` (bitemporal correction, `SKIP LOCKED` claim, document re-extract, backfill checkpoint, access observation, robots override, coverage report).

## Architecture

```text
onboard(target)
  policy/autonomy_policy.yaml  ->  workflow/gates.py     hard rules, then the pilot gate
  workflow/engine.py           ->  workflow_run / step / job (SKIP LOCKED) / backfill_checkpoint
  specs/<regulator>/*.yaml     ->  one of the templates (no generated per-source code)
       bulk_file               ULS pipe files, join-until-field-count
       tabular_file            header-row CSV or zip; a named parser when the file is not a header row
       rest_paged              ECFS filings JSON, filter-echo, GET only
       document_harvest        every attachment: GET, then browser_download; native, OCR, vision
       custom_plugin           ICFS fixture + recorded-widget allow-list
  fetch/guard.py               GET/HEAD, robots, no evasion, no crafted portal RPC
  ingest/canonical.py          bitemporal versions; recorded_at is never rewritten
  extract/pdf.py               pymupdf native text, page chunks, bbox locators
  resolution/entities.py       exact FRN merges; name-only queue; affiliated_with
  agents/runner.py             FixtureRunner in CI; Grok CLI flags are not invented
```

State machine for an active spec: `ACCEPTED` → access-policy gate → spec-acceptance gate → backfill-start gate → `BACKFILLING` (checkpointed) → `COMPLETED`. A `status: parked` spec stops in `PARKED` and writes no `raw.fetch` row. A breaking drift opens a `drift_repair` run in `waiting_approval` and does not add an integration version.

Postgres is the only stateful service besides object storage. There is no Redis, Celery, or Temporal. `regintel worker` claims `workflow.job` with `FOR UPDATE SKIP LOCKED`, heartbeats a lease, and runs an onboard through records, per-page and per-document jobs, coverage, and one `workflow.completion` row.

## Worker

Production onboarding is a queue on a Linux VM. The worker process is the platform: it does not call an external assistant, a desktop-automation service, a scheduled keep-alive, or a person.

```bash
sudo systemctl enable --now regintel-worker
regintel enqueue ecfs.docket.23-320
regintel status
```

`deploy/regintel-worker.service` is the supervisor (`Restart=always`). The unit sets `AGENT_RUNTIME=grok_cli`, `REGINTEL_BROWSER_MODE=headless_then_headed`, `REGINTEL_NOTIFY_SINK=log`, and `REGINTEL_EGRESS=vm`. `/etc/regintel/worker.env` holds `DATABASE_URL`, `OBJECT_STORE_URL`, `FCC_API_DATA_GOV_KEY`, `REGINTEL_GROK_BIN` (default `grok` on `PATH`), and `REGINTEL_GROK_MODEL`. The Grok CLI authenticates as that user (`grok login` or `XAI_API_KEY` in the environment). The key is not a CLI argument.

Playwright runs inside the worker. A document job GETs first. On a refusal it opens the public page headless and uses the visible Download link. `REGINTEL_BROWSER_MODE=headless_then_headed` (the unit) tries headed Chromium next, on a private Xvfb the worker starts. `headless` (the code default) does not. Neither mode sets a user agent or hides automation. On the box network (2026-12-06) `www.fcc.gov/ecfs/document` returned Akamai 403 to plain GET, headless Playwright, and headed Playwright under Xvfb. The worker records that as a coverage gap for `REGINTEL_EGRESS` (the unit sets `vm`; the test box is `box`) in `registry.access_observation`. It does not imitate a desktop session. A CAPTCHA or a login wall still parks that job. A browser 403 on the VM network also opens one human gate, `gate:fcc_access_request`, for an FCC allowlist of a declared bot user-agent and IP.

After `REGINTEL_BROWSER_403_STREAK` consecutive browser 403s for one host in a run (default 3), the worker stops GET and browser attempts for the remaining documents on that host. It writes one host-level `access_observation` and a coverage gap on each remaining document, with the same reason.

`AGENT_RUNTIME=grok_cli` runs schema inference, page understanding, extraction fallback, ontology proposals, and the completion summary by spawning the Grok CLI when that binary or `XAI_API_KEY` is present. CI uses `fixture`. When the variable is unset, or `grok_cli` is set and neither the binary nor the key is present, the call is a handoff: `regintel agent pending`, then `regintel agent answer`, then the workflow resumes. A live process that still exports `fixture`, and has no grok binary, hands off as well. The argv contract, and the flags that are assumptions, are in `src/regintel/agents/runtime.py`. Each call writes `audit.agent_run` and `audit.llm_call`. The pilot vision gate still parks before a paid fallback (`spends_money`); the runtime is what runs when that gate is auto. A large ontology change is drafted through the runtime and then parked.

The completion record is one `workflow.completion` row plus `onboard.complete`. `REGINTEL_NOTIFY_SINK` is `log` (stdout, which journald captures), `file` (`REGINTEL_NOTIFY_FILE`), `webhook` (`REGINTEL_NOTIFY_URL`), or `email` (`REGINTEL_NOTIFY_EMAIL`, `REGINTEL_SMTP_HOST`). It is not a chat.

Pacing for a host is one `workflow.host_slot` row shared by every worker. Every request to a paced host, including ECFS planning probes and retries, takes that slot, and the interval is measured from the response. Two requests to that host are never closer than the interval. A 429 pushes `next_allowed_at` out by Retry-After when that is longer than the interval, for every worker. ECFS uses the published 7.2s interval. A host with no published limit has no extra delay. If the process dies, systemd starts it and the next claim reclaims an expired lease from Postgres. A crashed holder can block its host for up to two minutes, which `release` replaces as soon as the response is recorded. `status` prints queue depth, claimed jobs, checkpoint progress, coverage gaps, and completion records.

A filing cap stops between pages. The page that crosses the cap is stored in full, so the loaded count can exceed the cap by less than one page. That checkpoint is marked `capped` and is not the watermark a later full onboard resumes from. An uncapped finish is `completed`.

The foreground worker removes `worker.pid` on SIGTERM.

### Test box

The current persistent box is a bench, not the production target. Postgres there listens on port 5433, and `deploy/box-worker.env.example` is the env file for that bench. `regintel worker --ensure` starts one background process when `/workspace/regintel/worker.pid` is not a live worker. A 15-minute keep-alive may call it. Production does not use that pidfile.

```bash
set -a
. /workspace/regintel/worker.env
set +a
cd /workspace
/workspace/.venv/bin/alembic upgrade head
/workspace/.venv/bin/regintel worker --ensure
```

```bash
*/15 * * * * set -a; . /workspace/regintel/worker.env; set +a; cd /workspace && /workspace/.venv/bin/regintel worker --ensure
```

## Acceptance tests

| ID | Test | What it checks |
|---|---|---|
| AT1 | `test_at1_*` | LO width 51, AN width 38, CP counts line 74,374, daily CP join, extra-pipe quarantine |
| AT2 | `test_at2_bitemporal_correction_and_overlap` | status change closes the belief; `recorded_at` kept; overlap rejected |
| AT3 | `test_at3_backfill_resume` | stop at 4 rows, resume from `backfill_checkpoint`, no duplicate natural keys |
| AT4 | `test_at4_*` | GET-only, 577-way aggregation reconcile within 0.5%, bogus ORDER filter fails echo, `DEMO_KEY` refused outside the mock |
| AT5 | `test_at5_documents_markdown_rendition_and_attachment_coverage` | Markdown within 2% of the probe, a locator on every chunk, `_Rcd` is a rendition, filer uploads reported as `browser_download` |
| AT11 | planned | Attachment coverage counts. Live E2E, not CI: at least 5 filer-upload PDFs downloaded through the browser and extracted |
| AT6 | `test_at6_els_parked_zero_fetches` | `onboard(fcc.els)` is parked, zero fetches, spec file still `status: parked` |
| AT7 | `test_at7_icfs_override_and_crafted_rpc_blocked` | robots override logged at ≤6/min, crafted widget/`table` blocked, coverage gap, SAT row mapped |
| AT8 | `test_at8_entities_frn_merge_and_affiliates` | three SpaceX names, one FRN; name-only matches queued; Astranis is `affiliated_with`, never `same_as` |
| AT9 | `test_at9_qa_from_chunks` | FCC 24-52 dockets 23-320 and 17-108 from `document_text_chunk`, page 1 |
| AT10 | `test_at10_breaking_drift_not_switched` | 52-field LO is breaking drift, human gate, the active version is not replaced |
| smoke | `test_smoke_sql` | approved `smoke_test.sql` |

## Deviations

- The weekly `l_micro.zip` is not in the fixture bundle (the samples README points at a rebuildable cache). AT1 checks the counts file (CP = 74,374 physical lines) and the Phase 3 record yield constant 68,210, and runs the join rule on the daily CP slice (34 physical lines → fewer records). LO/AN widths are checked on the weekly head fixture.
- ECFS reconcile compares the captured aggregation buckets (proceedings `23-320`, express-comment `0`, and disseminated), which are all 577, within 0.5% of each other and of that Phase 3 total. The saved page has 10 filings, so the slice does not page all ~2,108 requests.
- The public ICFS widget is a POST. The guard allows only a replay whose `table`/`filter`/`fields` match a body recorded in the fixture, and only with the robots override. Every other POST is rejected. ECFS has no replay exception.
- `backfill_start` is automatic. Production is `full_history` for every source. `sample` is the fixture mode. A human is asked only for a hard access block, a step that spends money, or a large ontology change. A medium ontology extension gets one sign-off during the pilot.
- Specs checked in as `status: active` are the Phase 3 approval. The spec-acceptance gate records that approval (`Jason`, or `policy:auto` for `bulk_file` when the validator passes) instead of blocking the fixture run.
- `party_kind` has no `contact` value. ULS contact rows are stored as `unknown` with `attrs.entity_type = CL`. ECFS `ORDER` is stored as filing kind `order` (the check constraint has no `agency_issuance`).
- ELS applicant strings reach the review queue from the saved RSS file during cross-source resolution. `onboard(fcc.els)` does not read that file and makes no requests.
- Hard-rule `when` clauses are implemented by rule id. An unknown rule id fails closed. They are not `eval`'d.
- The Grok CLI argv is the contract in `src/regintel/agents/runtime.py`. `--prompt-file`, `--max-turns`, `--disallowed-tools`, the JSON `text` / `usage` fields, and exit code 0 are assumptions taken from the published headless guide and were not executed against a binary in CI. `--always-approve` and `--yolo` are not used. CI uses `AGENT_RUNTIME=fixture`.
- OCR is Tesseract (`pdftoppm` and `tesseract`). The spec field is `extract.ocr: tesseract`. None of the five fixtures needed OCR.

## Open items

- `www.fcc.gov/ecfs/document` stays `browser_download`, pending a re-test from the production VM network. On the box network (2026-12-06) plain GET, headless Playwright, and headed Playwright under Xvfb all got Akamai 403. The worker records a coverage gap for that network and does not evade. A hand-driven desktop Chrome session is not a harvest mode. If the VM is also 403, the remedy is an FCC allowlist request for a declared bot UA and IP, a human gate. The synchronous `regintel onboard` path still records a planned gap until a document job runs. ELS stays parked.
- Register `FCC_API_DATA_GOV_KEY`. `DEMO_KEY` stays mock-only.
- Confirm the assumed Grok CLI flags (`--prompt-file`, `--max-turns`, `--disallowed-tools`) and the JSON `text` / `usage` fields against the binary installed on the VM.
- Run the full-history ULS (`l_micro.zip` + `a_micro.zip`) and full ECFS paging loads. The policy already starts them without a prompt.
- ICFS history the rendered home lists do not show (no bulk archive, no Advanced Search crawl, stale 2017 IBFS open data) is a coverage gap. Only SAT file numbers from those lists are stored under `icfs.sat`.
- Embedding model bake-off (`vector(1024)` is a placeholder).
- Run the live capped onboard once a registered `FCC_API_DATA_GOV_KEY` is in the environment. The acceptance docket is MB Docket 26-302 (confirm the source total with the ECFS API first; a public tracker listed 2 formal filings). `regintel enqueue ecfs.docket.26-302 --max-filings 20 --max-documents 20`, then `regintel worker`, then `regintel status`. A browser block stays a gap. The older 23-320 resume drill (`--max-filings 200 --max-documents 20`) is still the command for that large docket.
