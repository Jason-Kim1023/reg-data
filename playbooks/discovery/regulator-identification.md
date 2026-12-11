# Regulator identification

## When to use it

Use this to name the authority and the jurisdiction before any source row is treated as identified.

## Inputs

A home-page seed (`role` `home`) and the jurisdiction the orchestrator believes applies. `data_protection_regime` stays `unknown` until a fetched page supports a value.

## Steps

1. Include `jurisdiction_code`, `jurisdiction_name`, and `authority_name` in the discover input.
2. Run `regintel source discover <target> --input seeds.json`.
3. Read the inventory. The authority name on the artifact is the one supplied, and it is `observed` only when the home URL was fetched in this run.
4. Leave the regime `unknown`. Do not set it to `none`.

## Done

`registry.jurisdiction` and `registry.authority` exist for the code and name, and the home URL is either a fetch row or a gap. The artifact status is `submitted`.

## Stop conditions

If the home page is a CAPTCHA, a login wall, or a 403 with a challenge or WAF signature after headless and headed Playwright, the source becomes `blocked_needs_human`. The same rung is not tried again from the same egress. A plain 403 still tries the next rung. A person may save the page and import it later; that import is the observed copy.

## Lessons

- 2026-12-10: Setting the regime to `none` to skip a new-jurisdiction review is not allowed. `discovery_review` stays `auto` while this database is the test database. Human review of a new jurisdiction's first results is the future default, a config switch to flip later. ADR 0011.
