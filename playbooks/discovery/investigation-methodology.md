# Investigation methodology

## When to use it

Use this when the regulator is unfamiliar and no spec exists yet. The other files in `playbooks/discovery/` are the steps. This file is the order.

## Inputs

The orchestrator (Grok Bot) supplies seed URLs and the queries it used. Seeds are a regulator home page, data portals, API docs, and auction or result indexes, plus one seed per index item. The engine does not search and has no search API key.

## Steps

1. Read `AGENTS.md`, then this directory. Skip `playbooks/sources/fcc.md`, `playbooks/sources/ofcom.md`, and `docs/history/fcc_source_research.md`. Do not read `tests/golden/discovery/`.
2. Put the seeds and queries in a JSON file. Each seed has `url`, `basis` (`inferred`, or `documented` when the orchestrator attributes it to the authority's own page), `role` (`home`, `portal`, `api_docs`, `index`, `index_item`, `other`), and `source_key`.
3. Run `regintel source discover <target> --input seeds.json`. It opens `workflow.workflow_run` with `workflow_type` `discover` and writes one `SourceDiscoverySpec` per source.
4. A page is `observed` only after this run's `raw.fetch` row has a status, a content type, and a sha256. A seed that was not fetched stays a lead.
5. Follow `regulator-identification.md`, `source-discovery.md`, `api-investigation.md`, `data-model-inference.md`, and `discovery-completion.md` in that order.

## Done

The run status is `completed`, or `waiting` on `gate:access_block` when a block remains. The inventory printed by the command lists every seed as observed or as a gap. This is not the onboard `definition_of_done` in `policy/autonomy_policy.yaml`. Do not call `regintel report` as the discovery pass check.

## Stop conditions

The automated ladder is GET, then headless Playwright, then headed Playwright under Xvfb. A CAPTCHA, a login wall, or a 403 with a challenge or WAF signature on that last rung is `needs_desktop_browser`. Record `registry.access_observation` with `rung=headless` or `rung=headed` and `obtained_via=browser_automation`, and a coverage gap. The run waits when that URL is on a primary host this run did not fetch. After a CAPTCHA or WAF challenge, later URLs on that host are `host_challenged` and are not requested. Requests to one host are at least two seconds apart. Do not retry the same rung from the same egress. A later rung still runs. Do not evade. 404 is not-found. 429 and 5xx are retried, then a gap. An API 401 or 403 that asks for a key is `needs_api_key` when the named variable is unset. When it is set, the fetch sends it as `X-Api-Key` and does not store the value. A network error is a gap on that URL and the other seeds continue. The desktop browser rung is the orchestrator's own action. Load each saved file with `regintel source import-saved <run-id> --file PATH --source-url URL --obtained-via browser_download`, then continue that run with `regintel source discover --resume <run-id>`.

## Lessons

- 2026-12-10: Search results are leads. Only `raw.fetch` makes a URL observed. ADR 0011.
- 2026-12-10: The engine does not drive a desktop browser. It records `needs_desktop_browser`. ADR 0011.
