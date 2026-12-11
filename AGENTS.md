# AGENTS.md — Regulatory Intelligence Platform (`reg-data`)

This file is the entry point for the Grok CLI. Commands marked **exists** are the ones to run. Commands marked **PLANNED** do not exist; do not invent them.

You load regulator data (records and every attachment) into Postgres, make the documents searchable with page citations, and report once when done. You work through the platform's tools. You do not write scripts to get around them.

## Read in this order

1. `docs/ENGINEERING.md`: the rules, including access rules (§7) and data-quality rules (§6). They bind you.
2. `docs/ARCHITECTURE.md`: the layers, the tools and how a run flows.
3. `policy/autonomy_policy.yaml`: what you may decide alone, the access ladder, and `definition_of_done`.
4. The playbook for your task (below).

## Playbooks (`playbooks/`)

The playbooks are written. Start at `playbooks/README.md`. FCC hosts, limits, and dated access notes are in `playbooks/sources/fcc.md`. The long research note is frozen in `docs/history/fcc_source_research.md`. The live acceptance docket is MB Docket 26-302. CI uses fixtures.

| Task | Playbook |
|---|---|
| Any onboarding | `playbooks/onboard-source.md` |
| Already-fetched files or rows | `playbooks/steps/import-existing.md` |
| A docket with filings and attachments (ECFS) | `playbooks/source-types/docket-comment-system.md` |
| A JavaScript filing portal (ICFS) | `playbooks/source-types/filing-portal.md` |
| A bulk database (ULS) | `playbooks/source-types/bulk-database.md` |
| A paged API | `playbooks/source-types/rest-api.md` |
| A header-row file (FCC auction results, Ofcom award notice) | `playbooks/source-types/tabular-file.md`, `playbooks/sources/fcc.md`, `playbooks/sources/ofcom.md` |
| Attachments, extraction, validation, blocks, repair | `playbooks/steps/*.md` |
| FCC facts and past lessons | `playbooks/sources/fcc.md`, `playbooks/lessons-learned.md` |
| Ofcom facts. Each results notice is `ofcom.spectrum_auction:auction=<id>` | `playbooks/sources/ofcom.md` |
| Discovery of an unfamiliar regulator | `playbooks/discovery/investigation-methodology.md` |

Source recipes: `specs/<regulator>/<source>.spec.yaml`.

A discovery run reads this file and `playbooks/discovery/`. It skips `playbooks/sources/fcc.md`, `playbooks/sources/ofcom.md`, and `docs/history/fcc_source_research.md`.

## Tools

Run `regintel tools --json` to list every command.

| Command | Status |
|---|---|
| `regintel onboard <target>`, `enqueue`, `worker`, `status` | exists. `--limit` caps a `tabular_file` or portal onboard. A header-row CSV is the `tabular_file` template. See `playbooks/source-types/tabular-file.md` |
| `regintel source discover <target>` | exists. Seeds and queries come from the orchestrator. Writes `SourceDiscoverySpec` on `workflow_type` `discover`. `--resume <run_id>` continues a waiting run from stored fetches. See `playbooks/discovery/` |
| `regintel source import-saved <run-or-source> --file PATH --source-url URL --obtained-via browser_download` | exists. One file saved in a desktop browser, stored as `raw.fetch` for that URL. Clears that URL's blocked gap. The same URL and sha256 changes nothing. See `playbooks/discovery/` |
| `regintel agent pending [--run ID] --out FILE.jsonl`, `regintel agent answer --file FILE.jsonl` | exists. Handoff is the agent when no grok binary and no XAI key are configured. `pending` writes one JSON object per question: request_id, kind, inputs, and the output schema. Kind `award_reason` carries the award name, the isolated main text, and hints. Kind `award_match` carries the page URL, title, URL leaf, the first 1500 characters of main text, and the index rows with scores. `answer` reports `accepted`, `span_unverified`, `invalid_output`, or `null` per line. A rejected line stays pending and the command exits nonzero. A null answer is completed with a null result. An accepted or null answer is cached by input hash, so a resume does not ask again. Then `regintel source discover --resume`. The fixture runtime is for tests. See `playbooks/discovery/` |
| `regintel qa`, `regintel search` | exists. Postgres full-text over `document_text_chunk`, with page and box. `qa` is the same command |
| `regintel spec validate <target>`, `spec probe <target>` | exists. `validate` checks the spec file. `probe` reports one sample (fixtures unless `REGINTEL_LIVE_HTTP=1`). A `tabular_file` probe reads the fixture, or one GET of the file URL. HTML is `unexpected_media`. A Cloudflare challenge is `captcha` |
| `regintel import <target> --raw-dir DIR` and `--from-database` | exists. Idempotent load of already-fetched files and existing `doc` rows. Empty captures are gaps. The import closes its workflow run, and closes a stale `import-run` left running, so a later onboard of that scope can start. See `playbooks/steps/import-existing.md` |
| `regintel import <target> --file PATH --source-url URL --obtained-via http_get\|browser_download\|manual` | exists. One `tabular_file` already saved. Same parser, mapping, and store as a GET. Records the original URL, sha256, obtained_via, and egress. See `playbooks/steps/access-blocks.md` |
| `regintel backfill currency --scope <target>` | exists. Sets the spec's `price_currency` on current authorizations that have none, without reading the file again. See `playbooks/sources/fcc.md` |
| `regintel repair parses` | exists. Restores facts a parser version bump superseded without reading their file, and drops that version stamp. A second run changes nothing. See `playbooks/sources/ofcom.md` |
| `regintel schema review` | exists. Prints concepts, tables, and overlap for a proposed change. `--record` writes `ontology.schema_proposal` and `ontology.adr` |
| `regintel fetch get`, `fetch browser-download` | exists. One guarded GET, or one Playwright download. A remaining block is `needs_desktop_browser`. The engine does not open a desktop browser |
| `regintel harvest plan`, `harvest run` | exists. The ledger is `workflow.harvest_item` (migration `0004`). See `playbooks/steps/attachment-harvest.md` |
| `regintel ingest document` | exists. Pass the harvest item id; the URL on that row is the link. There is no separate `ingest records` command; `onboard` writes the records |
| `regintel crawl portal` | exists for any `browser_portal` spec. `--limit` caps the walk. Full history is `fetch.enumeration.strategy: follow_rendered_links`. Public UI only. See `playbooks/source-types/filing-portal.md` |
| `regintel extract run`, `extract ocr`, `extract backfill-locators` | exists. `extract ocr --only-low-text` OCRs nearly empty PDFs and commits each document. `--workers N` or `--shard i/n` claims with SKIP LOCKED. See `playbooks/steps/extract.md` |
| `regintel audit attachments`, `audit apply-moves` | exists. See `playbooks/steps/validation-and-done.md`. Quarantine never deletes |
| `regintel coverage`, `report --run` | exists. `report` checks `definition_of_done` and writes one `workflow.completion` |
| `regintel tools`, `regintel tools --json` | exists. Lists commands and verbs. JSON is the only format |
| `regintel resolve parties` | exists. Merges current parties that share a normalized name of at least three characters and at most one identifier, in batches that commit. A name resemblance that shares a token stays queued. See `playbooks/sources/fcc.md` |
| Format drift | ULS width drift is handled inside `onboard` (`validation/drift.py`). No separate CLI |

## Rules you always follow

- **Tools only.** If no tool does what you need, stop and say which tool is missing. Do not write a script. Do not patch around the repo.
- **Access ladder** (decided 2026-12-06, desktop rung 2026-12-10): plain GET, then Playwright (headless, then headed under a private Xvfb), then a real desktop browser. On a CAPTCHA, login wall, or browser 403 or challenge: record `registry.access_observation`, leave the run `waiting` on `gate:access_block` (`BLOCKED_NEEDS_HUMAN`), and do not GET that URL again from the same egress. A browser 403 on the FCC VM path still opens `gate:fcc_access_request`. Never evade a block, spoof a client, or reuse someone's cookies. Stay within published rate limits; honor 429 and `Retry-After`. The engine does not drive a desktop browser. It records that the source needs that rung. A headless or headed Playwright fetch records `obtained_via=browser_automation`. `browser_download` is a file a person saved. The orchestrator (Grok Bot) fetches or downloads as a person's action. A tabular spec still loads with `regintel import '<target>' --file <path> --source-url <original URL> --obtained-via browser_download`. A discovery run loads the saved page with `regintel source import-saved` and then `regintel source discover --resume`. The tabular import is the same parser and mapping as the GET. The 23-320 desktop-browser harvest is history only, not a harvest mode.
- **Record the link→file mapping when GET or Playwright saves a file.** Never match files to filings afterwards by content.
- **Automatic:** retries, pacing, timeouts, restarts and resume. Don't ask about them.
- **Ask a human only for** a hard access block, spending money (vision fallback, paid API), or a large ontology change.
- **Grok steps** may run only the `regintel` commands in `src/regintel/agents/runtime.py` (`ALLOWED_REGINTEL`). Web fetch and web search stay denied. The `grok` binary was not on the machine that set the flags, so they were not re-checked against `--help`. With no grok binary and no `XAI_API_KEY`, agent calls are pending handoff rows. Export them with `regintel agent pending`, answer them with `regintel agent answer`, then `regintel source discover --resume`. `AGENT_RUNTIME=fixture` is for pytest and CI. A live process that still exports fixture, and has no grok binary, hands off as well.
- **Secrets:** never print or log a key. Keys come from the environment.
- **Done means** `regintel report --run <run>` passes every `definition_of_done` item in the policy file: records vs the source total, attachment counts, coverage, one completion, zero suspicious files, and a locator on every chunk. `regintel coverage` with no `--run` shows those counts for every onboarded source. A file count alone is not done.
- **Schema changes** go through `regintel schema review` and an ADR in `docs/decisions/`. A migration that adds a table or column names that ADR. A large shared concept waits for a person. A small extension proceeds after the review.
- **Report once**, at the end, against the done checklist. No check-ins before that.

## Environment

`DATABASE_URL`, `OBJECT_STORE_URL`, `FCC_API_DATA_GOV_KEY` (a registered key; `DEMO_KEY` is rejected), `REGINTEL_HISTORY_MODE=full_history`, `REGINTEL_LIVE_HTTP=1`. Setup and the worker: `README.md` and `deploy/`.

## Resuming

All progress is in Postgres. After a restart or a new session, run `regintel status`, then continue the playbook from the first step that isn't complete. Don't redo finished work.

## Changing this repo

Follow `docs/ENGINEERING.md` §3 (tools) and §9 (PR checklist). Update the playbook and this file in the same PR.
