# Filing portal

When to use it: a JavaScript site whose public pages list applications and exhibits. ICFS is this type.

## Inputs

A spec whose access kind is `browser_portal`. For ICFS SAT the scope key is `icfs.sat`.

## Enumeration

The spec declares `fetch.enumeration.strategy`. `rendered_lists` opens the public home lists. `follow_rendered_links` keeps opening file numbers that those public pages link, which is the full-history walk. It does not craft an internal query. A file number is taken from a link's `number` parameter, from a table cell whose whole text is a file number, or from a JSON field named in `fetch.enumeration.discover`. That includes a field inside an XHR body stored as a JSON string. A number typed in a comment or an attachment name is not queued. `--limit` on `regintel crawl portal` stops after that many records are opened. A number whose filing has an applicant is not opened again and does not count toward `--limit`. Its stored capture still contributes the file numbers it links, with no new request. A raw row that was never mapped is not treated as done. A stored filing with no applicant is not done either: the next crawl opens it again, and `map` writes the applicant onto that filing. `--recapture <file>` adds record ids that are not on the current home list, one id per line. The live render waits for the spec's `wait_for` selector (or the first `page_signature.required_selectors` entry) before saving the page. A page that still has no applicant and no exhibits is an incomplete capture: it is a retryable gap and is not stored, so the next crawl opens it again. A page that says the number does not exist is `not_found`: the row is kept and later crawls do not open it. Numbers the pages never show stay a coverage gap.

## Steps

1. `regintel crawl portal --spec icfs.sat --dry-run` prints the home URL and the pace. It does not fetch. Check: `pace.max_requests_per_min` is 6 and `min_delay_ms` is 10000, and `crafted_queries` is false.
2. `regintel crawl portal --spec icfs.sat` renders the public home, then each SAT file number's public summary, then downloads exhibit URLs with plain GET. With `REGINTEL_LIVE_HTTP=0` it stops with `live_http_disabled`. Check: `raw.source_record` has `icfs:<file number>`, and `raw.fetch` has a row per page.
3. Run it again after a restart. File numbers whose filing has an applicant are `skipped` and their summary pages are not opened again. A filing with no applicant is opened again. Linked numbers in the stored capture are still queued. A new file number on the home list is still opened. `--limit` counts only pages this run opens.
4. To open empty captures that are not on the current home list, write one file number per line and pass the file:

```bash
regintel crawl portal --spec icfs.sat --recapture /tmp/icfs-recapture.txt
```

The lines are the file numbers, not a source name. `REGINTEL_LIVE_HTTP=1` is required for the live crawl. When the recaptured page names the applicant, the `applicant_missing` harvest row for that filing is closed and the coverage gap that said the applicant was missing is superseded.

Filings that already have a raw row and no applicant are the list. Write that result to the file, one number per line:

```sql
SELECT regexp_replace(sr.natural_key, '^icfs:', '')
  FROM raw.source_record sr
  JOIN evidence.provenance p ON p.source_record_id = sr.source_record_id
  JOIN canonical.filing_v f
    ON f.provenance_id = p.provenance_id AND f.superseded_at IS NULL
 WHERE sr.record_type = 'application'
   AND sr.natural_key LIKE 'icfs:%'
   AND NOT EXISTS (
        SELECT 1
          FROM graph.relationship_v r
         WHERE r.from_entity_id = f.entity_id
           AND r.rel_type = 'applied_by'
           AND r.superseded_at IS NULL
   );
```

## Done

Every SAT file number on the rendered lists is stored or skipped, exhibits are stored or gap-with-reason, and the coverage report names any history the lists do not show.

## Stop conditions

A CAPTCHA, login wall, or HTTP 403 stops the crawl. Do not open `/api/now/table`, `list.do`, or a URL with `sysparm_query`. Do not set a user agent or hide automation. Leave SES, ITC, and SCL numbers on the page; this spec stores SAT only.

## Lessons

- **2026-12-05.** The ICFS home GET is a ServiceNow shell with no file numbers. File numbers appear only after the public UI renders. A missing render is a gap, not a reason to query the table API.
- **2026-12-07.** A file number in the prose of a page was queued and opened on every crawl. Only link targets and structured fields are file numbers. A portal page that says the number does not exist is `not_found` and is not opened again.
- **2026-12-07.** A filing stored with no applicant was skipped on every later crawl, so the applicant could never be filled in. That filing is not done. `--recapture` opens ids that the current home list does not show.
- **2026-12-07.** Saving the page as soon as a file number is visible stored summaries with no applicant and no exhibits. The crawl waits for the spec's ready selector, and an incomplete capture is not stored.
