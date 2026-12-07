# FCC facts

When to use this: any FCC source (ECFS, ICFS, ULS, ELS). Dated observations and the long Phase 1–3 notes are frozen in `docs/history/fcc_source_research.md`. This page is the current rule.

## Inputs

A source spec under `specs/fcc/` and `policy/autonomy_policy.yaml`. Published limits in the policy win over anything remembered from a previous run.

## Hosts and how to reach them

| Host | What it serves | Access |
|---|---|---|
| `publicapi.fcc.gov` | ECFS filings and proceedings JSON | Plain GET. Registered `FCC_API_DATA_GOV_KEY` from the environment. `DEMO_KEY` is for mocks only. |
| `www.fcc.gov/ecfs/document` | Filer-upload attachments | `browser_download`: plain GET, then Playwright (headless, then headed under a private Xvfb). |
| `docs.fcc.gov` | FCC-issued orders | Plain GET. In scope. |
| `data.fcc.gov` | ULS bulk zips | Plain GET. No published rate limit, so no extra delay. |
| `auctiondata.fcc.gov` | Public Reporting System results files | Plain GET. The zip link in the page nav returns HTML. The file is that path plus `/download`. No published rate limit. |
| `fccprod.servicenowservices.com` | ICFS public portal | UI-equivalent crawl only. Do not craft widget filters, call the Table API, or use CSV/Excel export (those returned 401). |
| `api-prod.fcc.gov` | ICFS exhibit bytes | Plain GET of the attachment URL the public page shows. |
| `apps.fcc.gov`, `apps2.fcc.gov`, `fjallfoss.fcc.gov` | ELS | Parked. Scripted GET and headless Chrome were both 403. Leave it blocked. |

## Published pacing

- **ECFS:** one request every 7.2 seconds. That is the api.data.gov ceiling of 500/hour for one key. Do not go faster, and do not add a slower courtesy delay.
- **ICFS:** 6 requests a minute, and at least 10 seconds between requests. That is the approved robots override (Jason, 2026-12-05).
- **ULS:** no published limit. Do not invent one.
- On HTTP 429, wait for `Retry-After` when it is longer than the interval, then back off. Record the wait.

## Per-network observations (dated)

- **2026-12-05, box egress.** `data.fcc.gov`, `publicapi.fcc.gov`, `docs.fcc.gov`, and `api-prod.fcc.gov` returned 200. `www.fcc.gov`, `apps.fcc.gov`, and the ELS hosts returned Akamai 403 to scripted clients.
- **2026-12-06, box egress.** `www.fcc.gov/ecfs/document` returned 403 to plain GET, headless Playwright, and headed Playwright under Xvfb. No client was spoofed. A hand-driven desktop Chrome session was served; that session is history only, not a harvest mode.
- A 403 on one network says nothing about another. Record each result in `registry.access_observation` with `egress` set to the network (`box`, `vm`). The first step on the production VM is a re-test of a few 23-320 attachment URLs for egress `vm`. If that is also 403, open `gate:fcc_access_request` and stop. Do not evade.

## Auction results

Auction 105 (3.5 GHz priority access licenses, closed 2020-08-25, AU Docket 19-244) is the completed auction. The source is the Public Reporting System results-by-license file: one row per license won, with bidder, FRN, county, and gross and net price. The spec is `specs/fcc/auction_results.spec.yaml`. It uses `tabular_file`. There is no auction code in the engine.

A Public Reporting System round-results file, when one is loaded later, uses the same `AuctionBid` concept as an Ofcom round bid (`docs/decisions/0010-auction-bid.md`). `auction_id` is the auction number, `stage` is the round stage, `round` is the round, `bidder_name` is the bidder, `amount` is that round's bid, `currency` is USD, and `band_or_lot` is the license or market. The other PRS columns stay in `source_columns`. The results-by-license file below is the grant, not those round rows.

The winning bidder is a Party (`fcc.frn`). The auction is a Proceeding (`fcc.auction`, and `fcc.docket` when `docket` is passed). The license is an Authorization. `service` is a parameter (Auction 105 is `priority_access`); it is not fixed in the spec. The county is a spectrum assignment. The closing date is an Event when `closed_on` is passed. Gross and net prices stay on the authorization's `attrs`. The spec sets `price_currency` to USD. The file has no per-license frequency and no short-form application. This column map is the county layout. Do not point it at an auction whose file uses different headers.

A load that skipped rows already stored still fills `price_currency` on current authorizations of this source that have none. Re-import the saved zip:

```bash
regintel import 'fcc.auction:auction=105' \
  --file /path/to/results_by_license.zip \
  --source-url 'https://auctiondata.fcc.gov/public/projects/auction105/static_files/results_by_license.zip/download' \
  --obtained-via browser_download
```

`currency_filled` in the result is how many rows gained the currency. The same fill, without reading the file again:

```bash
regintel backfill currency --scope 'fcc.auction:auction=105'
```

```
regintel spec probe 'fcc.auction:auction=105'
regintel onboard 'fcc.auction:auction=105,closed_on=2020-08-25,docket=19-244,band=3550-3650MHz,service=priority_access'
```

`REGINTEL_HISTORY_MODE=sample` loads `fetch.limits.sample` rows (20). `full_history` reads the whole file. The checked-in fixture is three rows copied from the public zip: the first license (Alabama Power Company) and two Barbour County licenses won by AirFi, Inc. Live HTTP GETs `.../results_by_license.zip/download`.

## Stop conditions

Stop on a CAPTCHA, a login wall, or a browser 403 or challenge. Record the gap with the network and the time. Never rotate IPs, spoof a user agent, borrow cookies, imitate a person, or hide automation.

## Lessons

- **2026-12-05.** Unknown ECFS query parameters are silently ignored, so a filter must be checked against the rows that came back (filter echo). `q=` is full text and matches mentions, not only filers.
- **2026-12-05.** ICFS list data comes from a ServiceNow widget that accepts a client-supplied table and filter. Replaying the request the public UI already made is allowed. Inventing a new filter is not (`no_crafted_internal_rpc`).
- **2026-12-05.** ULS `counts` is physical lines, not records. Embedded newlines in free-text members (CP, SF, and others) must be joined before a row is counted.
- **2026-12-06.** Matching a downloaded file to a filing afterwards by name or content put attachments on the wrong filings. Bind the URL to the bytes when GET or Playwright saves them.
- **2026-12-06.** Astranis Projects USA LLC (ICFS FRN 0032990756) and Astranis Space Technologies Corp. (ECFS) are affiliates, not one party. Exact FRN merges are automatic when the names normalize the same. A resemblance that is not the same normalized name waits for review and is never `same_as`.
- **2026-12-07.** One company with no FRN was a new party on every filing. `regintel resolve parties` merges current parties that share a normalized name and at most one FRN. It supersedes the duplicates and moves identifiers and relationships. Two FRNs under one name stay split. Re-import uses the same finder, and the FRN next to the applicant wins over the first FRN link on the page.
- **2026-12-07.** The merge commits every 2,000 parties and resumes from the rows that are still current. A name of two characters or fewer is not merged. A resemblance is queued only when the names share a token. A public-company suffix (`plc`, `ventures`, and the same class) is an organization. Apply migration `0010_party_name_lookup` first.

A name with several FRNs is one queue row (`same name, N FRNs`), not a pair for every FRN. Parties that each have a different FRN are not queued as the same party. Each name queues at most 25 resemblances. To drop a queue written by an earlier run, pass the time that run started. `withdrawn` is how many `queue:human` rows were superseded. `same_as` rows stay.

```
regintel resolve parties --batch-size 2000
regintel resolve parties --withdraw-run 2026-12-07T00:00:00Z
```
