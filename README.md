# reg-data

Phase 4 slice of the Autonomous Regulatory Intelligence Platform. One `onboard(target)` path loads a sample of ULS microwave, ECFS docket 23-320, and ICFS SAT from fixtures into bitemporal Postgres, extracts document text to versioned Markdown, and records a cross-source relationship with evidence. ELS Part 5 stays parked.

The approved design files are copied, not rewritten:

| Approved file | Runtime copy |
|---|---|
| `design/schema.sql` | `migrations/baseline/schema.sql` (Alembic revision `0001_baseline`) |
| `design/artifacts.py` | `src/regintel/contracts/artifacts.py` |
| `design/autonomy_policy.yaml` | `policy/autonomy_policy.yaml` |
| `design/*spec.yaml` | `specs/fcc/` |
| `design/smoke_test.sql` | `tests/smoke_test.sql` |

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

Production swaps `DATABASE_URL`, `OBJECT_STORE_URL`, `AGENT_RUNTIME` (`xai_api` or `grok_cli`), and `FCC_API_DATA_GOV_KEY`. `DEMO_KEY` is rejected unless `REGINTEL_ALLOW_DEMO_KEY=1`.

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
  specs/fcc/*.yaml             ->  one of the templates (no generated per-source code)
       bulk_file               ULS pipe files, join-until-field-count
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

Production onboarding is a queue, not an interactive session. The first deploy is the existing Linux box: Postgres listens on port 5433, the venv and a headed desktop browser are already there, and durable files live under `/workspace`. The box can sleep. A replacement image keeps `/workspace` and drops everything else, so the pidfile, the log, and the object files are under `/workspace/regintel` and `/workspace/.data`, not under `dist`, `build`, `out`, `target`, or `.cache`.

Copy `deploy/box-worker.env.example` to `/workspace/regintel/worker.env` and set `FCC_API_DATA_GOV_KEY`. Then, from `/workspace`:

```bash
set -a
. /workspace/regintel/worker.env
set +a
/workspace/.venv/bin/alembic upgrade head
/workspace/.venv/bin/regintel enqueue ecfs.docket.23-320
/workspace/.venv/bin/regintel worker --ensure
/workspace/.venv/bin/regintel status
```

`regintel worker --ensure` starts one background process when `/workspace/regintel/worker.pid` is missing or the pid is not a live worker, then exits. Calling it again while that process is alive does not start a second one, so a keep-alive can run it every 15 minutes:

```bash
*/15 * * * * set -a; . /workspace/regintel/worker.env; set +a; cd /workspace && /workspace/.venv/bin/regintel worker --ensure
```

`regintel worker` without `--ensure` runs in the foreground and uses the same pidfile. A second foreground start exits when the pidfile already names a live worker.

Queue state is in Postgres. Bytes are in `OBJECT_STORE_URL` (`file:///workspace/.data/objects`). After the box sleeps, the same process keeps going; a dead database socket is dropped and the loop tries again. If the process dies, the job lease expires and the next `--ensure` claims it from `workflow.backfill_checkpoint` with no duplicate filings. `status` prints queue depth, claimed jobs, checkpoint progress, coverage gaps, and completion records.

Pacing for a host is one `workflow.host_slot` row shared by every worker. ECFS uses the published 7.2s interval. A host with no published limit has no extra delay. A 429 uses Retry-After. Document jobs GET first and, on a refusal, open the public page in the headed desktop browser and use its Download link. `REGINTEL_BROWSER_MODE=headed` is the default and uses `DISPLAY` (no Xvfb on this box). `headless` is the other mode. Neither sets a custom user agent or hides automation. A CAPTCHA, a login wall, or a 403 from the browser parks the document job and the rest of the onboard continues. Vision fallback parks the same way because it spends money. A large ontology change parks. `REGINTEL_NOTIFY_URL`, when set, receives one POST of the completion record; the audit event `onboard.complete` is always written.

`Dockerfile`, Compose, and `deploy/regintel-worker.service` are the later production option (Xvfb in the image, Postgres in Compose or on the unit's host). They are not required on the current box.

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
- Grok CLI argv is unconfirmed, so `GrokCLIRunner` refuses to run rather than invent flags. CI uses `FixtureRunner`.
- The worker image installs Tesseract and ocrmypdf. None of the five fixtures needed OCR.

## Open items

- The synchronous `regintel onboard` path still records a planned gap for filer uploads. The worker's document jobs run the browser download. A browser 403, challenge, CAPTCHA, or login wall parks that job and is not evaded. ELS stays parked; scripted GET and headless Chrome were both 403 there.
- Register `FCC_API_DATA_GOV_KEY`. `DEMO_KEY` stays mock-only.
- Confirm headless Grok CLI flags, then implement `GrokCLIRunner` behind the same port.
- Run the full-history ULS (`l_micro.zip` + `a_micro.zip`) and full ECFS paging loads. The policy already starts them without a prompt.
- ICFS history the rendered home lists do not show (no bulk archive, no Advanced Search crawl, stale 2017 IBFS open data) is a coverage gap. Only SAT file numbers from those lists are stored under `icfs.sat`.
- Embedding model bake-off (`vector(1024)` is a placeholder).
- Run the live capped onboard once a registered `FCC_API_DATA_GOV_KEY` is in the environment: `regintel enqueue ecfs.docket.23-320 --max-filings 200 --max-documents 20`, kill the worker after the first checkpoint, start it again, and read `regintel status`. A browser block stays a gap.
