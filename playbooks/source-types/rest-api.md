# Paged REST API

When to use it: the source is JSON pages with a published limit. ECFS filings are also this type; the docket playbook is the one to follow when the scope is a docket.

## Inputs

The spec's base URL, page size, and the published limit. For ECFS that limit is 7.2 seconds between requests.

## Steps

1. `regintel onboard <scope>` walks the pages. Check: each page's filter echo matches the request, and a 400 or 429 is retried or waited, not ignored.
2. Checkpoint after each page. A restart continues from the cursor.
3. `regintel report --run <run_id>`.

## Done

Loaded count equals the source's reported total, or the gap explains the difference.

## Stop conditions

Honor 429 and `Retry-After`. Do not add a second API key to go faster. `DEMO_KEY` is rejected on a live run.

## Lessons

- **2026-12-05.** Unknown ECFS query parameters are silently ignored. Compare the rows to the filter before trusting a page.
