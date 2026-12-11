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
5. On a spectrum awards index, read each award from a table or list row. The title is the row's title, not generic link text such as Completed, Closed, Open, Ongoing, Live, Upcoming, or Consultation. The link may be `webarchive.nationalarchives.gov.uk` or another Ofcom path. Fetch those links on the same ladder, with the same per-host pacing. The National Archives is a separate host, so a challenge on Ofcom does not skip it. A news or article URL is not an award. The page linked from a row is that row's page. Any other fetched page attaches on its own only when one index row leads by at least 0.15 and the two share a band token. The score is the intersection over the union of band tokens and distinctive words, so `2.6 GHz` and `2600 MHz` share a token and an extra band lowers the score. Every other page, including a tie, a score under 0.6, or a page with no title, is a handoff question of kind `award_match`. The answer names row ids, or `none` with `not_an_award`. `none` and `not_an_award` false is an award the index does not list (`index_unlisted`). `none` and `not_an_award` true is a related document and is not an award. A null answer is a gap `ambiguous_award_match` with the page title and the candidate scores. While a match question is pending, a row with no page is `award_page_missing` with detail `pending_match`. After the answers, a row that still has no page is `award_page_missing`. Reason questions are asked only once that row's pages are known. A fetched or imported archive copy of a challenged URL is that lead (`obtained via archive copy`). The live URL's challenge observation stays. The index row has no reason.
6. A reason is quoted from that award's main text. The span is checked against the same text the question showed. The answer is `label`, `reason`, `span`, and `explicit`. `documented` requires `explicit` true and a span that is in the text. A keyword is only a hint. When no grok binary and no XAI key are configured, export the question with `regintel agent pending --run <id> --out questions.jsonl`, answer it with `regintel agent answer --file answers.jsonl`, then `regintel source discover --resume`. Each answer is `accepted`, `span_unverified`, `invalid_output`, or `null`. A rejected answer stays pending, is not applied, and the command exits nonzero. A null answer is completed with a null result; the gap detail is still `agent_null`. A resume does not ask a question that already has an accepted or null answer. A missing reason is a gap `reason_not_found` with detail `not_reached`, `pending`, `invalid_output`, `span_unverified`, or `agent_null`.

## Done

Every index item is a source row or a gap whose reason cites a fetch or an `access_observation`. Overflow is a gap, not a silent drop.

## Stop conditions

A CAPTCHA, a login wall, or a 403 with a challenge or WAF signature, after headless Playwright and headed Playwright under Xvfb, is `needs_desktop_browser`. That blocks the source when that URL is on a primary host that this run did not fetch. A WAF action on any other status stops at the first response and does not open another rung: AWS `x-amzn-waf-action` `captcha` or `challenge` (including HTTP 405 and 202), `cf-mitigated: challenge`, a Cloudflare or Akamai marker, or captcha HTML. The host is `host_challenged` for the rest of the run and each skipped URL is a gap. Archive hosts are requested as https before http. A fetched primary host keeps the source investigating when another seed is blocked. After a challenge, later URLs on the same host are `host_challenged` gaps and are not requested. Requests to one host are at least two seconds apart. Do not retry the same rung from the same egress. A later rung still runs after a 403. The observation records `rung=headless` or `rung=headed`. A headed or headless fetch is `obtained_via=browser_automation`. `browser_download` is a file a person saved in a desktop browser. Load that file with `regintel source import-saved`, then `regintel source discover --resume`. 404, 429, 5xx, a missing API key, and a network error are gaps on that URL.

## Lessons

- 2026-12-10: Completeness means every index item is accounted for, with its own reason. ADR 0011 and `docs/plans/discovery-phase1-scope.md`.
- 2026-12-11: One blocked secondary URL does not block a source whose primary page was fetched.
- 2026-12-11: Award reasons are quoted from main text. Headless and headed fetches are `obtained_via=browser_automation`.
- 2026-12-11: With no grok binary and no XAI key, award questions are a handoff. `regintel agent pending`, then `regintel agent answer`, then `source discover --resume`.
- 2026-12-11: Award pages match on normalised titles and URL slugs. Index links, including National Archives URLs, are fetched per host. A rejected handoff answer stays pending. A null answer is completed. An archive copy of a challenged URL is the lead, and the live challenge observation stays.
- 2026-12-11: The first WAF captcha on a host, including HTTP 405 or 202 from The National Archives, stops that host. No later rung and no later URL on it are requested. A fetched archive page is observed at the archive URL. The live URL is an inferred archive copy. A page that names several awards attaches to each of those index rows.
- 2026-12-11: A page attaches from its title, not from URL words alone. A score that is not ahead by 0.15 is `ambiguous_award_match` unless the title names each row. A Cloudflare or Akamai 404, 410, or 5xx is that URL's error and does not stop the host.
- 2026-12-11: A page attaches in code only when one index row leads by 0.15 and shares a band token. Every other page is a handoff `award_match`. `none` with `not_an_award` false is `index_unlisted`. `none` with `not_an_award` true is a related document. Reason questions wait until the match answers are in.
