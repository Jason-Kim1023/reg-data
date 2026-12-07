# Onboard a source

When to use it: someone asks to load a regulator source, for example "onboard ECFS docket 26-302".

## Inputs

The source (`fcc.ecfs:docket=26-302`, `icfs.sat`, `uls.microwave`, `ofcom.spectrum_auction:auction=700mhz-2021`) and `REGINTEL_HISTORY_MODE=full_history` for a real load. `REGINTEL_LIVE_HTTP=1` and a registered `FCC_API_DATA_GOV_KEY` for a live FCC run. `DEMO_KEY` is only for mocks.

## Steps

1. Read `AGENTS.md`, this file, the source-type playbook, and `playbooks/sources/<regulator>.md` when one exists.
2. If the source needs a new table, column, view, or concept, run `regintel schema review` first. Write the review as `docs/decisions/<name>.md` (why, alternatives, overlap). A large shared concept waits for a person. A small extension proceeds after the ADR, and the migration names that file.
3. `regintel spec validate <source>` then `regintel spec probe <source>`. `validate` checks the file. `probe` returns one fixture sample, or one live request when `REGINTEL_LIVE_HTTP=1`. A paged API is probed as its first page. A CSV bulk source is probed as its first CSV. A challenge or a 401/403 comes back as `blocked`. Do not retry it.
4. `regintel onboard <source>` enqueues and runs the flow. A parameterized source is `<source_key>:<name>=<value>`, for example `fcc.ecfs:docket=26-302`. Check: the JSON status is `completed`, or `waiting_approval` / `blocked` with a gate name.
5. Follow the source-type playbook for records, attachments, and exhibits.
6. `regintel audit attachments --scope <scope>`, then `regintel coverage --run <run_id>`, then `regintel report --run <run_id>`.
7. `regintel coverage` with no `--run` is one list of every onboarded source: records loaded against the source total, and attachments total, downloaded, extracted, OCR'd, and gaps.
8. Files or rows already fetched by an older loader go through `regintel import`. See `steps/import-existing.md`. An empty capture is a gap.
9. `regintel search "<question>"` to confirm a stored chunk comes back with a page.

## Done

`regintel report --run <run_id>` prints `"ok": true`. That is every item in `definition_of_done`, including zero suspicious attachments and a locator on every chunk. `regintel coverage` with no `--run` is the one view of every onboarded source. `search` cites a page.

## Stop conditions

A CAPTCHA, login wall, or browser 403. See `steps/access-blocks.md`. Do not invent a script. Do not ask for a status check before the report.

## Lessons

- **2026-12-06.** A file count is not done. The report and the audit are.
