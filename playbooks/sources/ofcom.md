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

The principal-stage CSV and the assignment-stage CSV are bid files on the same case. They load as `AuctionBid`, not as a second grant. Assignment-stage prices for 3.6 GHz are the published token `REDACTED`: a null amount and `redacted` true. A zero in that column is a real bid. Eligibility `REDACTED` on the principal CSV is not the amount. Copies of the files received on 2026-12-07 are under `samples/ofcom/700mhz-2021/`.

## One spec, one case per award

`ofcom.spectrum_auction:auction=<id>`. `parameters.auction.cases` replaces `fetch.files` and fills `{award_title}`, `{granted_on}`, and `{service}`. An `aliases` map on the case rewrites short bidder names to the legal names on the results notice before the row is stored, so the bid and the grant share one Party. A new award whose results notice is the same winner / ranges / licence-fee table is another case and a fixture. It does not need a parser change. `fetch.files` is a list. A file with `record: principal_bid` or `record: assignment_bid` uses `mapping.by_record` and lands on `canonical.auction_bid_v`. The grant stays on Authorization. The bid uses the same Event (`event.natural_key` `{auction}|spectrum_auction`). The engine has no Ofcom column names.

Checked against the index on 2026-12-07: <https://www.ofcom.org.uk/spectrum/spectrum-awards>. The index is the list. A row is loaded only when a current results file (winner, ranges, licence fee) was fetched.

| Award | Index year | What Ofcom publishes | Loaded |
|---|---|---|---|
| mmWave (26 GHz and 40 GHz) | 2025, completed | Results notice PDF, principal and assignment bid PDFs, bidding-data notice | `mmwave-2025`, the notice and the bid files. The bidding-data notice has no bid rows |
| 700 MHz and 3.6-3.8 GHz | 2021, completed | Results notice PDF, principal-stage CSV, assignment-stage CSV | `700mhz-2021`, the notice and both CSVs |
| 800 MHz and 2.6 GHz | 2013, completed | Final-results PDF (regulation 111) | `800mhz-2.6ghz-2013` |
| 2.3 GHz and 3.4-3.6 GHz | 2018, completed | Regulation 111 PDF from the Internet Archive. The live Ofcom URL returns 404 | `2.3-3.4ghz-2018`. Five ranges. Each licence fee counts, including Telefónica's two |
| 870-876 MHz and 915-921 MHz | 2014, completed | Licence-exempt statement, not an auction of licences | not loaded |
| 600 MHz | 2013, completed | Statement awarding one interim DTT licence to Arqiva | not loaded |
| 542-550 MHz Cardiff and 758-766 MHz Manchester | 2008, completed | Regulations notice | not loaded |
| 1452-1492 MHz (L Band) | 2008, completed | Spectrum access licence 309189 | `1452-1492mhz-2008`. Qualcomm UK Spectrum Limited, £8,334,000, 1452-1492 MHz |
| 10, 28, 32 and 40 GHz | 2007, completed | Award-design statements. No winners file found | not loaded |
| 1785-1805 MHz, Northern Ireland | 2007, completed | Award-design statement and regulations notice. No winners file found | not loaded |
| 412-414 MHz / 422-424 MHz | 2006, completed | Award-design statement. No winners file found | not loaded |
| 1781.7-1785 / 1876.7-1880 MHz | 2006, completed | Award-design statement. No winners file found | not loaded |
| 3.4 GHz fixed wireless access | 2003, completed | Named on the index. No current results page found | not loaded |
| 28 GHz broadband fixed wireless access | 2000, completed | Described on the above-5 GHz page as a 2000 Radiocommunications Agency auction. No winners-and-fees file found | not loaded |
| Third generation (3G) mobile | 2000, completed | DTI press release P/2000/296 in the spectrumauctions archive, plus the frequency schedule in SI 1999/3162 | `3g-2000`. Five provisional winners. The fee is once per licence |
| 790-862 MHz; 2500-2690 MHz; Digital Dividend Review | 2009 and 2008 | Index status is closed, superseded by the 800 MHz and 2.6 GHz award | not loaded |
| 1.4 GHz (1492-1517 MHz) | future | Auction expected in the first half of 2027 | not loaded |

### URLs for the awards with a live results notice

`mmwave-2025`. Page: <https://www.ofcom.org.uk/spectrum/spectrum-awards/award-of-26-ghz-and-40-ghz-mmwave-spectrum-by-auction>. Results file (loaded): <https://www.ofcom.org.uk/siteassets/resources/documents/consultations/category-1-10-weeks/237135-enabling-mmwave-spectrum-for-new-uses/associated-documents/oct-25-updates/regulation-120-results-of-the-mmwave-auction.pdf?v=406750>. Bid files (loaded): principal stage <https://www.ofcom.org.uk/siteassets/resources/documents/consultations/category-1-10-weeks/237135-enabling-mmwave-spectrum-for-new-uses/associated-documents/oct-25-updates/mmwave-auction---principal-stage-bids-and-results.pdf?v=407419>, assignment stage <https://www.ofcom.org.uk/siteassets/resources/documents/consultations/category-1-10-weeks/237135-enabling-mmwave-spectrum-for-new-uses/associated-documents/oct-25-updates/mmwave-auction---assignment-stage-bids-and-results.pdf?v=407420>, bidding-data notice <https://www.ofcom.org.uk/siteassets/resources/documents/consultations/category-1-10-weeks/237135-enabling-mmwave-spectrum-for-new-uses/associated-documents/oct-25-updates/regulation-120---auction-bidding-data.pdf?v=407417>.

`700mhz-2021`. Page: <https://www.ofcom.org.uk/spectrum/spectrum-awards/700-mhz-and-3.6-3.8-ghz-auction>. Results file (loaded): the regulation 121 notice below. Bid files (loaded): principal CSV <https://www.ofcom.org.uk/siteassets/resources/documents/spectrum/spectrum-management/spectrum-awards/700-mhz-and-3.6-3.8-ghz/auction-data/principal-stage-bid-data.csv?v=191059>, assignment CSV <https://www.ofcom.org.uk/siteassets/resources/documents/spectrum/spectrum-management/spectrum-awards/700-mhz-and-3.6-3.8-ghz/auction-data/assignment-stage-bid-data.csv?v=191058>.

`800mhz-2.6ghz-2013`. Results file (loaded): <https://www.ofcom.org.uk/siteassets/resources/documents/spectrum/spectrum-information/4g-final-results.pdf?v=334392> (1 March 2013). The licence fee is the last amount. Base price and additional prices are also printed. Design pages, not the results file: <https://www.ofcom.org.uk/spectrum/spectrum-awards/award-800mhz-2.6ghz>, <https://www.ofcom.org.uk/spectrum/spectrum-awards/combined-award>.

### Archive awards loaded on 2026-12-09

`2.3-3.4ghz-2018`. The live regulation 111 URL returns 404. The file that loaded is the Internet Archive copy, GET 200 on 2026-12-09, no Cloudflare challenge: <https://web.archive.org/web/20180706190941/https://www.ofcom.org.uk/__data/assets/pdf_file/0018/112932/Regulation-111-Final-outcome-of-award.pdf>. The fixture is that PDF. `files[].archived_copy` is true, so `provenance.capture.archived_copy` is true. `layout: licence_fee_line` keeps each licence fee with its own range. Telefónica has two fees, so this case does not set `price_scope`. `SUM(price_for_total)` is £1,369,879,000 across five ranges. Dated 13 April 2018.

| Winner | Range | Licence fee |
|---|---|---|
| EE Limited | 3540-3580 MHz | £303,594,000 |
| Hutchison 3G UK Limited | 3460-3480 MHz | £164,429,000 |
| Telefónica UK Limited | 2350-2390 MHz | £205,896,000 |
| Telefónica UK Limited | 3500-3540 MHz | £317,720,000 |
| Vodafone Limited | 3410-3460 MHz | £378,240,000 |

`3g-2000`. Winners and fees are DTI news release P/2000/296, 27 April 2000, "BYERS ANNOUNCES 3G MOBILE LICENCE WINNERS", saved from <https://web.archive.org/web/20070930031550/http://www.ofcom.org.uk/static/archive/spectrumauctions/press/200427.htm>. That page has no hertz. The ranges are the Schedule to the Wireless Telegraphy (Third Generation Licences) Regulations 1999, <https://www.legislation.gov.uk/uksi/1999/3162/made>, joined by licence letter. The release calls the winners provisional. Names are the ones printed there, not later company names. `price_scope` is `bidder`. `SUM(price_for_total)` is £22,477,400,000. Fourteen ranges. `archived_copy` is true. A live GET of the press page is HTML, which this loader rejects, so the onboard uses the joined fixture. Do not import the HTML on its own.

`1452-1492mhz-2008`. Spectrum access licence 309189, Qualcomm UK Spectrum Limited, £8,334,000, 1452.000-1492.000 MHz, issued 16 May 2008. The copy read on 2026-12-09 says it was varied on 19 June 2015. The fee and the permitted frequencies are the ones printed in that copy. GET of the PDF returned 403 with a Cloudflare challenge. The fixture is the transcribed table. The box downloads:

`https://www.ofcom.org.uk/siteassets/resources/documents/consultations/7920-licence-variation-1.4ghz/statement/sa_1452_licence_qualcomm_0309189.pdf?v=334701`

```bash
regintel import 'ofcom.spectrum_auction:auction=2.3-3.4ghz-2018' \
  --file /home/box/Downloads/Regulation-111-Final-outcome-of-award.pdf \
  --source-url 'https://web.archive.org/web/20180706190941/https://www.ofcom.org.uk/__data/assets/pdf_file/0018/112932/Regulation-111-Final-outcome-of-award.pdf' \
  --obtained-via http_get
regintel import 'ofcom.spectrum_auction:auction=1452-1492mhz-2008' \
  --file /home/box/Downloads/sa_1452_licence_qualcomm_0309189.pdf \
  --source-url 'https://www.ofcom.org.uk/siteassets/resources/documents/consultations/7920-licence-variation-1.4ghz/statement/sa_1452_licence_qualcomm_0309189.pdf?v=334701' \
  --obtained-via browser_download
```

The 2018 archive URL answered a plain GET from this network. The Qualcomm URL is the one behind Cloudflare.

### Awards still not loaded, and why

Checked again on 2026-12-09. A row is still unloaded when no retrieved official file gives a winner and an exact fee.

| Award | Why it is not loaded |
|---|---|
| 870-876 / 915-921 MHz, 2014 | Licence-exempt statement, not an auction of licences |
| 600 MHz, 2013 | Statement of one interim DTT licence to Arqiva, not this results layout |
| Cardiff / Manchester, 2008 | Regulations notice. No winner and fee table retrieved |
| 10, 28, 32 and 40 GHz, 2007 | Award-design statements. No winners file retrieved. Current holdings are not the award |
| 1785-1805 MHz, Northern Ireland, 2007 | Ofcom's 2006/07 annual report names Personal Broadband UK Limited and the band, and does not state the fee |
| 412-414 / 422-424 MHz, 2006 | The same annual report says Arqiva bid £1.5 million for four lots. That figure is rounded, so it is not loaded |
| 1781.7-1785 / 1876.7-1880 MHz, 2006 | The annual report gives a rounded £3.8 million total and not each fee. A 2016 consultation lists later holders after trades, not the 2006 prices. News sites that print the twelve fees were not used |
| 3.4 GHz fixed wireless, 2003 | No winners-and-fees file retrieved |
| 28 GHz broadband fixed wireless, 2000 | No winners-and-fees file retrieved |
| 790-862 / 2500-2690 and the Digital Dividend Review | Superseded by the 2013 award. Not loaded again |
| 1.4 GHz | Future award, expected in 2027 |

### Pages for awards that are not loaded

2.3 and 3.4 GHz daily round prices: <https://www.ofcom.org.uk/spectrum/spectrum-awards/daily-updates2>. The live regulation 111 URL cited on 14 July 2021, <https://www.ofcom.org.uk/__data/assets/pdf_file/0018/112932/Regulation-111-Final-outcome-of-award.pdf>, returned 404 on 2026-12-07. The award is loaded from the Internet Archive copy above, not from the daily prices and not from the section 400 accounts.

870-876 / 915-921: <https://www.ofcom.org.uk/spectrum/frequencies/870-915>.

600 MHz: <https://www.ofcom.org.uk/spectrum/spectrum-awards/600mhz-award>.

Cardiff and Manchester: <https://www.ofcom.org.uk/spectrum/spectrum-awards/notice524>.

L Band design pages, not the licence: <https://www.ofcom.org.uk/spectrum/spectrum-awards/1452_1492> and <https://www.ofcom.org.uk/spectrum/spectrum-awards/1452-1492>. The loaded file is licence 309189, linked above.

10, 28, 32 and 40 GHz: <https://www.ofcom.org.uk/spectrum/spectrum-awards/10ghz> and <https://www.ofcom.org.uk/spectrum/spectrum-awards/10-40ghz>. Current holdings, after trades, are on <https://www.ofcom.org.uk/spectrum/frequencies/above-5ghz>. That page is not the award notice.

1785-1805 MHz: <https://www.ofcom.org.uk/spectrum/spectrum-awards/availspec> and <https://www.ofcom.org.uk/spectrum/spectrum-awards/award1785>.

412-414 / 422-424 MHz: <https://www.ofcom.org.uk/spectrum/spectrum-awards/spectrum_award>.

1781.7-1785 / 1876.7-1880 MHz: <https://www.ofcom.org.uk/spectrum/spectrum-awards/1781>.

28 GHz broadband fixed wireless, as described in 2017: <https://www.ofcom.org.uk/spectrum/frequencies/above-5ghz>.

3G archive cited by Ofcom on 14 July 2021: <https://webarchive.nationalarchives.gov.uk/20080715010941/http://www.ofcom.org.uk/static/archive/spectrumauctions>. The winners page used above is the same archive via the Internet Archive. The consultation is <https://www.ofcom.org.uk/siteassets/resources/documents/consultations/category-2-6-weeks/221990-proposed-annual-licence-fees-for-2100-mhz-spectrum/associated-documents/supporting-documents/1900_2100-mhz-condoc.pdf?v=326645>.

## The file this onboard GETs

`https://www.ofcom.org.uk/siteassets/resources/documents/spectrum/spectrum-management/spectrum-awards/700-mhz-and-3.6-3.8-ghz/notices/notice-reg-121.pdf?v=326352`

The fixture is the text of that notice, not the PDF bytes. A live response whose body starts with `%PDF` is turned into page text and then the same parser.

Page text from the PDF puts the fee on the first row of a winner and that winner's later ranges after the fee. Those ranges stay with the winner who paid. The document title is not a winner. `pdftotext -layout` keeps the licensee in the left column and the fee further right; a line-oriented extract puts each fragment on its own line. Header lines and column labels (`whom licence granted`, `prices paid`, `N/A`) are not name fragments. A name split around the frequency column stays one winner until it ends in Limited or Company. When the notice lists the winners in bullets, those names are the canonical ones. The licence fee is the largest amount on that winner, so an additional price of £0 does not replace it. A PDF header that splits the last letter (`commitmen t`) is one word, and a tie between commitment columns uses the Total column. `fetch.parse.version` is 5. A stored row whose `locator.parser_version` is missing or lower is mapped again, even when the file sha is unchanged. A key the new parse does not emit is superseded only when it belongs to the file or auction being imported. The version on any other row is left alone.

The layout text of the 2021, 2013, and mmWave notices is stored next to the line-oriented fixtures (`*.layout.txt`). `pdftotext` without `-layout` splits `Licensee`, `Frequencies`, and `Licence fee paid` onto their own lines, and the mmWave notice prints the fee label after the first name. A sentence (it ends in `.`, `:`, or `;`, starts with a lowercase letter, or says "shall" or "requires") is not a winner. A name of more than eight words, or one that still contains that punctuation, fails the import with `parse_error` instead of being stored. Both extracts have to produce the same winners.

The spectrum access licence PDF is also a document span on the event, the award, and the spectrum assignment. The typed-up notice stays the primary record. The span cites the PDF.

A spectrum access licence PDF, such as licence 309189, is not an award table. The real licence says `Licence no`, names Qualcomm UK Spectrum Limited as the Licensee, and prints the fee £8,334,000 in the body. Importing it stores the PDF on the current 1452-1492 MHz award and does not add a second row. A licence PDF with no matching award, and any other award PDF the parser cannot read, is `unsupported_format`. Coverage `records_loaded` for one of these scopes is the current award blocks. Bids are a separate column.

`regintel repair parses` puts back facts that an earlier version bump superseded without reading their file, and drops the version stamp on those rows. Run it once on a database that still has that damage. A second run changes nothing.

A second load of the same auction used to open another event. The oldest event is kept and relationships move onto it. `alembic upgrade head` (through `0012_obtained_via_and_events`) does that for events already stored.

Correct a notice that was loaded by the old split:

```bash
regintel import 'ofcom.spectrum_auction:auction=700mhz-2021' \
  --file /path/to/notice-reg-121.pdf \
  --source-url 'https://www.ofcom.org.uk/siteassets/resources/documents/spectrum/spectrum-management/spectrum-awards/700-mhz-and-3.6-3.8-ghz/notices/notice-reg-121.pdf?v=326352' \
  --obtained-via browser_download
```

A live onboard that can GET the PDF does the same rewrite. Set `REGINTEL_EGRESS` to the network the file was read on.

The same command completes every waiting `BLOCKED_NEEDS_HUMAN` onboard for `ofcom.auction.700mhz-2021`, and a `failed` run whose failure was an access block, including a run the first import did not attach to. `blocked_runs_closed` is that count. Run it again when an older blocked run is still open. The records stay as they are (`records` 0 when the notice is already stored).

## Access, checked 2026-12-07

The award page states no rate limit. The client copies the ULS politeness: 600 per minute, no minimum delay. The tabular GET does not set a user agent. The playbook for this template says not to.

`robots.txt` read on 2026-12-07 disallows `/episerver/`, `/utils/`, `/externalContentView/`, `/listed-events-consent-form`, `/search-results`, `/*?query=`, and `/*?SelectedContentFilter=`. It allows `/*.js` and `/*.css`. The results PDFs are not in those paths. The `?v=` on a siteassets URL is not one of those query disallow rules.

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

Auction 105 is already a `tabular_file` source. Its auction id is read from the event description. Its price is `net_license_price` and each row counts. Its spectrum rows have no hertz. Both awards are rows of this view. Apply `alembic upgrade head` (through `0012_obtained_via_and_events`) before querying bids. That upgrade also merges duplicate events that share an auction.

Bids by bidder across rounds:

```sql
SELECT auction_id, bidder_name, round, amount, redacted, currency
  FROM canonical.auction_bid_v
 WHERE superseded_at IS NULL
   AND stage = 'principal'
 ORDER BY auction_id, bidder_name, NULLIF(round, '')::numeric;
```

The last principal-stage amount next to the licence fee. `price_for_total` is the fee once. A redacted assignment amount stays null.

```sql
WITH last_bid AS (
  SELECT DISTINCT ON (auction_id, bidder_name)
         auction_id, bidder_name, round, amount
    FROM canonical.auction_bid_v
   WHERE superseded_at IS NULL
     AND stage = 'principal'
     AND redacted = false
     AND amount IS NOT NULL
   ORDER BY auction_id, bidder_name, NULLIF(round, '')::numeric DESC
)
SELECT a.auction_id, a.winner_name, a.price_for_total, b.round AS last_round, b.amount AS last_principal_bid
  FROM canonical.spectrum_auction_award a
  JOIN last_bid b
    ON b.auction_id = a.auction_id
   AND b.bidder_name = a.winner_name
 WHERE a.price_for_total IS NOT NULL;
```

```
regintel spec validate 'ofcom.spectrum_auction:auction=700mhz-2021'
regintel spec probe 'ofcom.spectrum_auction:auction=700mhz-2021'
regintel onboard 'ofcom.spectrum_auction:auction=700mhz-2021'
regintel onboard 'ofcom.spectrum_auction:auction=800mhz-2.6ghz-2013'
regintel onboard 'ofcom.spectrum_auction:auction=mmwave-2025'
```

A scripted GET that stops on the Cloudflare challenge leaves the run waiting. A file a desktop browser already saved is loaded with the command in `steps/import-existing.md`. Pass that file's URL from the case as `--source-url`. The notice, each bid file, and the bidding-data notice are separate imports when they were saved one at a time. `alembic upgrade head` must include `0011_auction_bid`.

```bash
regintel import 'ofcom.spectrum_auction:auction=800mhz-2.6ghz-2013' \
  --file /path/to/4g-final-results.pdf \
  --source-url 'https://www.ofcom.org.uk/siteassets/resources/documents/spectrum/spectrum-information/4g-final-results.pdf?v=334392' \
  --obtained-via browser_download

regintel import 'ofcom.spectrum_auction:auction=mmwave-2025' \
  --file /path/to/regulation-120-results-of-the-mmwave-auction.pdf \
  --source-url 'https://www.ofcom.org.uk/siteassets/resources/documents/consultations/category-1-10-weeks/237135-enabling-mmwave-spectrum-for-new-uses/associated-documents/oct-25-updates/regulation-120-results-of-the-mmwave-auction.pdf?v=406750' \
  --obtained-via browser_download

regintel import 'ofcom.spectrum_auction:auction=700mhz-2021' \
  --file /home/box/Downloads/principal-stage-bid-data.csv \
  --source-url 'https://www.ofcom.org.uk/siteassets/resources/documents/spectrum/spectrum-management/spectrum-awards/700-mhz-and-3.6-3.8-ghz/auction-data/principal-stage-bid-data.csv?v=191059' \
  --obtained-via browser_download

regintel import 'ofcom.spectrum_auction:auction=700mhz-2021' \
  --file /home/box/Downloads/assignment-stage-bid-data.csv \
  --source-url 'https://www.ofcom.org.uk/siteassets/resources/documents/spectrum/spectrum-management/spectrum-awards/700-mhz-and-3.6-3.8-ghz/auction-data/assignment-stage-bid-data.csv?v=191058' \
  --obtained-via browser_download

regintel import 'ofcom.spectrum_auction:auction=mmwave-2025' \
  --file /home/box/Downloads/mmwave-auction---principal-stage-bids-and-results.pdf \
  --source-url 'https://www.ofcom.org.uk/siteassets/resources/documents/consultations/category-1-10-weeks/237135-enabling-mmwave-spectrum-for-new-uses/associated-documents/oct-25-updates/mmwave-auction---principal-stage-bids-and-results.pdf?v=407419' \
  --obtained-via browser_download

regintel import 'ofcom.spectrum_auction:auction=mmwave-2025' \
  --file /home/box/Downloads/mmwave-auction---assignment-stage-bids-and-results.pdf \
  --source-url 'https://www.ofcom.org.uk/siteassets/resources/documents/consultations/category-1-10-weeks/237135-enabling-mmwave-spectrum-for-new-uses/associated-documents/oct-25-updates/mmwave-auction---assignment-stage-bids-and-results.pdf?v=407420' \
  --obtained-via browser_download

regintel import 'ofcom.spectrum_auction:auction=mmwave-2025' \
  --file /home/box/Downloads/regulation-120---auction-bidding-data.pdf \
  --source-url 'https://www.ofcom.org.uk/siteassets/resources/documents/consultations/category-1-10-weeks/237135-enabling-mmwave-spectrum-for-new-uses/associated-documents/oct-25-updates/regulation-120---auction-bidding-data.pdf?v=407417' \
  --obtained-via browser_download
```
