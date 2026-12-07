# Onboard a source

When to use it: someone asks to load a regulator source, for example "onboard ECFS docket 26-302".

## Inputs

The scope key (`ecfs.docket.26-302`, `icfs.sat`, `uls.microwave`) and `REGINTEL_HISTORY_MODE=full_history` for a real load. `REGINTEL_LIVE_HTTP=1` and a registered `FCC_API_DATA_GOV_KEY` for a live run. `DEMO_KEY` is only for mocks.

## Steps

1. Read `AGENTS.md`, this file, the source-type playbook, and `playbooks/sources/fcc.md` when the source is FCC.
2. `regintel onboard <scope>` enqueues and runs the flow. Check: the JSON status is `completed`, or `waiting_approval` / `blocked` with a gate name.
3. Follow the source-type playbook for records, attachments, and exhibits.
4. `regintel audit attachments --scope <scope>`, then `regintel coverage --run <run_id>`, then `regintel report --run <run_id>`.
5. `regintel search "<question>"` to confirm a stored chunk comes back with a page.

## Done

`regintel report` prints `"ok": true`. That is every item in `definition_of_done`. `audit attachments` shows zero `suspicious`. Every chunk has a locator. `search` cites a page.

## Stop conditions

A CAPTCHA, login wall, or browser 403. See `steps/access-blocks.md`. Do not invent a script. Do not ask for a status check before the report.

## Lessons

- **2026-12-06.** A file count is not done. The report and the audit are.
