# API investigation

## When to use it

Use this when a seed looks like an API document or a machine-readable file rather than an HTML index.

## Inputs

Seeds with `role` `api_docs` or `portal`, plus any sample file URL the orchestrator found. Basis is `inferred` until this run fetches the URL.

## Steps

1. Run `regintel source discover <target> --input seeds.json`, or `regintel fetch get <url> --source <source_key>` when the source row already exists.
2. A JSON sample may produce an inferred template `rest_paged`. A CSV may produce `tabular_file`. A zip may produce `bulk_file`. The template line in the inventory says `basis inferred`.
3. `regintel fetch browser-download <url> --source <source_key>` is the Playwright rung for one file. It runs only when `REGINTEL_LIVE_HTTP=1`. It does not open a desktop browser.
4. Portal paths that are internal table APIs stay denied by the fetch guard. Record the denial as a gap.

## Done

Each API URL is a fetch row (status, content type, sha256) or an access observation. No claim is `verified`. The artifact is not `validated`.

## Stop conditions

A CAPTCHA, a login wall, or a 403 with a challenge or WAF signature stops that URL after the automated rungs. A 401 or 403 that asks for an API key is `needs_api_key` when the variable is unset. The seed may name the environment variable in `key_env`. At fetch time the run reads that variable and sends it as the `X-Api-Key` header. Never put the key value in the seed, the URL, the artifact, or a log. `live_http_disabled` means the command prepared the run and did not fetch; set `REGINTEL_LIVE_HTTP=1` and run `regintel worker --once`, or pass the seeds again once live HTTP is on. Do not invent a client to get past the block.

## Lessons

- 2026-12-10: A model-written URL is not observed. `regintel fetch get` records the response it actually received. ADR 0011.
