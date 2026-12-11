# Source discovery

## When to use it

Use this to turn an authority's own index into one source row or one coverage gap per item.

## Inputs

An `index` seed for the regulator's list, and one `index_item` seed for each item on that list. The orchestrator extracts the items. The engine does not scrape a regulator-specific menu.

## Steps

1. Fetch the index with `regintel source discover <target> --input seeds.json`. `--max-sources` defaults to 25. Items past the cap are gaps with reason `past_max_sources` and are not fetched.
2. Confirm the inventory has one line per item: `observed` with status, media type, and sha256, or `gap` with a reason.
3. If the index was fetched and no `index_item` seeds were supplied, the gap reason is `index_fetched_without_items`. Add the items and run the command again with a new input.
4. A second run of the same input adds no artifact version. Resume after a crash is the same command; the worker continues from `workflow.backfill_checkpoint`.
5. On a spectrum awards index, read each award from a table or list row. The title is the row's title, not generic link text such as Completed. The link may be `webarchive.nationalarchives.gov.uk` or another Ofcom path. A news or article URL is not an award. A seeded page whose title or URL matches an award is that award's page even when the index does not link it. An award with no fetched page is a gap `award_page_missing`. The index row has no reason.
6. A reason is quoted from that award's main text. The answer is `label`, `reason`, `span`, and `explicit`. `documented` requires `explicit` true and a span that is in the text. A keyword is only a hint. When no grok binary and no XAI key are configured, export the question with `regintel agent pending --run <id> --out questions.jsonl`, answer it with `regintel agent answer --file answers.jsonl`, then `regintel source discover --resume`. A resume does not ask a question that already has an answer. A missing reason is a gap `reason_not_found` with detail `not_reached`, `pending`, `invalid_output`, `span_unverified`, or `agent_null`.

## Done

Every index item is a source row or a gap whose reason cites a fetch or an `access_observation`. Overflow is a gap, not a silent drop.

## Stop conditions

A CAPTCHA, a login wall, or a 403 with a challenge or WAF signature, after headless Playwright and headed Playwright under Xvfb, is `needs_desktop_browser`. That blocks the source when that URL is on a primary host that this run did not fetch. A fetched primary host keeps the source investigating when another seed is blocked. After that challenge, later URLs on the same host are `host_challenged` gaps and are not requested. Requests to one host are at least two seconds apart. Do not retry the same rung from the same egress. A later rung still runs. The observation records `rung=headless` or `rung=headed`. A headed or headless fetch is `obtained_via=browser_automation`. `browser_download` is a file a person saved in a desktop browser. Load that file with `regintel source import-saved`, then `regintel source discover --resume`. 404, 429, 5xx, a missing API key, and a network error are gaps on that URL.

## Lessons

- 2026-12-10: Completeness means every index item is accounted for, with its own reason. ADR 0011 and `docs/plans/discovery-phase1-scope.md`.
- 2026-12-11: One blocked secondary URL does not block a source whose primary page was fetched.
- 2026-12-11: Award reasons are quoted from main text. Headless and headed fetches are `obtained_via=browser_automation`.
- 2026-12-11: With no grok binary and no XAI key, award questions are a handoff. `regintel agent pending`, then `regintel agent answer`, then `source discover --resume`.
