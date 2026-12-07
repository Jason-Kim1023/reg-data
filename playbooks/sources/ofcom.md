# Ofcom — Office of Communications

Facts for the United Kingdom. The source recipe is `specs/ofcom/spectrum_auction.spec.yaml`. The query is `docs/decisions/0007-spectrum-auction-award.md`. Totals use `price_for_total` (`docs/decisions/0009-auction-price-total.md`).

## Jurisdiction

`GB`. `data_protection_regime` is `gdpr_like`. The notice used here is company names and public fees, not personal data. The policy gate `new_jurisdiction_pii` is written for the first source in such a jurisdiction, and the onboard context does not pass the fields that gate reads, so it does not fire. Do not set the regime to `none` to hide that. Do not weaken the rule.

## Award chosen

The completed **700 MHz and 3.6–3.8 GHz** award. The regulation 121 notice is dated **27 April 2021**. It names four winners, ten frequency ranges, and one fee per winner.

| Winner | Fee | Ranges |
|---|---|---|
| EE Limited | £475,000,000 | 723–733, 778–788, 738–758, 3680–3720 MHz |
| Hutchison 3G UK Limited | £280,000,000 | 713–723, 768–778 MHz |
| Telefónica UK Limited | £448,000,000 | 703–713, 758–768, 3760–3800 MHz |
| Vodafone Limited | £176,400,000 | 3720–3760 MHz |

The fee is the winner's total (`price_scope = bidder`). It repeats on each range. The grain of a loaded row is one range, so the source total is **10**, not 4.

The parameter is locked to `700mhz-2021`. `tabular_file` reads one file URL. A second award is a second spec.

The principal-stage CSV (44 data rows) and the assignment-stage CSV (19 data rows) are bid files. This onboard does not GET them. Assignment-stage prices for 3.6 GHz are the published token `REDACTED`. They are not the licence fee. Copies of the text received on 2026-12-07 are under `samples/ofcom/700mhz-2021/`.

## The file this onboard GETs

`https://www.ofcom.org.uk/siteassets/resources/documents/spectrum/spectrum-management/spectrum-awards/700-mhz-and-3.6-3.8-ghz/notices/notice-reg-121.pdf?v=326352`

The fixture is the text of that notice, not the PDF bytes. A live response whose body starts with `%PDF` is turned into page text and then the same parser.

Page text from the PDF puts the fee on the first row of a winner and that winner's later ranges after the fee. Those ranges stay with the winner who paid. The document title is not a winner. `fetch.parse.version` is 2. A stored row whose `locator.parser_version` is missing or lower is mapped again, even when the file sha is unchanged. A key the new parse does not emit is superseded.

Correct a notice that was loaded by the old split:

```bash
regintel import 'ofcom.spectrum_auction:auction=700mhz-2021' \
  --file /path/to/notice-reg-121.pdf \
  --source-url 'https://www.ofcom.org.uk/siteassets/resources/documents/spectrum/spectrum-management/spectrum-awards/700-mhz-and-3.6-3.8-ghz/notices/notice-reg-121.pdf?v=326352' \
  --obtained-via browser_download
```

A live onboard that can GET the PDF does the same rewrite. Set `REGINTEL_EGRESS` to the network the file was read on.

The same command completes every waiting `BLOCKED_NEEDS_HUMAN` onboard for `ofcom.auction.700mhz-2021`, including a run the first import did not attach to. `blocked_runs_closed` is that count. Run it again when an older blocked run is still open. The records stay as they are (`records` 0 when the notice is already stored).

## Access, checked 2026-12-07

The award page states no rate limit. The client copies the ULS politeness: 600 per minute, no minimum delay. The tabular GET does not set a user agent. The playbook for this template says not to.

`robots.txt` allows `/spectrum/frequencies/`, `/spectrum/spectrum-awards/`, and `/siteassets/`. It disallows `/episerver/`, `/utils/`, `/externalcontentview/`, `/listed-events-consent-form`, and query strings on `/siteassets/resources/documents/consultations/`. The notice is not in those paths.

From the cloud-agent network, `GET` of `www.ofcom.org.uk` returned **403** and a Cloudflare interstitial (`cf-mitigated: challenge`, title "Just a moment"). Headless Chrome returned the same page. Playwright is not installed. That is a stop. The onboard records `registry.access_observation` and a coverage gap and does not retry. A network that receives the PDF loads it.

## Query

`price_amount` is numeric. A bidder fee is repeated on each range, so `SUM(price_amount)` counts it once per range. `price_for_total` is that fee on one row of the winner, and a per-licence price on every row.

```sql
SELECT jurisdiction_code, auction_id, winner_name, price_amount, price_for_total,
       price_currency, price_scope, freq_low_hz, freq_high_hz
  FROM canonical.spectrum_auction_award
 ORDER BY jurisdiction_code, auction_id, winner_name, freq_low_hz;
```

The cross-country total is one sum per currency. It does not convert GBP to USD.

```sql
SELECT price_currency, SUM(price_for_total) AS total
  FROM canonical.spectrum_auction_award
 GROUP BY price_currency;
```

One auction:

```sql
SELECT jurisdiction_code, auction_id, price_currency, SUM(price_for_total) AS auction_total
  FROM canonical.spectrum_auction_award
 GROUP BY jurisdiction_code, auction_id, price_currency;
```

Auction 105 is already a `tabular_file` source. Its auction id is read from the event description. Its price is `net_license_price` and each row counts. Its spectrum rows have no hertz. Both awards are rows of this view. Apply migration `0009_auction_price_total` (`alembic upgrade head`) before querying `price_for_total`.

```
regintel spec validate 'ofcom.spectrum_auction:auction=700mhz-2021'
regintel spec probe 'ofcom.spectrum_auction:auction=700mhz-2021'
regintel onboard 'ofcom.spectrum_auction:auction=700mhz-2021'
```

A scripted GET that stops on the Cloudflare challenge leaves the run waiting. The PDF a desktop browser already saved is loaded with the command in `steps/import-existing.md`. The two bid CSVs are not this spec's file.
