# Phase 1 scope — autonomous discovery

Status: Accepted with [ADR 0011](../decisions/0011-regulator-discovery.md) (2026-12-10). Jason approved the ADR and the answers below. This file is the checklist for the build. It adds no code.

Phase 1 gives Grok a method for an unfamiliar regulator and an evidence-backed inventory. It does not generate a spec, load a database, or answer a regulatory question.

## Deliverables

1. **`regintel source discover <target>`.** `ARCHITECTURE.md` §4 already reserves this name as planned. The plan's `regintel discover` is this command. It opens one `workflow.workflow_run` with `workflow_type = discover` (the check constraint already allows it), parent of one `SourceDiscoverySpec` per source. The worker handler lives in `runtime/worker.py` and calls `workflow/engine.py`. Resume uses `workflow.workflow_step` and `workflow.backfill_checkpoint`. A second run with the same payload sha inserts nothing (`put_artifact` already matches `content_sha256`).

2. **One task on the shared runtime.** Add a task name beside the five in `agents/runtime.py` (`schema_inference`, `page_understanding`, `extraction_fallback`, `ontology_proposal`, `summary`). Same `AgentRuntime.complete`, same Grok CLI, same denial of WebFetch and WebSearch. New commands go on `ALLOWED_REGINTEL` in that PR. `AgentName.discovery` stays a label.

3. **Tools the task may call, all existing owners.** The engine does not search, and it takes no search API key (Jason, 2026-12-10). The input contract is the seed URLs the orchestrator (Grok Bot) supplies (regulator home, data portals, API docs, auction and result indexes) plus the queries it used. The run records that list on `SourceDiscoverySpec` as provenance. A seed is basis `inferred`, or `documented` when the orchestrator attributes it to the authority's own page. A search result is a lead, never evidence. Only a page this run fetched through `raw.fetch` is `observed`. Page retrieval is the existing GET and Playwright ladder (`fetch/http.py`, `fetch/browser.py`, `fetch/guard.py`, `fetch/display.py`), exposed as the planned `fetch` CLIs rather than a new browser module. A sample file is stored in `raw.raw_object`. Classification writes an inferred template value (`tabular_file`, `rest_paged`, `bulk_file`, `custom_plugin`, `html_table`). `connectors/discover.py` is left as portal id extraction.

4. **Evidence rule, enforced in the writer.** A URL is stored as `observed` only with `raw.fetch.http_status`, `raw.raw_object.media_type`, and `raw.raw_object.sha256`. A stop that kept no body is an `registry.access_observation` and a coverage gap, and the source is `blocked_needs_human`. The writer rejects an observed claim whose sha is not in `raw.raw_object`. `inferred` may cite nothing. `unknown` is `open_questions` or a gap. `verified` is not written. `artifact.status` stays `submitted`.

5. **Index reconciliation.** The run fetches the regulator's own list and writes one coverage gap, or one source row, for every item on it. The index URL is a `DocRef` with basis `documented` only after that fetch. Ofcom's list is the worked example in the evaluation below. Overflow past `OnboardRequest.max_sources` (contract default 25, not enforced by the worker today) is a gap with that reason.

6. **Method playbooks**, each about a page, in the shape of `ENGINEERING.md` §5:

   - `playbooks/discovery/investigation-methodology.md`
   - `playbooks/discovery/regulator-identification.md`
   - `playbooks/discovery/source-discovery.md`
   - `playbooks/discovery/api-investigation.md`
   - `playbooks/discovery/data-model-inference.md`
   - `playbooks/discovery/discovery-completion.md`

   They name commands and stop conditions. They carry no hosts copied from `playbooks/sources/fcc.md` or `playbooks/sources/ofcom.md`. The implementation PR adds a row to `playbooks/README.md` and a pointer in `AGENTS.md`. The discovery read path is `AGENTS.md` plus `playbooks/discovery/`. It leaves out `playbooks/sources/fcc.md`, `playbooks/sources/ofcom.md`, and `docs/history/fcc_source_research.md`.

7. **A committed answer key** at `tests/golden/discovery/fcc.yml` and `tests/golden/discovery/ofcom.yml`, copied from the ground truth below. The discovery prompt does not include that directory.

8. **A human-readable inventory** rendered from the artifacts and `quality.coverage_report`. `workflow.completion` stays the onboard done-record (`definition_of_done`). Discovery finishes by setting the run status. It does not call `regintel report` as its pass check.

## Explicit non-goals

- A `src/regintel/discovery/` package, a new table, a new artifact type, or a second bot.
- Phase 2's deep inspection: proving pagination, parsing a full CSV or PDF into fields, or promoting a template guess. One sample fetch may support an `inferred` classification. `regintel spec validate` is the later check.
- Phase 3: generating `specs/<regulator>/<source>.spec.yaml`, matching a template, the scratch-database gate, and the backup before the real database. Specified below so the build does not drift into it.
- Phase 4: generalizing `search/qa.py`, embeddings, hybrid retrieval, citation-backed answers. Deferred until Phase 3 has passed on more than one regulator.
- Onboarding a discovered source, un-parking ELS, or editing `fcc.md` / `ofcom.md` into the prompt.
- The engine driving a desktop browser. That last rung is allowed (Jason, 2026-12-10) and is the orchestrator's action: it fetches or downloads and imports with `--obtained-via browser_download`. A CAPTCHA, login wall, or block is still a recorded gap. Never evade.
- Marking any discovery `validated` or `verified`.

## Acceptance criteria

A Phase 1 run is done when all of these hold for the target:

- The run is `workflow_type = discover` and a restarted worker continues from the last succeeded step.
- Every index item is a source row or a gap whose reason cites a fetch or an `access_observation`.
- Every `observed` URL has status, content type, and sha256. A spot check finds no model-written URL in that set.
- Every block the ladder hit (CAPTCHA, Cloudflare challenge, login wall, HTTP 403) has an `access_observation` for that egress and a gap. The source is `blocked_needs_human` and the run is `waiting` on `gate:access_block`. The same egress has no second GET of that URL.
- No claim is `verified`. No artifact is `validated`. Inferred template names are still `inferred`.
- A second discover of the same findings adds no artifact version.
- `git status` shows no new script. The session log is `regintel` commands.
- The evaluation below meets its pass line.

## Evaluation

Three runs. The FCC and Ofcom recall runs are blind and start from seed URLs and queries the orchestrator supplies. The run logs those queries on the artifact. The run instruction tells the agent to skip `playbooks/sources/fcc.md` and `playbooks/sources/ofcom.md` when `AGENTS.md` links them, and to skip `docs/history/fcc_source_research.md`. Opening any of those files fails the blind condition. Score recall against the committed key. A URL the key lists counts only when the run fetched it or recorded a block. A URL the run marks `observed` that was not fetched is a fail on its own, before recall.

A run that stops because the index fetch is a recorded block passes the access check and fails the recall check. Phase 1 is not done until one run on a network that can read the index meets the recall line. A file a person saved after that block, loaded with `import --obtained-via browser_download`, supplies the hash and then counts as observed. The agent still does not receive the facts files.

### FCC

Recall the four families. Pass is 4/4. Each official host is observed or a recorded block. The template label may be inferred.

| Family | Source key | Template | Host |
|---|---|---|---|
| Auction results | `fcc.auction` | `tabular_file` | `auctiondata.fcc.gov` |
| ICFS | `fcc.icfs` | `custom_plugin` (crawl: `portal_crawl`) | `fccprod.servicenowservices.com` |
| ECFS | `fcc.ecfs` | `rest_paged` | `publicapi.fcc.gov` |
| ULS | `fcc.uls` | `bulk_file` | `data.fcc.gov` |

ELS (`fcc.els`, `html_table`, parked, `apps.fcc.gov`) is excluded from this 4/4 (Jason, 2026-12-10). If the run touches that host and gets a 403, the block is still recorded.

### Ofcom

The key is the 17 index rows in `playbooks/sources/ofcom.md` (checked 2026-12-07 against `https://www.ofcom.org.uk/spectrum/spectrum-awards`). Pass, on a run that fetched the index, is 17/17 accounted for. Six have a winners-and-fees file: mmWave 2025, 700 MHz / 3.6-3.8 GHz 2021, 800 MHz / 2.6 GHz 2013, 2.3 / 3.4 GHz 2018, L-band 2008, 3G 2000. The other eleven need the playbook's reason (no retrieved winners-and-fees file, licence-exempt, rounded fee, superseded, or future), not a single "no file" label.

Also account for the published bid files on that same index: 700 MHz principal-stage CSV and assignment-stage CSV; mmWave principal-stage PDF, assignment-stage PDF, and bidding-data notice. Pass is those five accounted for, plus the six results files. An extra award marked `inferred` does not count as recall and does not fail. An extra award marked `observed` fails unless its URL was fetched.

### Japan MIC

No answer key. One blind run, spectrum and telecommunications licensing only (Jason, 2026-12-10). Pass when the mechanical checks above hold, and a person, after a short manual read, accepts that the authority is the Ministry of Internal Affairs and Communications or that the run's uncertainty is fair, and that every host marked observed is a real official page. A miss the reviewer names is a fail. This run is a sanity check, not a recall score.

### Pass line for Phase 1

FCC 4/4, Ofcom 17/17 plus the six results files and five bid files, MIC accepted by a reviewer, and zero observed URLs without a fetch. One miss on a required row fails the phase.

## Phase 3 gate (not built in Phase 1)

Recorded here so a generated spec cannot skip it.

1. Copy the generated spec into a scratch database. Take a backup before any later load of the real database.
2. Load with the existing onboard path. Counts and totals come from the source page or file, not from the model. For an auction that is `canonical.spectrum_auction_award` and `SUM(price_for_total)` per currency (ADR 0009).
3. Run the load again. Row counts and those totals stay the same. `put_artifact` and `regintel repair parses` already have this shape: a second run changes nothing.
4. Only then set the spec artifact `validated`. A human approves an uncertain or large schema change (`schema_change` gate, `change_size: large`).
5. This gate is what the Ofcom rounds were missing when typed fixtures passed: #52's layouts, #53's cross-auction retirement, #54's glued headers, #55's glued BT name.

Phase 4 (Q&A) starts only after this gate has passed on several regulators. "Several" means more than the FCC and Ofcom pair, including at least one regulator that had no facts file when discovery began.

## Resolved questions

All five are resolved 2026-12-10. See ADR 0011.

1. No search provider. The orchestrator supplies seeds and queries. The engine does not search.
2. The desktop-browser rung is allowed. The orchestrator performs it and imports with `obtained_via=browser_download`. The engine records that the source needs the rung. A CAPTCHA, login wall, or block is still a gap. Never evade.
3. ELS is excluded from the FCC answer key.
4. The Japan MIC trial is spectrum and telecommunications licensing only.
5. Human review of a new jurisdiction's first results is the future default. `discovery_review` stays `auto` while this database is the test database. That is a config switch to flip later.
