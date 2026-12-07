> Frozen 2026-12-07. Planning history only. Current rules are `docs/ENGINEERING.md`, `docs/ARCHITECTURE.md`, and `AGENTS.md`.

# Phase 4 brief — minimal end-to-end slice

For a coding agent working in **https://github.com/Jason-Kim1023/reg-data**. Design-only files already live on the box at `/workspace/regintel/design/`. **Do not push to GitHub** unless Jason explicitly asks.

Status as of 5 Dec 2026, America/New_York. Phase 3 decisions are settled (see the Phase 3 Page). This brief is the build plan for the first running slice.

## Goal

Stand up the modular monolith far enough that a single `onboard(target)` path can:

1. Ingest a **sample** of ULS microwave (bulk files) into bitemporal canonical tables.
2. Ingest ECFS docket **23-320** filings plus **every attached document** (FCC-issued PDFs on `docs.fcc.gov` and filer uploads on `www.fcc.gov/ecfs/document`), and store versioned Markdown in Postgres.
3. Load ICFS SAT from **fixtures** plus a short, logged, UI-equivalent crawl under the recorded robots override, and extract the two saved exhibits.
4. Resolve exact-FRN parties automatically; queue name-only matches; record **affiliates as `affiliated_with`, never `same_as`**.
5. Answer one cited question from `document_text_chunk` without fetching the original PDF.

The dev mock uses `history_mode=sample`. Production onboarding always uses `full_history` for every source, including ICFS and (once un-parked) ELS, and captures every attachment as full text. A recent list is not a production scope. ELS stays parked until its host is reachable.

## Slice scope

| Source | In the mock / this slice? | What to build |
|---|---|---|
| ULS microwave (`uls.microwave`) | Yes | `bulk_file` template; sample of `l_micro.zip` / a daily delta; resumable backfill |
| ECFS 23-320 (`ecfs.docket.23-320`) | Yes | `rest_paged` + `document_harvest`; filings plus every attachment. `docs.fcc.gov` is a plain GET. `www.fcc.gov/ecfs/document` is `browser_download`, pending a re-test from the production VM network. On the box network every automated client tried got Akamai 403 |
| ICFS SAT (`icfs.sat`) | Yes | `custom_plugin` / browser mode; fixtures + slow UI-equivalent crawl; exhibit GETs |
| ELS Part 5 (`els.part5`) | **No — parked** | Keep `els_part5.spec.yaml` in the repo as `status: parked`. `onboard(fcc.els)` must exit parked and make **no** live fetches |

Out of this slice: live ELS crawling; a full embedding bake-off; Temporal. Filer-upload PDFs are in scope. The `browser_download` harvest that fetches them is specified and not yet executed (see AT11). OCR (ocrmypdf/Tesseract) and the audited vision fallback are part of document capture even though the five fixture PDFs were born-digital and did not need them.

## Stack

- Python 3.12+, uv, ruff, typ checking (mypy or pyright)
- FastAPI + a small review-console later (API-only is fine for this slice)
- PostgreSQL 17 + pgvector + pg_trgm + btree_gist; SQLAlchemy 2 + Alembic
- Pydantic v2 contracts
- Postgres-native orchestration (`workflow_run` / `workflow_step` / `job`, `SKIP LOCKED`); Orchestrator port, no Temporal
- httpx / polars for bulk; Playwright in a container for ICFS
- Document extract: pymupdf + docling (native), **ocrmypdf + Tesseract in the image now**, Grok vision as audited fallback
- Object storage: S3 API (MinIO in the mock)
- Agents: `AgentRuntime.complete` — `FixtureRuntime` in CI, `GrokCLIRuntime` on the VM. The production runtime is the bare-metal Grok CLI as a subprocess (`AGENT_RUNTIME=grok_cli`), not a chat assistant. The argv contract, and which flags are assumptions, is in `src/regintel/agents/runtime.py`.

## What to port from `/workspace/regintel/design`

Copy these files into the repo and treat them as the source of truth for v1. Do not “improve” policy or access rules while porting.

| File | Goes to (suggested) | Notes |
|---|---|---|
| `schema.sql` | `migrations/` baseline (Alembic from this DDL) | 67 tables, 14 schemas. Includes `registry.robots_override`, `registry.access_observation`, `quality.coverage_report`, document text tables, `workflow.backfill_checkpoint` |
| `artifacts.py` | `src/regintel/contracts/artifacts.py` | 15 artifact models including `CoverageReport`; `AutonomyPolicy` with `robots` |
| `artifacts.schema.json` | `src/regintel/contracts/` (CI artifact) | Regenerated from the Pydantic models |
| `source_spec.schema.yaml` | `src/regintel/contracts/` | JSON Schema for specs |
| `uls_microwave.spec.yaml` | `specs/fcc/` | `status: active`; `production_mode: full_history` |
| `ecfs_docket.spec.yaml` | `specs/fcc/` | `status: active`; secret ref; `docs.fcc.gov` `in_scope`; filer uploads `browser_download` |
| `icfs_sat.spec.yaml` | `specs/fcc/` | `status: active`; recorded `robots_override`; UI-equivalent only |
| `els_part5.spec.yaml` | `specs/fcc/` | **`status: parked`** — do not wire a live connector |
| `autonomy_policy.yaml` | `policy/autonomy_policy.yaml` | 7 hard rules; robots default `respect` + ICFS override; history modes |
| `smoke_test.sql` | `tests/` or `migrations/` smoke | Must keep passing after the Alembic baseline |

Supporting context (do not need to compile): `/workspace/regintel/fcc_source_research.md`, `/workspace/regintel/samples/` (fixtures with URL + ET timestamps), `/workspace/regintel/extract_probe.py`.

Suggested layout (from the Phase 2 design; trim if needed, do not invent a second stack):

```
reg-data/
  pyproject.toml
  docker-compose.yml          # postgres17+pgvector, minio
  migrations/                 # Alembic from schema.sql
  policy/autonomy_policy.yaml
  specs/fcc/                  # the four specs
  src/regintel/
    contracts/
    registry/ workflow/ runtime/ agents/ extract/
    connectors/templates/     # bulk_file, rest_paged, html_table, document_harvest
    fetch/ ingest/ mapping/ resolution/ validation/ search/ api/
  tests/golden/               # copied samples
```

## Hard rules (non-negotiable)

- **GET and HEAD only.** Never POST/PUT/PATCH/DELETE to a regulator. ECFS write endpoints would create an official filing. Block them at the egress proxy and in `access.allowed_methods`.
- **No evasion.** A CAPTCHA, login wall, or WAF/Akamai **403 from the browser itself** is recorded (`registry.access_observation`, one row per network) and stops that document host. Do not rotate IPs, spoof clients, imitate a human, hide automation, or reuse someone else's cookies. A scripted 403 is not the end when an automated browser on that network is served the file: the next step is `browser_download` (a real page view plus the page's Download control). If that browser itself is blocked, write a `CoverageReport` gap. `www.fcc.gov/ecfs/document` is `browser_download` pending a re-test from the production VM network: on the box network (2026-12-06) plain GET, headless Playwright, and headed Playwright under Xvfb all got Akamai 403, while a hand-driven desktop Chrome session was served and is not a harvest mode. If the VM network is also 403, the remedy is an FCC allowlist request for a declared bot UA and IP, tracked as a human gate.
- **Robots.** Default is **respect**. Fetching a `disallow_all` host requires a row in `registry.robots_override` **and** a matching entry in `autonomy_policy.robots.override.approved` (approver, date, reason), plus a stricter rate limit and request logging. ICFS already has that override (Jason, 2026-12-05, “public regulatory records, UI-equivalent access only”, ≤6 req/min, concurrency 1, ≥10 s delay). No other source does.
- **No custom queries to internal portal APIs** (`no_crafted_internal_rpc`, decision: `block`). ICFS may replay widget/page calls the public UI itself sends. Do not invent `table` / `filter` / `fields`. No `/api/now/table`. No login. No CSV/Excel `list.do` exports.
- **Secrets via env / a secret manager**, never in the repo or in prompts. ECFS: `secret://fcc/api_data_gov_key` (Jason will register an api.data.gov key). **`DEMO_KEY` is only for mock smoke tests.**
- Public PII may be stored, tagged in the spec, with a per-jurisdiction flag. Affiliates stay separate parties linked by `affiliated_with`.

## Dev mock

`docker-compose.yml` starts:

- Postgres 17 with pgvector (and pg_trgm, btree_gist)
- MinIO (S3 API)

Same application code as production. Config is the only difference (`DATABASE_URL`, `OBJECT_STORE_URL`, `AGENT_RUNTIME=fixture` in CI, secret env vars). Playwright runs in a container with an egress allowlist. OCR packages (`tesseract-ocr`, `ocrmypdf`) are in the worker/container image even though the current fixtures are born-digital.

## AgentRunner and CI

```text
AgentRunner.run(AgentRunRequest) -> AgentRunResult
  runtime = fixture | xai_api | grok_cli
```

- **CI:** `AGENT_RUNTIME=fixture` only. No live Grok calls, no live FCC fetches beyond what a recorded fixture already contains (optional: a tightly capped ULS/ECFS smoke against public official feeds if the job is explicitly marked as such — default off).
- **VM:** `AGENT_RUNTIME=grok_cli`. The worker spawns the Grok CLI. Configurable binary (`REGINTEL_GROK_BIN`, default `grok`), model (`REGINTEL_GROK_MODEL`, default `grok-4.6`), and timeout (`REGINTEL_GROK_TIMEOUT_S`, default 600). Prompts and outputs are stored and referenced from `audit.agent_run.logs_sha256`; `audit.llm_call` stores the prompt hash, model, tokens, and status. Schema inference, page understanding, extraction fallback, ontology proposals, and summaries all use this interface.
- **Invocation (documented flags):** `grok --no-auto-update --cwd DIR -m MODEL --output-format json --prompt-file FILE --max-turns 1 --disallowed-tools Bash,WebFetch,WebSearch`. The short headless page documents `--no-auto-update`, `-m`, `--cwd`, and `--output-format`. `--prompt-file`, `--max-turns`, and `--disallowed-tools` are taken from the longer headless user guide and are **assumptions** until the VM's binary is checked. The assumed JSON object has `text` and `usage.input_tokens` / `usage.output_tokens`. Exit 0 is success. The timeout is the worker's, not a CLI flag. The API key is never an argument. `--always-approve` and `--yolo` are not used.
- Every agent step emits one artifact that validates against its contract, or the step fails.

## History and coverage

- Mock: `sample` (checkpoint `sample_limit`). CI only.
- Production: `full_history` for every source, plus full-text attachment capture. Not a sample and not a recent list.
- Emit a `CoverageReport` at the end of every production onboard. For every source with attachments the report includes total, downloaded, extracted, OCR'd, and gaps with reasons.
- An onboard is done when that report exists, the loaded record count is compared to the source's reported total, and one completion report is written. There is no intermediate human check-in.
- Pace at the published or legal limit. Where a source has no published limit, do not add a courtesy cap. Back off on 429 / Retry-After or other server pushback. Do not add keys or accounts to exceed a published limit; ask for a higher limit.
- Retries, timeouts, restarts, resume, and pacing are automatic.
- Human gates are only: a hard access block (CAPTCHA, login wall, or a 403/challenge to the browser itself), anything that spends money, and a large ontology change (a new or redefined shared concept). During the pilot a medium ontology extension gets one quick sign-off. Small source-specific attributes are automatic.
- The always-on worker is `regintel worker` on a Linux VM. systemd (`Restart=always`) is its supervisor. Playwright is in-process: headless first, then headed under a private Xvfb when `REGINTEL_BROWSER_MODE` is `headed` or `headless_then_headed`. Completion goes to `REGINTEL_NOTIFY_SINK` (`log`, `file`, `webhook`, or `email`). `regintel worker --ensure` is a pidfile convenience for the current test box, not the VM design. The worker does not depend on an external assistant, a desktop-automation service, a scheduled routine, or a human relay.
- Document runs are resumable and idempotent. Checkpoint the attachment cursor. A re-run matches `doc.document_version` on raw sha256 and does not insert a second active markdown row for the same bytes.

## Acceptance tests

These are the exit criteria for the slice. Automate what you can; AT9 may be a golden Q&A fixture.

- **AT1 ULS parse.** A CP sample yields 68,210 records from 74,374 physical lines; every LO row has 51 fields and every AN row 38; the one SF row with an extra pipe is quarantined (see Phase 3 notes). In the mock, assert the same rules on the fixture slice, not necessarily the full weekly file.
- **AT2 ULS bitemporal.** A delta that changes license status closes the prior version; a correction keeps transaction time; overlapping beliefs are rejected.
- **AT3 Backfill resume.** Stop mid-run, resume from `backfill_checkpoint`, no duplicate keys.
- **AT4 ECFS.** GET-only paging of 23-320 reconciles within 0.5% of aggregations; a deliberately bogus filter fails a filter-echo check. Production key from env; `DEMO_KEY` only in mock smoke tests.
- **AT5 Documents.** The three FCC PDFs (`DA-25-613A1`, `DA-25-613A1_Rcd`, `FCC-24-52A1`) and two ICFS exhibits get an active Markdown row within 2% of the Phase 3 probe character counts, with page locators on every chunk. `_Rcd` is linked as a rendition of the same order, not a second document. The ECFS coverage report records filer uploads as `browser_download` (total / downloaded / extracted / OCR'd / gaps). It does not record them as `access_pending` or as "not fetched".
- **AT11 Attachment coverage.** A docket or source onboarding counts as done only when attachment coverage is reported (total, downloaded, extracted, OCR'd, gaps with reasons) and every reachable attachment has an active markdown row in `doc.document_text` with page locators on its chunks. Harvest order is native text, then OCR (ocrmypdf/Tesseract), then the audited vision fallback. A non-PDF attachment is extracted where feasible; otherwise it is a coverage gap with a reason. **Live E2E (not CI):** on docket 23-320, at least 5 filer-upload PDFs are downloaded through the browser path and extracted to markdown. Five is the size of the SpaceX filing set that a metadata-only load could not answer. The browser_download harvest is a planned implementation; CI checks the ladder and the coverage shape, not a live FCC download.
- **AT6 ELS parked.** `onboard` of `fcc.els` / `els.part5` ends in a parked / skipped state, issues **zero** live requests, and leaves the spec `status: parked`.
- **AT7 ICFS override.** Onboarding proceeds under the recorded robots override (logged, ≤6 req/min). Crafted widget `table`/`filter` values are blocked by `no_crafted_internal_rpc`. Fixtures still map to the ontology. A `CoverageReport` lists SAT history the public UI does not show.
- **AT8 Entities.** The three SpaceX ULS names merge on FRN `0025897208`. ELS/ECFS SpaceX name matches go to the review queue (no FRN). Astranis ICFS (`Astranis Projects USA LLC`, FRN `0032990756`) and ECFS (`Astranis Space Technologies Corp.`) are proposed as `affiliated_with`, never `same_as`.
- **AT9 Q&A.** Grok (or the fixture runner in CI) answers which dockets FCC 24-52 covers (23-320 and 17-108) from `document_text_chunk` with a page-1 citation, without opening the PDF.
- **AT10 Drift.** A fixture with 52 LO fields raises breaking drift and goes to a human; ingest of the live version is not auto-switched.

Also keep the existing `smoke_test.sql` passing on the Alembic baseline (bitemporal correction, job claim, document re-extract, backfill checkpoint, access observation, robots override, coverage report).

## Implementation order (suggested)

1. Repo skeleton, Compose, Alembic baseline from `schema.sql`, contracts package, policy loader, `smoke_test.sql` in CI.
2. Workflow engine (runs, steps, jobs, gates, reaper, `backfill_checkpoint`) + `AgentRunner` with `FixtureRunner`.
3. `bulk_file` + ingest writers; ULS sample through shadow and a sample backfill (AT1–AT3).
4. `rest_paged` + `document_harvest` + `document_extract` for ECFS 23-320, including filer uploads via `browser_download` (AT4–AT5, AT9, AT11).
5. ICFS fixture path + guarded browser fetch under the override (AT7). Hard-wire AT6 so ELS cannot be activated by accident.
6. Entity resolution (AT8) and a synthetic drift fixture (AT10). Review-queue API as needed for human gates.

## References

- Phase 1 Page: https://cursor.com/canvas/store-4e33f131-03d7-48f1-8b3c-dfba5444c9da/58addd42-fa8e-4d01-988d-e77149a680e6
- Phase 2 Page: https://cursor.com/canvas/store-4e33f131-03d7-48f1-8b3c-dfba5444c9da/44d5f6e5-f5ef-49f6-8bcc-63feb7e81917
- Phase 3 Page: https://cursor.com/canvas/store-4e33f131-03d7-48f1-8b3c-dfba5444c9da/2040b925-5727-4ea8-9e46-9e2bf1154bfa
