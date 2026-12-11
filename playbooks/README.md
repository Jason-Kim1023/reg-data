# Playbooks

Read `AGENTS.md` first, then the playbook for the task. A playbook names the `regintel` commands, how to tell a step worked, and when to stop. Source types have a playbook. A regulator has a facts file.

| Task | Playbook |
|---|---|
| Any onboarding | `onboard-source.md` |
| Docket with filings and attachments (ECFS) | `source-types/docket-comment-system.md` |
| JavaScript filing portal (ICFS) | `source-types/filing-portal.md` |
| Bulk database (ULS) | `source-types/bulk-database.md` |
| Header-row CSV or zip | `source-types/tabular-file.md` |
| Paged JSON API | `source-types/rest-api.md` |
| Attachment download | `steps/attachment-harvest.md` |
| Already-fetched files and existing rows | `steps/import-existing.md` |
| Text, OCR, locators | `steps/extract.md` |
| Audit, coverage, completion | `steps/validation-and-done.md` |
| CAPTCHA, login, 403 | `steps/access-blocks.md` |
| Drift and repair | `steps/repair-and-drift.md` |
| FCC hosts and limits | `sources/fcc.md` |
| Ofcom hosts and the 700 MHz award | `sources/ofcom.md` |
| Dated lessons | `lessons-learned.md` |
| Unfamiliar regulator | `discovery/investigation-methodology.md` |

Commands must exist. `regintel tools --json` is the list.
