# Tabular file

When to use it: a public file whose first row is column names. CSV, or a zip that contains one CSV. The spec is the whole source. The engine has no name for the file. FCC Auction 105 is `specs/fcc/auction_results.spec.yaml`. The facts and the onboard command are in `playbooks/sources/fcc.md`.

A pipe-delimited file whose columns are positions stays on `bulk_file`. This playbook does not replace that path.

## Inputs

A spec with `fetch.template: tabular_file`. `fetch.files` is the list of URLs. One file is the usual case. Several files are stored separately and their rows are one table; each row's locator keeps that file's URL. `parameters.<name>.cases` replaces `fetch.files` for one parameter value and turns the case's other strings into `{placeholders}`. A new value with the same parser and mapping is another case. `archive: zip` and `member_pattern` pick the member. `files[].record` selects the parser record, and `mapping.by_record.<record>` when that block exists. A case dict named `aliases` rewrites column values before mapping. `files[].fixture` is the offline file. `files[].archived_copy: true` stores `provenance.capture.archived_copy` for every row of that file. `files[].layout: licence_fee_line` tells the Ofcom parser that a line which is only one £ amount is that range's licence fee. `fetch.parse.delimiter` defaults to a comma. `fetch.parse.attachment_columns` lists columns whose values are attachment URLs. Those URLs are planned on `workflow.harvest_item` with the row's `parent_record_id`. `regintel harvest run` downloads them.

`fetch.parse.parser` names a module under `connectors/parsers/` when the file is not a header row. The module's `parse(record, text, context)` returns the rows. The mapping is still the spec's. Ofcom's regulation 121 notice uses this. See `playbooks/sources/ofcom.md`.

`mapping.natural_key` is the row key. `{column}` and `{parameter}` are filled from the row and from `regintel onboard source:name=value`. A rule value in single quotes is a literal (`'granted'`). Any other rule value is a column, then a parameter, then itself. A rule that is not a field of the concept is stored on that concept's `attrs`.

`mapping.entities[].from` is `row` or `file`. A `file` entity is written once (the proceeding, the public notice). A `row` entity is written per row (the party, the license). `mapping.relationships` names concepts, and the types are the shared ones (`holds`, `assigned_spectrum`, `resulted_in`, `filed_by`, `filed_in`).

`fetch.limits.sample` caps a sample run. `fetch.limits.full: null` means a full-history run reads the whole file. `regintel onboard --limit N` wins over both. A live onboard of a scope that already completed starts a new run and loads the file again. A row whose bytes did not change is not inserted again. A row whose authorization `attrs` changed (a price, a credit) closes the old authorization version.

## Steps

1. `regintel spec validate '<source>:<params>'`. Check: `ok` is true.
2. `regintel spec probe '<source>:<params>'`. With `REGINTEL_LIVE_HTTP=0` this reads each `files[].fixture`, or `fixtures.file` when a file has none, and reports `reported_total` and `field_names`. With `REGINTEL_LIVE_HTTP=1` it GETs each file URL once. Check: `content_type` is the file, or `reason` is `unexpected_media` when the URL returns HTML. Do not POST, do not set a user agent, and do not retry a 403.
3. `REGINTEL_HISTORY_MODE=full_history regintel onboard '<source>:<params>'`. Check: `raw.source_record` has one row per file row, canonical concepts match the mapping, and attachment URLs are `planned` with a parent.
4. `regintel coverage`. Check: `records_loaded` against `records_reported` for that scope.

## Done

Every data row is a source record or the coverage report says why it is not. Attachment URLs are on the harvest ledger under their parent row. A second full onboard does not duplicate unchanged rows.

## Stop conditions

HTTP 403, a login wall, or a CAPTCHA stops the get. The run waits on `gate:access_block`. Record the gap, including `content_type`. A live `regintel spec probe` writes `registry.access_observation` for that GET. A 429 keeps `Retry-After`. An HTML body at the file URL is `unexpected_media`, not a table to parse.

When a person has already saved that file in a normal browser, load it with `regintel import '<target>' --file <path> --source-url <original URL> --obtained-via browser_download`. CSV and a spec that names `parse.parser` (including a PDF) both use this command. See `steps/access-blocks.md`.
