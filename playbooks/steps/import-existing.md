# Import already-fetched files

When to use it: the database or a directory already holds a source that was loaded before the current model. ECFS 23-320 on the bench is filings plus document text and no `harvest_item` rows. ICFS SAT captures are files on disk, and an application with an empty capture must be a gap rather than a failed run.

The command reads the spec's `import` block for a directory or for rows already in Postgres. A single `tabular_file` that a person already saved is `--file`, `--source-url`, and `--obtained-via browser_download`. That path does not use the `import` block. See `steps/access-blocks.md`.

## Bench

```bash
cd /path/to/reg-data
export DATABASE_URL=postgresql+psycopg://regintel:regintel@127.0.0.1:5433/regintel
alembic upgrade head
```

`alembic upgrade head` applies `0005_harvest_parent` and `0006_tabular_template` on top of `0004_harvest_item`. `0005` adds `parent_record_id` on `workflow.harvest_item`. `0006` allows the `tabular_file` template. Neither adds a table.

Link the ECFS documents that are already in Postgres. This writes `workflow.harvest_item` rows at the existing document version and does not add a second active version:

```bash
regintel import 'fcc.ecfs:docket=23-320' --from-database
```

Load ICFS from the crawler's JSON captures. Each `apps/<n>.json` is the portal URL, the raw API responses, the link list, and the exhibit map. It is not an HTML page. Files live under `files/`. A `manifest.json` (or `files` inside that manifest) may give the original URL for each file. When the capture already names the URL, the file name or the last segment of the URL is enough. The import runs the spec's parser and mapping, stores each file with `save_downloaded_body` under that URL, and commits in batches. A natural key that was already mapped is skipped. An empty capture is a gap and does not become a raw row the crawler will skip forever.

```bash
regintel import 'fcc.icfs:service=sat' --raw-dir /workspace/regintel-data/raw/icfs
```

A directory that still has `applications/<file-number>/page.html` is read too. A page that is only a wrapper around the JSON, with no applicant in the HTML, does not map the applicant. Re-import from `apps/*.json`.

Run either command again. Mapped natural keys and harvest URLs already stored are `skipped`, not `linked` a second time. A skipped record still contributes its exhibit URLs, so files that arrived after the record was mapped are stored on that re-run. A zip, an Access database, or other binary the platform cannot read is `unsupported_format`. The type is sniffed from the bytes, so a zip saved as `.pdf` is not retried. A legacy `.doc` stays `no_extractor` until LibreOffice can read it.

A `missing_url` harvest row is closed when a stored file has the same filename, or the same identifier: the tail after `__` in `SAT-...__<id>.pdf`, or a 32-character hex id in that name, matches the stored URL's last segment. The gap stays in the ledger with status `stored`. Re-run the import after the files are in the database:

```bash
regintel import 'fcc.icfs:service=sat' --from-database
```

`gaps_closed` in the result is how many of those rows changed.

The import closes its workflow run. A run left `running` holds `one_live_onboarding_per_scope` and the next crawl or onboard of that scope cannot start. `workflow_type` for the import is `ingest`, which is outside that index. Starting an import also closes any earlier `import-run:%` row for the scope that is still `running` or `waiting`. That is how a stale import run is released:

```bash
regintel import 'fcc.icfs:service=sat' --from-database
regintel import 'fcc.ecfs:docket=23-320' --from-database
```

Repair ECFS parent links and keep each document on the docket whose filing cites its URL:

```bash
regintel import 'fcc.ecfs:docket=23-320' --from-database
regintel import 'fcc.ecfs:docket=26-302' --from-database
regintel import 'fcc.ecfs:docket=26-310' --from-database
regintel import 'fcc.ecfs:docket=26-280' --from-database
regintel harvest plan --scope ecfs.docket.23-320
regintel harvest plan --scope ecfs.docket.26-302
regintel harvest plan --scope ecfs.docket.26-310
regintel harvest plan --scope ecfs.docket.26-280
regintel coverage
```

Load one tabular file a person already saved in a browser. The URL is the address of the file. `REGINTEL_EGRESS` is the network that browser was on. `0008_obtained_file` adds the provenance capture and the observation columns.

```bash
export REGINTEL_EGRESS=box
regintel import 'ofcom.spectrum_auction:auction=700mhz-2021' \
  --file /home/box/Downloads/notice-reg-121.pdf \
  --source-url 'https://www.ofcom.org.uk/siteassets/resources/documents/spectrum/spectrum-management/spectrum-awards/700-mhz-and-3.6-3.8-ghz/notices/notice-reg-121.pdf?v=326352' \
  --obtained-via browser_download
```

## Check

`regintel coverage` with no `--run` prints every onboarded scope: records loaded, the source total, and attachments total / downloaded / extracted / OCR'd / gaps. That is the "is every source complete" query.

A gap count above zero means captures still missing. It does not mean the import crashed.
