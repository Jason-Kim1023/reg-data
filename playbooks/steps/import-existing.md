# Import already-fetched files

When to use it: the database or a directory already holds a source that was loaded before the current model. ECFS 23-320 on the bench is filings plus document text and no `harvest_item` rows. ICFS SAT captures are files on disk, and an application with an empty capture must be a gap rather than a failed run.

The command reads the spec's `import` block. It does not have a path per source in code.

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

Load ICFS pages and exhibits from the directory the old crawler wrote. Point `--raw-dir` at that directory. The spec expects `applications/<file-number>/page.html` and `applications/<file-number>/exhibits/*`. An empty or missing page is a `gap` row (`empty_capture` or `missing_capture`) and the command continues.

```bash
regintel import 'fcc.icfs:service=sat' --raw-dir /path/to/icfs-captures
```

Run either command again. Source records with the same bytes, harvest URLs, and document versions stay as they are.

## Check

`regintel coverage` with no `--run` prints every onboarded scope: records loaded, the source total, and attachments total / downloaded / extracted / OCR'd / gaps. That is the "is every source complete" query.

A gap count above zero means captures still missing. It does not mean the import crashed.
