# ADR 0011 — Regulator discovery reuses the existing platform

Status: Accepted (2026-12-10). Jason approved this ADR and the answers below. This file adds no table, migration, command, or package.

## Why

The platform can onboard a source once a spec exists. It cannot start from a country. FCC and Ofcom were written by hand (`playbooks/sources/fcc.md`, `playbooks/sources/ofcom.md`, six spec files). The next regulator should be investigated by method, then turned into a spec, then onboarded. Those three stay separate. Discovery identifies what exists. Specification generation decides how to load it. Onboarding runs the load.

An inferred finding stays inferred until a fetch or a load supports it. Hand-typed Ofcom fixtures passed while the real PDFs were wrong, and the repairs took four merges: [#52](https://github.com/Jason-Kim1023/reg-data/pull/52) (real notice layouts), [#53](https://github.com/Jason-Kim1023/reg-data/pull/53) (one import retired the other auctions), [#54](https://github.com/Jason-Kim1023/reg-data/pull/54) (layout text glued headers onto winners), [#55](https://github.com/Jason-Kim1023/reg-data/pull/55) (plain `pdftotext` glued the mmWave preamble onto British Telecommunications). The evaluation names the cross-auction retirement with #52 and the glued BT name with #54. The merged titles put the retirement on #53 and the BT preamble on #55. The rule is the same: a model guess is not a fact.

## What the plan names, and what is in the tree

| Plan name | Path today | What it does |
|---|---|---|
| `workflow/engine.py` | `src/regintel/workflow/engine.py` | Creates `workflow.onboard_request`, `workflow.workflow_run`, and steps. Checkpoints in `workflow.backfill_checkpoint`. `create_run` defaults `workflow_type` to `onboard_source`. The column check already allows `discover`. |
| `workflow/queue.py` | `src/regintel/workflow/queue.py` | Claims `workflow.job` with `FOR UPDATE SKIP LOCKED`, leases, and the queues `onboard`, `ingest`, `browser`, `extract`. |
| `runtime/worker.py` | `src/regintel/runtime/worker.py` | `regintel worker` claims those jobs and runs one onboard through harvest, extract, coverage, and `workflow.completion`. It has no discovery entry. |
| `contracts/artifacts.py` | `src/regintel/contracts/artifacts.py` | The artifact envelope, `Claim`, `Basis` (`documented`, `observed`, `inferred`), and `SourceDiscoverySpec`. `ARTIFACT_TYPES` already includes it. `put_artifact` writes `artifact.artifact`. |
| `search/qa.py` | `src/regintel/search/qa.py` | `answer_from_chunks` drops the question and reads page-1 chunks for one document ref (default `FCC-24-52A1`). `search/fts.py` is the Postgres full-text behind `regintel search`. `regintel qa` is that command. |
| `agents/` | `src/regintel/agents/` | One runtime. `runtime.py` calls the Grok CLI (`--max-turns 8`, WebFetch and WebSearch denied, bash limited to `ALLOWED_REGINTEL`). `runner.py` is the fixture QA helper. `notify.py` delivers the completion notice. `AgentName.discovery` is a label on an artifact, not a second process. |
| `discovery/` | absent | No `src/regintel/discovery/`. `connectors/discover.py` pulls record ids out of a spec's `fetch.enumeration.discover` block. That is portal enumeration, not a search for regulators. |

Fetch is a library. `fetch/http.py` does GET and HEAD and treats a Cloudflare challenge as `captcha`. `fetch/browser.py` opens the public UI in Playwright and stops on a CAPTCHA, a login wall, or HTTP 403. `fetch/guard.py` enforces the allow-list, robots, and pacing. `fetch/display.py` is the private Xvfb for headed Chromium. `regintel fetch get` and `regintel fetch browser-download` are still planned CLIs (`AGENTS.md`). `fetch/harvest.py` walks `workflow.harvest_item` after `regintel harvest plan`.

`registry.jurisdiction`, `registry.authority`, `registry.source`, and `registry.access_method` already store the regulator, the source, and the access method. `registry.source.lifecycle_state` includes `proposed`, `investigating`, and `blocked_needs_human`. `current_discovery_artifact_id` points at `artifact.artifact`. `registry.access_observation` is the append-only block log (host, url, egress, http status, outcome, and, since migration `0008`, `obtained_via` and `content_sha256`). `quality.coverage_report.gaps` holds `{what, why, host, http_status}`. `raw.fetch` plus `raw.raw_object` store a retrieved URL's status, media type, and sha256. `evidence.provenance` and `doc.document_span` cite a fact that was ingested. `evidence.fact_evidence` links a provenance row to a canonical version. `doc.document_text_chunk_loc` is the page box on a chunk.

Specs and templates that exist:

| Template value | Spec | What the loader does |
|---|---|---|
| `tabular_file` | `specs/fcc/auction_results.spec.yaml` (`fcc.auction`), `specs/ofcom/spectrum_auction.spec.yaml` | Header-row file, or a notice named by `fetch.parse.parser`. |
| `rest_paged` | `specs/fcc/ecfs_docket.spec.yaml` (`fcc.ecfs`) | Paged JSON. ECFS base URL `https://publicapi.fcc.gov/ecfs/`. |
| `bulk_file` | `specs/fcc/uls_microwave.spec.yaml` (`fcc.uls`) | Positional pipe-delimited files. Base URL `https://data.fcc.gov/download/pub/uls/`. |
| `custom_plugin` | `specs/fcc/icfs_sat.spec.yaml` (`fcc.icfs`) | Browser portal. The crawl code is `connectors/templates/portal_crawl.py` and `regintel crawl portal`. There is no `portal_crawl` template value. |
| `html_table` | `specs/fcc/els_part5.spec.yaml` (`fcc.els`, `status: parked`) | ELS. Parked on 2026-12-05. |
| `document_harvest` | allowed on `registry.integration_version` since the baseline | Attachment ledger. `regintel harvest plan` writes `workflow.harvest_item`. |

`regintel spec validate` and `regintel spec probe` exist (`connectors/spec_check.py`). A live tabular probe writes `registry.access_observation`. A person who already saved a file loads it with `regintel import <target> --file --source-url --obtained-via browser_download` (ADR 0008). That path is `tabular_file` only. The same egress does not GET a blocked URL again. The run waits in `BLOCKED_NEEDS_HUMAN` on `gate:access_block`.

Playbooks today are `playbooks/README.md`, `onboard-source.md`, five `source-types/` files, six `steps/` files, `sources/fcc.md`, `sources/ofcom.md`, and `lessons-learned.md`. There is no `playbooks/discovery/`.

`workflow.workflow_run.workflow_type` already lists `discover`. The one-live-run index covers `onboard_source` and `drift_repair` only, so a discover run does not block an onboard of the same scope. Policy gate `discovery_review` exists and is `auto` in the pilot.

## Decision

1. **One runtime.** A discovery step is a new task name on `AgentRuntime.complete` and a prompt under `playbooks/discovery/`. Grok chooses the next step. Python runs an allow-listed `regintel` command. WebFetch and WebSearch stay denied. There is no search provider and no search API key (Jason, 2026-12-10). Web search is the human-in-the-loop orchestrator, Grok Bot, which is always in the loop. The discovery input is the seed URLs the orchestrator supplies (regulator home, data portals, API docs, auction and result indexes) and the queries it used. The engine records that list on the `SourceDiscoverySpec` as provenance. A seed is basis `inferred`, or `documented` when the orchestrator attributes it to the authority's own page. A search result is a lead, never evidence. A claim is `observed` only after this run fetched the page through `raw.fetch`.

2. **No `src/regintel/discovery/` package.** Retrieval stays in `fetch/`. Classification picks an existing template value and stays `inferred` until a spec validates. Evidence stays in `raw.fetch`, `registry.access_observation`, and the artifact payload. The report is a `CoverageReport` plus the discovery artifacts. `workflow/engine.py` coordinates the run. `runtime/worker.py` gains a discover handler. It does not become a second worker.

3. **The artifact is `SourceDiscoverySpec`, one per source.** `artifact.artifact` stores it (`artifact_type`, `payload`, `version`, `supersedes`, `basis_summary`, `content_sha256`). `registry.source.current_discovery_artifact_id` points at the current row. A jurisdiction run is the parent `workflow_run` (`workflow_type = discover`) plus `OnboardResult.discovered_sources`. The plan's `source_discovery` example, one payload with a `sources` array, would be a second document shape for the same fact.

4. **Epistemic state uses the existing claim basis.** `documented` means the authority's own page is the source of the statement. On a search lead, that attribution comes from the orchestrator, and the lead stays a lead until this run fetches the page. `observed` means this run fetched the URL through `raw.fetch`: HTTP status, content type, and sha256, stored on `raw.fetch` and `raw.raw_object`. A model-written URL, or a seed the engine has not fetched, is not observed. `inferred` is the existing basis and may cite nothing. `unknown` is `Artifact.open_questions` or a coverage gap, not a claim that reads like a finding. `verified` is not a `Basis` value. Phase 1 leaves `artifact.status` at `submitted`. Phase 3 may set `validated` only after the scratch-database gate below. Nothing in the model path copies `inferred` onto `observed`, `documented`, or `validated`.

5. **A block is a finding.** The discovery ladder is plain GET, then Playwright headless, then headed Chromium under the private Xvfb (`REGINTEL_BROWSER_MODE=headless_then_headed`), then a real desktop browser. That last rung is allowed (Jason, 2026-12-10). The engine does not drive it. The engine records the source as needing that rung. The human-in-the-loop orchestrator (Grok Bot) fetches or downloads as a person's action and loads the file with `regintel import --obtained-via browser_download`. A CAPTCHA, Cloudflare challenge, login wall, or 403 is still a stop: `registry.access_observation` plus a `quality.coverage_report` gap, the source stays `blocked_needs_human`, and the run waits on `gate:access_block`. The same egress does not retry. No second client, no spoofed user agent, no borrowed cookie, no extra IP. `access_observation.source_id` is not null, so the run inserts `registry.jurisdiction`, `registry.authority`, and a `proposed` source first. A jurisdiction whose regime is not `none` still has to face `new_jurisdiction_pii` on the first source. The regime is `unknown` until a fetched page supports a value. It is not set to `none` to skip the gate (the Ofcom lesson in ADR 0007). `discovery_review` stays `auto` while this database is the test database. Human review of a new jurisdiction's first results is the future default, a config switch to flip later, not a change to the pilot value now.

6. **Completeness is a required step.** The run finds the regulator's own index (an awards list, a docket list, a dataset catalogue), fetches it, and accounts for every item: a source row, or a stated reason backed by that fetch or by a block. Ofcom's index `https://www.ofcom.org.uk/spectrum/spectrum-awards` was checked on 2026-12-07 (`playbooks/sources/ofcom.md`). That table has 17 rows. Six have a loaded winners-and-fees file (mmWave 2025, 700 MHz / 3.6-3.8 GHz 2021, 800 MHz / 2.6 GHz 2013, 2.3 / 3.4 GHz 2018, L-band 2008, 3G 2000). The other eleven are written down with a reason: no retrieved winners-and-fees file, a licence-exempt statement, a rounded fee, a superseded proceeding, or a future award. The evaluation's shorthand is "11 with no published winners/fees file." The playbook's reasons are the ones a discovery run has to be able to record. An item past `OnboardRequest.max_sources` (the contract default is 25; the worker does not enforce it yet) is `unknown` with that reason. It is not dropped.

7. **Phase 3 is the verification gate. Phase 4 waits.** A generated spec counts only after a scratch database load matches the counts and totals printed by the source, and a second load changes nothing. Take a backup before that spec touches the real database. That is the check the Ofcom PDF rounds needed. `canonical.spectrum_auction_award` and `price_for_total` (ADR 0007, ADR 0009) are the kind of total the scratch load has to hit. Q&A stays out of this roadmap until that gate has passed on more than one regulator. `search/qa.py` is not generalized here.

8. **Playbooks teach the method.** New files live under `playbooks/discovery/` and name `regintel` commands, the evidence that settles a step, and when to stop (`ENGINEERING.md` §5). `fcc.md` and `ofcom.md` stay optional reference. A discovery run does not read them, and it does not read `docs/history/fcc_source_research.md`.

9. **The desktop browser is the orchestrator's rung.** Jason approved this on 2026-12-10. It is the last rung of the ladder and a person's action. The engine records that the source needs it. Grok Bot fetches or downloads and imports with `obtained_via=browser_download`. `www.ofcom.org.uk` returned a Cloudflare 403 (`cf-mitigated: challenge`) to curl and to the cloud VM on 2026-12-07. Headless Chrome returned the same interstitial. A person saved the file in a normal desktop browser, with no challenge interaction, and that import loaded it. The 2018 award is the exception already recorded: the Internet Archive copy answered a plain GET. That import is how a saved file becomes an observed URL (status, sha256, `obtained_via`, egress). The engine still does not open the desktop browser. A CAPTCHA, login wall, or block stops the rung and is recorded. Nothing is evaded.

10. **Handoff is the agent when no live runtime can run.** Amended 2026-12-11. Jason decided on 2026-12-10 that there is no provider key and Grok Bot is always in the loop. The evaluator box has no `grok` binary and no `XAI_API_KEY`. `runtime_for` uses `handoff` unless `grok_cli` can actually run, or `fixture` is in use under pytest or with live HTTP off. `fixture` is the test runtime. A handoff call inserts `audit.agent_run` with `runtime=handoff`, `error=pending`, `finished_at` null, and `working_dir` set to the sha256 of the kind and inputs. The request JSON is a `raw.raw_object`. `audit.llm_call.prompt_hash` stores the same hash and `status=pending`. No new table. `regintel agent pending [--run ID] --out FILE.jsonl` exports `request_id`, `kind`, the inputs (award name, isolated main text, hints), and the output schema. `regintel agent answer --file FILE.jsonl` stores an accepted answer after the same exact-substring span check, against the same text the question showed. Each result has a status: `accepted`, `span_unverified`, `invalid_output`, or `null`. A rejected answer is not applied, the request stays `error=pending`, and the command is not ok so the process exits nonzero. An honest null is `status=completed` on the model call, `error` null, and a null result. The gap detail stays `agent_null`. A later `source discover --resume` reads a cached accepted or null answer and does not insert a second request. `documented` on an award reason requires the answer to set `explicit` true and the span to pass verification. A keyword is only a hint. An award row is a table or list row on the index. The title is the row's title, not generic link text such as Completed, Closed, Open, or Consultation. The link may be `webarchive.nationalarchives.gov.uk` or another Ofcom path, and that link is fetched on the normal ladder. The National Archives is its own host, so an Ofcom challenge does not skip it. A page linked from an index row is that row's page. Any other fetched page attaches in code only when one index row leads by at least 0.15 and the two share a band token. The score is the intersection over the union of the band tokens and the distinctive words (`2.6 GHz` and `2600 MHz` share a token; an extra band lowers the score). Every other page is a handoff of kind `award_match`: the page URL, the title or H1 (for a PDF, the metadata title, otherwise the first heading lines of the extracted text, at most 300 characters), the URL's last path segment, the first 1500 characters of the main text, and the index rows with their ids, titles, links, and scores. Top scores are marked. The answer is `{row_ids}` naming one or more of those ids, or `{none: true, not_an_award}`. The evidence span is an exact substring of the title, the URL, or that text, checked the same way as a reason span, and an accepted or null answer is cached by the hash of the kind and the inputs. `none` with `not_an_award` false is an award the index does not list (`index_unlisted`). `none` with `not_an_award` true is a related document and is not an award. A null answer is a gap `ambiguous_award_match` carrying the page title and the candidate scores. While a match question is pending, a row with no page is `award_page_missing` with detail `pending_match`. After the answers, a row that still has no page is `award_page_missing`. A reason question for a row is created only after that row's pages are known, so a resume after the match answers asks the reasons. A Wayback or National Archives copy of a challenged URL is that lead's page (`obtained via archive copy`) and the live URL's challenge observation stays. A missing reason is `reason_not_found` with detail `not_reached`, `pending`, `invalid_output`, `span_unverified`, or `agent_null`.

## Schema review

`regintel schema review` asks three things: an existing concept or table must not already cover the change, a cross-source question must stay one query, and the name must match the ontology. Written here because this proposal adds no column to review with `--record`. `change_size` is `none`. No shared concept is added. `ontology.concept` stays the regulatory nouns (party, filing, authorization, and the rest). A discovery is an artifact about those sources, not one of them.

| Idea in the plan | Where it already lives | What a new table would duplicate |
|---|---|---|
| `source_discovery` artifact | `artifact.artifact` row, `artifact_type = SourceDiscoverySpec`. Version, supersedes, confidence, `basis_summary`, and `content_sha256` are columns. | A `discovery.source_discovery` table would copy that row. "What did we find for Japan" is `artifact.artifact` joined to `registry.source` on `current_discovery_artifact_id`. |
| Jurisdiction, regulator, source, access method | `registry.jurisdiction`, `registry.authority`, `registry.source`, `registry.access_method` | A discovery-only registry. |
| Observed URL (status, type, hash) | `raw.fetch` (`http_status`, `response_headers`, `sha256`) and `raw.raw_object` (`media_type`, `sha256`) | A URL inventory table. The artifact cites the fetch id inside the existing jsonb payload. |
| Blocked URL | `registry.access_observation`, `CoverageGap`, run state `BLOCKED_NEEDS_HUMAN` | A second block log. The observation's `source_id` is required, so the proposed source row is created first. |
| Unloaded index item | `quality.coverage_report.gaps` | A reconciliation table. The index URL itself is a `DocRef` on the artifact, basis `documented`, and only after that page was fetched. |
| Ingested evidence | `evidence.provenance`, `evidence.fact_evidence`, `doc.document_span` | Those rows cite a loaded fact. A page that was only fetched is a `raw.fetch`, not a provenance row. `EvidenceRef` already requires a 64-character sha256. |
| Workflow type `regulator_discovery` | `workflow_type = discover`, already in the check constraint | A second type and a migration. Steps and resume are `workflow.workflow_step` and `workflow.backfill_checkpoint`. |
| `verified` / `unknown` columns | `Claim.basis`, `Artifact.open_questions`, `artifact.status` | A parallel status that a writer could set without a fetch. |

Query that stays one query: current discoveries for one jurisdiction, with their blocks.

```sql
SELECT s.source_key, s.lifecycle_state, a.version, a.status, a.basis_summary
  FROM registry.source s
  JOIN registry.authority au ON au.authority_id = s.authority_id
  LEFT JOIN artifact.artifact a ON a.artifact_id = s.current_discovery_artifact_id
 WHERE au.jurisdiction_code = :code;
```

Gaps for that run stay `quality.coverage_report.gaps`. Blocks stay `registry.access_observation`. No union.

Payload fields the plan asks for that `SourceDiscoverySpec` does not name yet (index reconciliation, per-claim fetch id) go in the existing jsonb payload when the implementation PR extends the model. That PR does not add a column. A later column still comes through `regintel schema review` and a new ADR.

## Alternatives

- A `discovery/` package with its own search, browser, evidence, and report modules. Rejected. `ENGINEERING.md` §3 puts a capability in the package that owns it. Those four already have owners.
- One artifact whose payload is the whole jurisdiction. Rejected. `SourceDiscoverySpec` and `registry.source` are one source. The parent run is the inventory.
- Store model-invented URLs as observations and let Phase 3 sort them out. Rejected. That is how the typed Ofcom fixtures hid the real PDF layouts.
- Treat Phase 4 Q&A as part of this roadmap. Rejected until the Phase 3 gate has passed on more than one regulator. The frozen `docs/history/PHASE4_BRIEF.md` is an older slice (ULS, ECFS, ICFS). It is not this Phase 4.
- Have the engine drive the desktop browser. Rejected. Jason approved the rung on 2026-12-10 as the orchestrator's action. The engine only records that the rung is needed.

## Resolved questions

1. **Resolved 2026-12-10.** No search provider and no search API key. Web search for discovery is the human-in-the-loop orchestrator (Grok Bot, Jason's assistant), which is always in the loop. The regintel runtime keeps WebFetch and WebSearch denied. The orchestrator supplies seed URLs and the queries it used. The engine records them as provenance on `SourceDiscoverySpec`, basis `inferred` or `documented`. Only a page the engine itself fetched through `raw.fetch` is `observed`. Search results are leads, never evidence.

2. **Resolved 2026-12-10.** Yes. The last rung is a real desktop browser. The orchestrator performs it as a person's action. The engine records that the source needs that rung. The orchestrator imports with `obtained_via=browser_download`. A CAPTCHA, login wall, or block is still a recorded gap. Never evade.

3. **Resolved 2026-12-10.** ELS is excluded from the FCC answer key. The key is auction results, ICFS, ECFS, and ULS.

4. **Resolved 2026-12-10.** The Japan MIC trial is spectrum and telecommunications licensing only.

5. **Resolved 2026-12-10.** Human review of a new jurisdiction's first results is the documented future default. `discovery_review` stays `auto` for now because the current database is a test database. That is a config switch to flip later, not a change to the pilot value in this ADR.

6. **Resolved 2026-12-11.** Award reasons are asked through the handoff runtime when no grok binary and no XAI key are configured. The orchestrator answers `regintel agent pending` with `regintel agent answer`. The span check is unchanged and uses the same text as the question. A rejected answer stays pending and the command exits nonzero. A null answer is completed with a null result. A resume uses a cached accepted or null answer. `documented` means the agent said the span states the reason and the span verified. The runtime check on `audit.agent_run` gains the value `handoff`. No new table.

## What this does not do

It does not add `regintel source discover`, the discovery playbooks, or a spec for any new regulator. The Phase 1 checklist is `docs/plans/discovery-phase1-scope.md`.
