# Engineering standard

Status: **proposal for approval.** The standing rulebook for changing this repo and onboarding sources. It applies to people and to Grok. Target structure: `ARCHITECTURE.md`. Entry point for Grok: `AGENTS.md`.

If a rule here gets in the way, change the rule in a PR. Don't work around it.

## 1. Principles

1. **One source of truth per artifact.** One copy of every schema, spec, policy, fixture and implementation. If two files must match, one of them shouldn't exist.
2. **A new source is a spec plus a playbook entry.** Never new ad-hoc code. If the spec can't express something, extend the template (§2, step 5) so the next source gets it too.
3. **A new capability is one tool, with tests.** Extend a tool, never fork it. `thing2.py`, `thing_v3` and `thing_new` are forks.
4. **Fix the system, don't patch beside it.** When the planned path is blocked or wrong, either fix the tool in the repo or record a gap with its reason. A script that works around the repo, outside the repo, is not an option, even for one run.
5. **Nothing temporary lives in the repo.** No `.bak`, `.orig`, `.diff` patches, numbered copies, scratch folders, run state or personal paths.
6. **State goes in Postgres, knowledge goes in markdown.** Not in JSON files beside a script, and not in someone's head.
7. **Grok acts only through tools.** If Grok needs something the tools can't do, that is a missing tool or playbook step. It gets added, then used.
8. **Docs are code.** A change that alters behavior updates the playbook and `AGENTS.md` in the same PR.

## 2. How to add a source

Files to touch are listed per step. Do the steps in order and stop at the first failure.

1. **Pick the source type.** Docket/comment system, filing portal, bulk database or REST API. If none fit, say so in the PR and write the new type's playbook first.
2. **Write facts.** Add the regulator's hosts, published rate limits, robots rules and observed behavior to `playbooks/sources/<regulator>.md`. Cite where each came from, and date it.
3. **Write the spec.** `specs/<regulator>/<source>.spec.yaml`. Copy the nearest existing spec and change it. Run `regintel spec validate`. Run `regintel spec probe` and attach the output to the PR.
4. **Review the schema, then map.** Run `regintel schema review` and read the current concepts and tables. A new table, column, view, or concept is allowed when an existing concept does not already cover it, a cross-source question such as "all filings by entity X" stays one query, and the name matches the ontology. Record that review as `docs/decisions/<name>.md` and, for a change you will apply, `regintel schema review --proposal <file> --record` (writes `ontology.schema_proposal` and `ontology.adr`). The migration must name the ADR (`adr: docs/decisions/<file>.md`). A large shared-concept change waits on the human gate. A small, justified source extension proceeds after the ADR. Include the migration.
5. **Fit the template.** The spec picks a template (`bulk_file`, `rest_paged`, `html_table`, `document_harvest`, `custom_plugin`, `tabular_file`). A browser portal uses `custom_plugin` and `mode: browser`. A header-row CSV or a zip of one uses `tabular_file`. A positional pipe-delimited file stays on `bulk_file`. If the template cannot do something this source needs, add it to the template with a test. Source quirks that the spec cannot express go in `connectors/parsers/<name>.py`: small, pure functions with golden-file tests.
6. **Add fixtures.** Record real responses into `samples/<source>/` (small; redact keys). They drive the CI run.
7. **Run it.** `regintel onboard <target>` on fixtures in CI, then a live run on the VM. A parameterized source is `<source_key>:<name>=<value>`. `regintel coverage` with no `--run` is the one completeness list. Bytes already on disk or already in `doc` are `regintel import`, not a second loader (`playbooks/steps/import-existing.md`).
8. **Update the knowledge.** The type playbook gets any new lesson. `playbooks/lessons-learned.md` gets a dated entry if something surprised you. Done checklist in §8 is the exit.

## 3. How to add or change a tool

1. **Search first.** Run `regintel tools --json` and grep the repo. If something close exists, extend it.
2. **Define the contract.** Pydantic input and output models. A CLI subcommand named `regintel <group> <verb>`. Document flags in `--help`.
3. **Put it where it belongs.** In the package that owns the capability (`fetch/`, `extract/`, `validation/`, …), not in a new top-level folder, and not in `runtime/`.
4. **Behavior contract.**
   - Writes an `audit.event`.
   - Has `--dry-run` if it changes data.
   - Is idempotent: running it twice gives the same state.
   - Is resumable: it checkpoints in Postgres, not in a file.
   - On a block, exits non-zero with a stable reason code. It never retries around a block.
5. **Delete what it replaces,** in the same PR. The PR description lists the removed files.
6. **Register it** in `cli/registry.py` so `regintel tools` lists it. Add a row to the tool table in `ARCHITECTURE.md` §4 and the playbook step that calls it.
7. **Test it** (§4).

Changing an existing tool: keep the old behavior behind the same command until callers move, then remove it. Don't leave both.

## 4. Tests and fixtures

| Kind | Where | Needs |
|---|---|---|
| Unit | `tests/unit/` | No DB, no network. Pure functions: parsers, scorers, locator math |
| Integration | `tests/test_*.py` | Postgres (CI service), fixtures only, `AGENT_RUNTIME=fixture` |
| Acceptance | `tests/test_acceptance.py`, `tests/test_fresh_clone.py`, `tests/acceptance/` | The fresh-clone flow (`ARCHITECTURE.md` §10) |
| Live | marked `live`, opt-in | Real network, capped, never in CI |

Rules:

- Each tool has a unit test and one integration test that checks Postgres rows, not only return values.
- Each bug gets a regression test with the real input that broke it, trimmed.
- Fixtures are real captured responses, small, with secrets removed. No invented data except in unit tests.
- Golden files are checked in, and an update shows in the diff.
- Tests are offline. Network use needs the `live` marker.
- A test for the hygiene rules (§1.5) runs in CI: no `*.bak`, `*.orig`, `*.diff`, numbered copies (`*2.py`, `*_v2*`), or byte-identical tracked config files.
- CI also runs `ruff` and the full non-live suite.

## 5. How to write a playbook

A playbook is what Grok reads before acting, so write it for a reader who has never seen this repo.

Structure, in this order, about a page:

1. **When to use it.** One sentence: which kind of source.
2. **Inputs.** What the user or spec supplies.
3. **Steps.** Numbered. Each names the exact `regintel` command, what it writes, and how to tell it worked.
4. **Done.** The checks that must pass; link `definition_of_done` in `policy/autonomy_policy.yaml`. Don't restate it.
5. **Stop conditions.** What makes you stop and record or report, and what you do next.
6. **Lessons.** Dated bullets: what went wrong, the rule that came from it, and a link to the fix.

Rules: commands must exist, and a planned one is marked **PLANNED**. No long background, link to `docs/` for that. A rule that appears in two playbooks goes into one and is linked from the other. If a step requires judgment, say what evidence settles it.

## 6. Data-quality rules (learned on docket 23-320)

These came from real failures. Each has a test or an audit behind it.

1. **Record the URL→file mapping at download time.** GET and Playwright bind the file to its URL when they save it (`workflow.harvest_item`). **Never match files to filings after the fact by content or filename alone.** On the 23-320 bench harvest (a one-time desktop-browser exception, not a harvest mode) that approach put 51 of 668 files on the wrong filings, because a neighboring document was sometimes saved instead.
2. **Hash and provenance on every file.** sha256, source URL, retrieval time, tool and network. The object store is content-addressed.
3. **Byte-identical attachments under different submissions are legitimate.** The same exhibit is filed with two submissions. Store the bytes once, link both filings. A missing second copy is not a failed download.
4. **Audit content against metadata.** After a harvest, `audit attachments` compares each file's head, tail and title with its filing's filer, date and filename. It reports `ok`, `weak` (anonymous form letters, low evidence), and `suspicious`. Zero suspicious is part of done. Weak ones are counted and reported, never silently accepted.
5. **A file count is not verification.** "668 of 668 stored" only means the rows exist.
6. **Text is required for every attachment.** Native text, then local OCR for pages without text, then vision only through the spend gate. Non-PDF files (docx, rtf, txt, doc) are converted, not skipped. Record the method per page.
7. **Every chunk carries a locator.** Page plus bounding box in PDF points (PyMuPDF page space). OCR chunks use Tesseract word boxes. Non-paged files get a whole-document locator. Citations depend on this.
8. **Never delete a misplaced or duplicate file.** Quarantine it with a reason. Retire old text versions, don't overwrite them. History is never rewritten.
9. **Totals come from the source.** "Complete" means the loaded count equals the source's reported total, or the difference is listed with reasons.
10. **Checkpoint every unit of work** (page, window, document). A crash must lose at most one unit.

## 7. Access rules

- **Order** (decided 2026-12-06): plain GET or HEAD, then Playwright on the public UI (headless, then headed under a private Xvfb), then stop. The policy's `access_ladder` is the source; this restates it only to put it in front of you.
- **No desktop, hand-driven, or computer-use download rung.** The production target is a headless Linux VM. The 23-320 desktop-browser harvest on the Grok Bot box is a one-time bench exception, documented as history only, not a harvest mode.
- **Stop on** CAPTCHA, login wall, browser-level 403 or challenge. Record a gap with the reason, the network and the time (`registry.access_observation`). The run waits on `gate:access_block`. A browser 403 on the FCC VM path also opens `gate:fcc_access_request`. A file a person already saved in a normal browser is loaded with `regintel import --file --source-url --obtained-via browser_download`, not by another client.
- **Never evade.** No IP rotation, spoofed or hidden user agent, borrowed cookies, human imitation, hidden automation, crafted portal RPC calls, or private endpoints the public UI doesn't use.
- **Published limits only.** Use the documented limit as the ceiling, no self-imposed cap below it, and don't exceed it. Honor 429 and `Retry-After`; back off on server pushback. A low limit is fixed by asking for a higher one, not by extra keys or accounts.
- **Observe per network.** A block seen from one egress says nothing about another. Record both (`box`, `vm`, and so on). Jason has scraped ECFS and ICFS with Playwright from his own network. The Akamai 403s on `www.fcc.gov/ecfs/document` were observed only from the Grok Bot box (datacenter egress), likely IP reputation. The first step on the VM is a re-test of the worker's document harvest on a few 23-320 attachment URLs, written to `registry.access_observation` for egress=`vm`.
- **Secrets never printed.** API keys come from the environment, never CLI arguments, never logs (redact `api_key=` in URLs), never committed. Browser profiles and cookies stay out of git.

## 8. Definition of done

**For data** (a source load): the `definition_of_done` block in `policy/autonomy_policy.yaml` is the checklist: records vs the source total, attachment counts (total, downloaded, extracted, OCR'd, gaps with reasons), a coverage report, one completion report, zero suspicious attachments, and a locator on every chunk. `regintel report --run <run>` evaluates it. `regintel coverage` with no `--run` prints the same counts for every onboarded source.

**For code** (a PR):

- [ ] Tests pass, new behavior has a unit and an integration test (§4)
- [ ] No duplicate: nothing else already does this, and what it replaces is deleted
- [ ] Playbook and `AGENTS.md` updated if behavior or commands changed
- [ ] The tool is registered, with docs in `ARCHITECTURE.md` §4
- [ ] Migration included if schema changed, and the baseline stays the only `schema.sql`. The migration names an ADR (`adr: docs/decisions/...`)
- [ ] No secrets, personal paths, run state or temporary files
- [ ] A real-data check where it matters: output attached to the PR

## 9. PR checklist

Copy into every PR description.

```markdown
- [ ] One purpose; the title says what and why
- [ ] Searched for an existing tool before adding code (`regintel tools --json`)
- [ ] Extended an existing tool/template rather than forking it
- [ ] Deleted everything this replaces (list files)
- [ ] No `.bak`, `.orig`, `.diff`, numbered copies, scratch dirs, run state
- [ ] Tests added and passing; fixtures are real and small
- [ ] Playbook / AGENTS.md / ARCHITECTURE tool table updated
- [ ] Access rules respected: GET → Playwright (headless, then headed under Xvfb) → stop; no desktop/hand-driven download; no evasion; limits honored
- [ ] URL→file mapping recorded at download time (if downloads are touched)
- [ ] Migration included (if schema changed)
- [ ] No secrets in code, logs or fixtures
- [ ] Data-source changes: coverage and `audit attachments` output attached
```

## 10. Anti-patterns (all from this repo)

| Anti-pattern | Real example | Instead |
|---|---|---|
| A parallel tree beside the repo | `live/` re-implemented the ECFS and ICFS connectors and the polite-fetch guard (`common.py` vs `fetch/guard.py`) | Fix the connector in the repo, and run it |
| Patching around a bug in a script | `run_live.py` shims, `main_ecfs.py` monkeypatches, `patch_live_bug4_*.diff` | Fix the bug in the repo with a regression test |
| Hand-synced copies | `pr5-src` vs `main-src`, ~2,100 differing lines | One clone, one branch per change |
| Two copies of one artifact | `design/*` byte-identical to `policy/`, `specs/`, `contracts/`, `migrations/baseline`, `tests/` (10 files); ULS samples ×3 | One copy, tag the original |
| Versioned filenames | `audit_score.py` → `audit_score2.py`, `audit_assign.py` → `audit_assign3.py`, `solo_map.tsv` → `solo_map2.tsv`, `batch1…24_urls.json` | One tool, edited in place; git has the history |
| `.bak` files | `crawl_icfs.py.bak_6perminute`, `ingest_downloads.py.bak_mtime` | Branch or commit |
| Matching after the fact | `ingest_downloads.py` scored loose files against filings → 51 misplaced attachments (23-320 bench desktop harvest, history only) | Record the link at download time in GET/Playwright (§6.1). No desktop harvest mode |
| Two implementations of one capability | `worker.try_ocr` (needs `ocrmypdf`, skipped when absent) and `ocr_db.py` (Tesseract) | One `extract/ocr.py` |
| A stub shipped as a feature | `search/qa.py`: `del question`, bound to document `FCC-24-52A1` | Real search, or don't ship the command |
| Hard-coded names | `resolution/entities.py` knows "astranis" and one FRN; the old ICFS ingest matched one applicant by regex | Generic rules driven by identifiers |
| A god module | `runtime/pipelines.py`, 2,031 lines: ULS, ECFS, ICFS, ELS, coverage | One module per template |
| Assumed interfaces in code | Grok CLI flags marked ASSUMED in `agents/runtime.py` | Verify against the installed CLI, test with a fake |
| Run state as files | `requeue5…23.json`, `browser_queue.json`, `solo_map.tsv` | Rows in Postgres |
| Lessons in chat | "Record the mapping at download time" existed only in a conversation | `playbooks/lessons-learned.md` |
| Declaring done on counts | "662 of 668" before a content check | `report` and `audit` decide done |
