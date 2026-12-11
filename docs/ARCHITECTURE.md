# Architecture (target structure)

Status: **proposal for approval.** Describes where the repo is going, not where it is. The current state and what happens to each file is in `CONSOLIDATION_INVENTORY.md`. How to build on it is in `ENGINEERING.md`.

## 1. The idea in one paragraph

You name a source. Grok reads `AGENTS.md`, then the playbook for that kind of source, then calls the platform's tools. Each tool does one job and records what it did in Postgres. When the checks pass, one completion report is written. Nothing about a source is hard-coded: a source is a spec file plus a playbook entry, and every capability exists once, as a tool.

## 2. Three layers

```mermaid
flowchart LR
  K["Knowledge<br/>AGENTS.md, playbooks,<br/>policy, specs"] --> G["Grok<br/>reads, decides, calls tools"]
  G --> T["Tools<br/>regintel commands<br/>(one per capability)"]
  T --> S["State<br/>Postgres + object store"]
  S --> G
```

| Layer | Holds | Rule |
|---|---|---|
| **Knowledge** (markdown + YAML) | How to onboard each type of source, definition of done, autonomy policy, lessons learned, source specs | Grok reads it; humans review it in PRs. If a lesson isn't here, the next session will repeat the mistake |
| **Tools** (Python, `regintel <group> <verb>`) | Every capability: fetch, download, extract, OCR, audit, report | One implementation each, typed inputs and outputs, tested. The worker and a Grok session call the same ones |
| **State** (Postgres, object store) | Records, documents, jobs, audit trail, coverage, link-to-file ledger | All progress lives here, so any session or restart resumes without memory |

Grok never touches the database or the network directly. It calls tools; tools enforce the access guard and write the audit trail.

## 3. Folder tree

```text
reg-data/
├── AGENTS.md                    # entry point for the Grok CLI
├── README.md                    # what it is, quickstart, links (short)
├── docs/
│   ├── ARCHITECTURE.md  ENGINEERING.md
│   ├── decisions/               # one short file per decision (ADR)
│   └── history/                 # PLAN.md, PHASE4_BRIEF.md (frozen)
├── playbooks/                   # KNOWLEDGE: see §5
├── policy/autonomy_policy.yaml  # KNOWLEDGE: hard rules, gates, definition_of_done
├── specs/<regulator>/<source>.spec.yaml     # KNOWLEDGE: one recipe per source
├── migrations/                  # baseline + versions; schema.sql lives only here
├── deploy/                      # regintel-worker.service, worker.env.example
├── samples/<source>/            # fixtures, one copy
├── tests/
│   ├── unit/  integration/  acceptance/
│   └── fixtures/  golden/
├── .github/workflows/ci.yml
└── src/regintel/
    ├── cli/                     # thin argparse, one module per group + registry.py
    ├── contracts/               # artifacts.py, source_spec schema (single copy)
    ├── config.py  db.py  policy/
    ├── workflow/                # engine, gates, queue (jobs, leases, checkpoints)
    ├── agents/                  # Grok CLI runtime, notify sinks, prompts/
    ├── fetch/                   # guard, http, browser, display, store, secrets, ledger
    ├── connectors/
    │   ├── templates/           # bulk_file, rest_paged, document_harvest, portal_crawl
    │   └── parsers/             # source quirks the spec can't express (ecfs_paging, icfs_page, parties)
    ├── ingest/                  # canonical (bitemporal), documents
    ├── extract/                 # pdf, ocr, office, locators, persist
    ├── resolution/              # entity matching
    ├── validation/              # audit.py, report.py, drift.py
    ├── search/                  # chunk search + cited answers
    ├── runtime/                 # worker (handler table), onboard, pipelines facade, platform
    └── api/
```

What is gone: `design/` (tag `design-approved-v1`), `extract_probe.py`, and the scratch trees `live/` and `main-src/` (never tracked; listed in `.gitignore`). `runtime/supervise.py` stays; the worker CLI uses it. `runtime/pipelines.py` stays as the import path. The implementations are the per-source modules named in §11.

`tests/` mirrors `src/`. Each tool has a unit test and at least one fixture-based integration test.

## 4. Tool catalog

Every tool is a function with typed inputs and outputs (pydantic) in the package that owns it, one CLI subcommand, and a test. `regintel tools --json` lists them all, with their schemas, so Grok can discover them instead of guessing. **Planned** means it does not exist yet; **exists** means the command is in PR #5.

Every tool writes to `audit.event`, accepts `--dry-run` when it changes data, and exits non-zero with a machine-readable reason on a block.

### Control

| Tool | Purpose | In → Out | Absorbs |
|---|---|---|---|
| `onboard <target>` | Enqueue and run the whole flow for a scope | target, history mode → run id, completion report | `cli onboard`, `runtime/onboard.py`, `run_live.py` (exists) |
| `enqueue`, `worker`, `status` | Queue, execute, inspect | scope → job rows, progress, gaps | exists |

### Learn the source

| Tool | Purpose | In → Out | Absorbs |
|---|---|---|---|
| `source discover <target>` | List the sources for a target from orchestrator seeds | seeds, queries → `SourceDiscoverySpec` per source, coverage gaps | `workflow/discover.py` (exists) |
| `spec validate <target>` | Check a spec against the source schema | spec → pass or a list of errors | `connectors/spec_check.py` (exists) |
| `schema review` | Print concepts, tables, and overlap for a proposed change | proposal → overlap, gate | `validation/schema_review.py` (exists) |
| `spec probe <target>` | One sample: fixture when live HTTP is off; one GET of the first page or the first CSV when it is on. A live tabular GET writes `registry.access_observation` | spec → reported total, field names, attachment patterns | `connectors/spec_check.py` (exists) |

### Collect

| Tool | Purpose | In → Out | Absorbs |
|---|---|---|---|
| `fetch get <url>` | Guarded GET: allow-list, robots, pacing, 429 `Retry-After`; stores bytes with sha256 | url, source key → `raw.fetch` row, object, or a block | `fetch/sample.py`, `fetch/guard.py`, `http.py` (exists) |
| `fetch browser-download <url>` | Public-UI download via Playwright; the file is bound to the URL when saved | url, source key → file, or a block | `fetch/browser.py` (exists). A remaining block is the orchestrator's desktop rung, ADR 0011 |
| `import <target>` | Load already-fetched files, link existing document rows, or load one browser-saved `tabular_file` | raw dir, database, or `--file` + `--source-url` + `--obtained-via browser_download` → source records through the spec parser | `runtime/import_existing.py` (exists) |
| `harvest plan <scope>` | Enumerate every attachment link from stored records into the ledger | scope → `harvest_item` rows, expected total | `enumerate_attachments.py`, `browser_queue*.json` (exists) |
| `harvest run <scope>` | Walk the ledger through the access ladder, paced | scope → items stored or gap-with-reason | `document_harvest.py`, `worker.handle_document`, `next_batch.sh` (exists) |
| `crawl portal <spec>` | Enumerate and crawl a JavaScript portal through its public UI; resumable | spec → records, exhibits, state | `connectors/templates/portal_crawl.py`; ICFS uses `icfs_page.py` (exists) |

### Understand

| Tool | Purpose | In → Out | Absorbs |
|---|---|---|---|
| `ingest records <scope>` | Fetch and write records as bitemporal versions | scope → counts vs reported total | `pipelines.py` (ULS/ECFS/ICFS), `main_ecfs.py` (exists, will split by template) |
| `ingest document <file> --item <id>` | Store a file against a ledger item; version and link it | file, item → `doc.*` rows | `worker._store_attachment`, `ingest_ecfs_docs.py` (exists) |
| `extract run <document>` | Re-extract one stored document (native PDF or office) | document id → text version, chunks, locators | `extract/pdf.py`, `extract/office.py`, `persist.py` (exists) |
| `extract ocr`, `extract backfill-locators` | OCR empty or low-text PDFs with Tesseract word boxes. Claim one document at a time (`SKIP LOCKED`, optional shard) and commit it. A later pass sees new low-text PDFs. Fill missing locators | scope → updated text versions, page locators | `extract/ocr.py`, `extract/service.py` (exists) |
| `resolve parties` | Merge current parties that share a normalized name of at least three characters and at most one identifier. Commit in batches. Look the name up by index. Queue a resemblance that shares a token | parties → superseded duplicates, `same_as`, review queue | `resolution/entities.py` (exists) |
| `repair parses` | Restore facts superseded by a parser version that did not read their file, and drop that version stamp. A second run changes nothing | — → restored count | `ingest/repair.py` (exists) |

### Check and use

| Tool | Purpose | In → Out | Absorbs |
|---|---|---|---|
| `audit attachments <scope>` | Compare each file's content with its filing's metadata; find byte-identical groups and misplaced files | scope → report: ok, weak, suspicious, with evidence | `validation/audit.py` (exists) |
| `audit apply-moves <report>` | Quarantine suspicious files; never delete; idempotent; dry-run first | report → quarantine audit rows | `validation/audit.py` (exists) |
| `coverage <scope>` | Expected vs stored vs extracted vs OCR'd vs gaps with reasons | run → coverage rows | `validation/report.py`, `pipelines.write_coverage` (exists) |
| `report <run>` | Check every `definition_of_done` item and write the one completion record | run → pass/fail per item, `workflow.completion` | `validation/report.py`, `worker.handle_complete` (exists) |
| `drift check <source>` | Detect format drift; open a repair run | source → drift level | `validation/drift.py` (exists) |
| `search <query>` | Search chunks and return cited passages (page and box) | query, scope → passages with locators | `search/fts.py` Postgres full-text. `regintel qa` is the same command. Embeddings deferred |

A tool absorbs code: it does not wrap it. When a tool lands, the script it replaces is deleted in the same PR.

## 5. Playbooks

Playbooks are short markdown files (about a page each) that tell Grok what to do, which tools to call, how to know a step is done, and when to stop. Source *types* get playbooks; individual regulators get a facts file. `ENGINEERING.md` §5 says how to write one.

| File | Covers | Status |
|---|---|---|
| `playbooks/README.md` | Index and the playbook template | written |
| `playbooks/onboard-source.md` | The master loop for any source: define, learn, collect, understand, check, report | written |
| `playbooks/source-types/docket-comment-system.md` | Dockets with filings and attachments (ECFS) | written |
| `playbooks/source-types/filing-portal.md` | JavaScript portals with applications and exhibits (ICFS) | written |
| `playbooks/source-types/bulk-database.md` | Pipe or CSV bulk files (ULS) | written |
| `playbooks/source-types/rest-api.md` | Paged JSON APIs with published limits | written |
| `playbooks/steps/attachment-harvest.md` | Access ladder, ledger, download-time mapping | written |
| `playbooks/steps/extract.md` | Native, OCR, non-PDF, locators | written. The planned name was `extraction.md`; the file that landed is `extract.md` |
| `playbooks/steps/validation-and-done.md` | Coverage, content audit, completion report | written |
| `playbooks/steps/access-blocks.md` | CAPTCHA, login, 403: stop, record, report | written |
| `playbooks/steps/repair-and-drift.md` | Drift, repair loop, when to park | written |
| `playbooks/sources/fcc.md` | FCC hosts, rate limits, Akamai behavior, per-network observations | written (facts). Long research is frozen in `docs/history/fcc_source_research.md` |
| `playbooks/lessons-learned.md` | Dated lessons, newest first, each linking the fix | written |

Each PR that creates or changes a tool writes the matching playbook section in the same PR.

## 6. How an onboarding run flows

```mermaid
flowchart LR
  A["Define source<br/>target + spec"] --> B["Grok reads<br/>AGENTS.md + playbook"]
  B --> C["Calls tools<br/>in playbook order"]
  C --> D["State in Postgres"]
  D --> E["Validate<br/>coverage + audit"]
  E -->|pass| F["Completion report"]
  E -->|fail| C
```

1. **Define.** `regintel onboard <target>` (or a Grok prompt such as "onboard ecfs docket 23-320, full history"). If no spec exists, Grok writes one with `spec validate` and `spec probe`.
2. **Read.** Grok reads `AGENTS.md`, then `playbooks/onboard-source.md`, then the source-type playbook. These name the tools and the order.
3. **Collect and understand.** Tools run under the autonomy policy: retries, pacing, restarts and resume are automatic. Each step writes its result and checkpoint to Postgres.
4. **Validate.** `audit attachments`, `coverage`, then `report` checks `definition_of_done` in `policy/autonomy_policy.yaml`. A failure routes back to the step that owns it. The repair loop is capped (3 tries per stage in pilot, then PARKED with the evidence).
5. **Report.** One completion record and one notification, against the definition-of-done checklist. No check-ins before that.

**Human gates** open only for: a hard access block (CAPTCHA, login wall, browser-level 403 or challenge), spending money (vision fallback, paid APIs), or a large ontology change. Everything else is automatic, per the policy file.

**Access ladder** (decided 2026-12-06, desktop rung 2026-12-10). Plain GET or HEAD, then Playwright (headless, then headed under a private Xvfb), then a real desktop browser used by the orchestrator as a person's action. On a CAPTCHA, login wall, or browser 403 or challenge, record a coverage gap in `registry.access_observation` (per egress) and leave the run waiting on `gate:access_block`. A browser 403 on the FCC VM path also opens `gate:fcc_access_request`. The engine does not drive a desktop browser. It records `needs_desktop_browser`. A file a person already saved is `regintel import --file --source-url --obtained-via browser_download` (`playbooks/steps/access-blocks.md`, ADR 0011). The production target is a headless Linux VM.

Jason has scraped ECFS and ICFS with Playwright from his own network. The Akamai 403s on `www.fcc.gov/ecfs/document` were seen only from the Grok Bot box (datacenter egress), likely IP reputation, not a failure of Playwright. The first step once the worker is on the VM is a re-test of document harvest on a few 23-320 attachment URLs, recorded for egress=`vm`. The 23-320 desktop-browser harvest on the box is a one-time bench exception, documented as history only, not a harvest mode.

### Worker and Grok CLI share the tools

```mermaid
flowchart LR
  W["regintel worker<br/>systemd on the VM"] --> T["regintel tools"]
  G["Grok CLI session<br/>(interactive or headless)"] --> T
  T --> S["Postgres + object store"]
```

| | Worker | Grok CLI session |
|---|---|---|
| Runs as | `regintel worker` under systemd (`Restart=always`), `AGENT_RUNTIME=grok_cli` | `grok` in the repo checkout |
| Reads | Policy and specs; runs the template flow | `AGENTS.md`, playbooks |
| Decides | Queue order, retries, pacing; Grok steps (spec writing, page understanding, repair) may call an allow-listed set of `regintel` tools | The next step, within the playbook |
| Acts through | Python calls into the tools; worker Grok steps may call the same allow-listed tools | `regintel …` commands in a shell |
| Survives a restart | Yes: jobs and checkpoints in Postgres | Yes: re-read the playbook, run `regintel status` |

`agents/runtime.py` calls the Grok CLI with `--max-turns 8`. WebFetch and WebSearch are denied. Bash may run only the commands in `ALLOWED_REGINTEL`. The `grok` binary was not installed here on 2026-12-07, so those flags were not re-checked against `--help`. A fake binary tests the argv.

Putting the repo on the VM means cloning it, setting env (`DATABASE_URL`, `OBJECT_STORE_URL`, `FCC_API_DATA_GOV_KEY`), logging the CLI in, and running `alembic upgrade head`. Grok does not need the repo's code in its prompt: `AGENTS.md` is what it reads.

## 7. State

Postgres stays the only stateful service besides object storage. Schemas unchanged: `raw`, `canonical`, `ontology`, `doc`, `graph`, `evidence`, `workflow`, `audit`, `quality`, `registry`, `search`.

One addition (migration `0004_harvest_item`; `0003` was already the capped-checkpoint revision): **`workflow.harvest_item`**, the link ledger. One row per expected attachment: scope, URL, expected filing, status, method, stored sha256, observed time, and gap reason. A file is bound to its URL when GET or Playwright saves it, and it reaches a filing only through this row. This replaces the JSON files in `live/docs/` (`batch*_urls.json`, `requeue*.json`, `solo_map*.tsv`) and the after-the-fact matcher.

## 8. Consolidation map (summary)

Full per-file table: `CONSOLIDATION_INVENTORY.md`.

| Today | Becomes |
|---|---|
| `design/*` (10 files, identical to runtime copies) | deleted; git tag `design-approved-v1` |
| `runtime/pipelines.py` | split into `connectors/templates/*` and `ingest/` by source type |
| `worker.try_ocr`, `live/docs/ocr_db.py` | `extract/ocr.py`, `extract ocr` (live version wins) |
| `worker` "not a PDF" gap, `ingest_ecfs_docs.py` | `extract/office.py`, `ingest/documents.py` |
| `live/docs/audit_*.py` (12 files), `ingest_downloads.py` | `validation/attachment_audit.py`, `audit …` |
| `live/docs/*.json` run state (~190 files) | `workflow.harvest_item` rows; files archived |
| `live/crawl_icfs.py`, `enumerate_icfs_sat.py` | `connectors/templates/portal_crawl.py` |
| `live/run_live.py`, `main_ecfs.py`, `fetch_*.py`, patches, `.bak` | deleted (PR #5 fixed what they patched) |
| `search/qa.py` (fixture-bound) | real `search` tool |
| `main-src/` | deleted after #4 and #5 merge |

## 9. Migration sequence

Small PRs, each leaves tests green and deletes what it replaces. Docs PR (#7) and the document-capture and worker PRs (#4, #5) are on `main`. PRs 1–10 each merge to `main` before the next one starts.

| # | PR | Result |
|---|---|---|
| 0 | This docs PR: `ARCHITECTURE.md`, `ENGINEERING.md`, `AGENTS.md`, inventory | You approve the shape |
| 1 | Hygiene and guardrails | Delete `design/` (tag first), dedupe samples, move planning docs, drop `extract_probe.py`; add the repo-hygiene test (no `.bak`, versioned names, duplicate config files) |
| 2 | Extraction | Commit locator patch; `extract/ocr.py`, `extract/office.py`; backfill command; delete worker `try_ocr` |
| 3 | Harvest ledger | Migration `0004_harvest_item` (`0003` already shipped); `harvest plan/run`; download-time URL→file mapping (GET and Playwright); `ingest document`. The egress=`vm` re-test of a few 23-320 URLs stays a manual step on the production VM |
| 4 | Audit and completion | `audit attachments`, `apply-moves`, `coverage`, `report` |
| 5 | Portal crawl | `crawl portal`; ICFS onto it |
| 6 | Structure | Split `pipelines.py`; shrink `worker.py` to dispatch; `cli/` package, tool registry, `regintel tools --json`; `search` as Postgres full-text (embeddings later) |
| 7 | Agent runtime | Verify installed Grok CLI flags; worker Grok steps may call an allow-listed set of `regintel` tools (not one-shot); test with a fake CLI |
| 8 | Entity resolution | Generic exact-ID merge, no hard-coded names |
| 9 | Playbooks complete + acceptance test (§10) | Every TODO in §5 done |
| 10 | Retire scratch | Archive and remove `live/`, `main-src/` (local, outside the repo) |

## 10. Acceptance test

A fresh clone onboards a small ECFS docket end to end, with no help from outside the repo, on the headless VM (Playwright only; no desktop browser).

**Setup.** New clone, empty Postgres, empty object store, the Grok CLI logged in. The docket is **MB Docket 26-302** (Television Broadcasting Services Odessa, Texas). A public filing tracker listed 2 formal filings in November 2026, which is small enough to finish on the VM and is not a mass-comment proceeding. Confirm that total with the ECFS API before calling the live run complete. The checked-in samples are still 23-320, so CI does not download 26-302.

**Run.** The only input is the prompt: *"Onboard ecfs docket 26-302, full history."*

**Pass** requires all of:

1. Every `definition_of_done` item in `policy/autonomy_policy.yaml` reports pass in the completion record.
2. `audit attachments` reports zero suspicious files; the duplicate attachment is stored once with both filings linked.
3. Every stored chunk has a page locator; `search` returns a cited passage for a test question.
4. Every tool call in the session's log is a `regintel` command. No new scripts or files appear in the repo (`git status` clean).
5. The run was not given a hint, a pasted instruction or a manual fix. If Grok stalls, that is a gap in `AGENTS.md` or a playbook, and the fix goes into the repo before the test is re-run.
6. Kill the worker mid-run; it resumes and finishes without repeating downloads.

CI runs the same flow against recorded fixtures (`AGENT_RUNTIME=fixture`). The live run is manual, on the VM.

## 11. Decisions (2026-12-06)

Jason decided:

1. **Worker Grok steps may call tools.** They may call an allow-listed set of `regintel` tools. They are not one-shot completions with tools denied. PR 7 does the runtime work (§6, §9).
2. **No desktop browser in the engine.** The production target is a headless Linux VM. The access ladder is GET, then Playwright (headless, then headed under Xvfb), then stop, record a gap, and open `gate:fcc_access_request`. There is no hand-driven or computer-use download rung inside the engine. The first VM step is a document-harvest re-test on a few 23-320 URLs (`registry.access_observation`, egress=`vm`). The 23-320 desktop harvest is history only. Detail is in §6. ADR 0011 (2026-12-10) allows the orchestrator to use a real desktop browser and import with `obtained_via=browser_download`.
3. **Acceptance docket.** MB Docket 26-302, chosen while executing (§10). CI stays on fixtures.
4. **Search is Postgres full-text.** The `search` tool starts as Postgres full-text over chunks, with page citations. Embeddings are deferred to a later PR.

### Adjustments while executing (2026-12-07)

5. **`design/` removed after tag `design-approved-v1`.** The tag points at the commit that still contains the byte-identical `design/` tree. Runtime copies are the source of truth.
6. **FCC research stays as history.** `fcc_source_research.md` moved to `docs/history/` unchanged. `playbooks/sources/fcc.md` is the facts page a session reads. One long file rewritten in place would have dropped the dated observations.
7. **Hygiene test location.** New guardrail tests live under `tests/unit/`. Existing tests stay where they are until the structure PR. The check forbids `.bak` / `.orig` / `.diff`, versioned `*2.py` and `*_v2*` names outside `migrations/`, byte-identical config files under `policy/`, `specs/`, `migrations/`, and `contracts/`, and a return of `design/`, `live/`, or `main-src/`.
8. **Harvest ledger is migration `0004_harvest_item`.** `0003_checkpoint_capped` already landed with the worker. The table is the one §7 describes. The egress=`vm` document re-test is not run from this environment; it still has to be recorded on the production VM.
9. **`pipelines.py` is the import path, not the implementation.** ULS, ECFS, ICFS, and the shared fetch/coverage helpers live in `uls_ingest.py`, `ecfs_ingest.py`, `icfs_ingest.py`, and `ingest_shared.py`. Callers keep `from regintel.runtime.pipelines import ...`.
10. **Worker dispatch is a handler table.** `Worker.dispatch` maps a step name to one method. The methods stay on `Worker` because they close over that process's transport and browser.
11. **Grok CLI flags were not re-checked against a binary.** `grok` is not installed in this environment. The allow-list is `ALLOWED_REGINTEL`. Web tools stay denied. `--max-turns` is 8 so a step can call a tool. A fake binary covers the argv.
12. **Acceptance docket is MB 26-302.** A public filing tracker listed 2 formal filings in November 2026 for Television Broadcasting Services Odessa, Texas. That count was not re-queried from the ECFS API here. The live run confirms the source total. The extract playbook file is `playbooks/steps/extract.md`.
13. **`live/` and `main-src/` were never tracked.** `.gitignore` lists both. The hygiene test already rejects those prefixes. Nothing was deleted from git. The egress=`vm` re-test of 23-320 attachment URLs remains a manual step on the production VM.
14. **Schema changes are reviewed, not banned.** A new table, column, view, or concept is allowed when `regintel schema review` shows it does not duplicate an existing concept, cross-source queries stay one query, and the name fits the ontology. The review is an ADR in `docs/decisions/` and a row in `ontology.schema_proposal` / `ontology.adr`. CI rejects a migration that adds a table or column and does not name that ADR. A large shared concept still waits on the human gate. A small source extension proceeds after the ADR.
15. **Native PDF locators are passage boxes.** `extract/pdf.py` unions the word boxes that make up a chunk. A page with no words keeps the page rectangle. Non-paged files keep a whole-document locator.
16. **A source is a spec plus parameters.** `fcc.ecfs:docket=26-302`, `fcc.icfs:service=sat`, and `fcc.uls:bundle=microwave` bind one spec. The same scope key (`ecfs.docket.26-302`) binds the same way. Onboard, the worker, and the portal read `fetch.template`, the spec's pace, and the spec's fixture paths. `workflow.harvest_item.parent_record_id` (migration `0005`) is the attachment's parent `raw.source_record`.
17. **Already-fetched bytes are an import, not a second loader.** `regintel import` reads the spec `import` block. `--from-database` links existing `doc` versions to `harvest_item` and does not insert another version. `--raw-dir` reads the declared layout. Empty and missing captures are `gap` rows. One `tabular_file` already saved is `--file`, `--source-url`, and `--obtained-via http_get`, `browser_download`, or `manual`. Provenance `capture` stores the original URL, sha256, obtained_via, and egress (migration `0008`). That import completes every waiting `BLOCKED_NEEDS_HUMAN` onboard for the scope, and a failed onboard whose failure was an access block. A `missing_url` gap closes when the stored file has the same filename or the same identifier (the tail after `__`, or a 32-character hex id). A later capture that names the applicant closes the `applicant_missing` gap. A spec that sets `price_currency` fills it on current authorizations that have none, and `regintel backfill currency --scope` does that fill without reading the file. An Event mapping declares `event.natural_key` so a later load keeps one event. The engine does not open the browser.
18. **Completeness is `regintel coverage` with no run id.** One row per scope: records loaded against the reported total, and attachment total, downloaded, extracted, OCR, and gaps.
19. **One download path.** Worker downloads, `harvest run`, and the portal crawler call `save_downloaded_body`. That writes the document version and the `harvest_item` row, including `parent_record_id`, when the bytes are saved. A portal spec names its parser plugin and `fetch.enumeration.strategy`: `rendered_lists` or `follow_rendered_links` (walk file numbers from public pages; no crafted query). `fetch.enumeration.discover` names the JSON fields and the exact pattern. Table cells and those fields count. A comment or an attachment name does not. `--limit` stops that walk.
20. **A header-row file is `tabular_file`.** The spec names the URL, the columns, and the shared concept each column fills. `fetch.files` is a list. Each file is stored, and a row's locator keeps that file's URL. A parameter `cases` map replaces `fetch.files` for one value, as in `ofcom.spectrum_auction:auction=<id>`. Values that are not their own concept, including a price, stay in `attrs`. A changed authorization `attrs` payload closes the current version. Migration `0006` adds the template to the existing check. It does not add a table. Positional pipe-delimited files stay on `bulk_file`.
21. **Auction 105 is a spec.** The Public Reporting System county results-by-license file maps onto Proceeding, Party, Authorization, SpectrumAssignment, and Event. Gross and net prices stay in `authorization.attrs`. No Bid table. The file URL that returns bytes is the advertised zip path plus `/download`.
