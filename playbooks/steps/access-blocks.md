# Access blocks

When to use it: a fetch returns a CAPTCHA, a login wall, or HTTP 403.

## Inputs

The URL, the HTTP status, and the egress name (`box` or `vm`).

## Steps

1. Stop. Do not retry with a different client, a spoofed user agent, a borrowed cookie, or another IP.
2. The run stays `waiting` with state `BLOCKED_NEEDS_HUMAN`. `gate:access_block` is `waiting_approval`. Records already stored stay stored. The same egress does not GET the URL again. A different egress may. The run is not `failed` and not `completed`.
3. The worker records `registry.access_observation`. A browser 403 on the FCC VM path also opens `gate:fcc_access_request`.
4. `regintel status` shows the waiting gate.

## A file a browser already saved

Use this only when a person saved the file in a normal desktop browser, the browser was not asked to solve a challenge, and the client was not changed. The engine does not open that browser.

```bash
regintel import '<target>' \
  --file /path/to/the-file \
  --source-url 'https://the.original/url' \
  --obtained-via browser_download
```

`<target>` is any `tabular_file` spec (`source:name=value`). The file is parsed and mapped by that spec, then stored. Provenance `capture` and `registry.access_observation` record the original URL, the sha256, `obtained_via=browser_download`, and `REGINTEL_EGRESS`. The observation check allows `http_get`, `browser_download`, `manual`, and `http` (migration `0012`). A failed GET still records `http`. The observation outcome is `ok`. A second run with the same sha and natural keys inserts nothing. The coverage gap for that URL is marked superseded. Every waiting `BLOCKED_NEEDS_HUMAN` onboard for that scope is completed, including one recorded on an older source row. A `failed` onboard for that scope is completed too when the failure was an access block: it has `gate:access_block`, its coverage report has an access gap (`captcha`, `http_block`, `http_status`, `login`), or its state is `BLOCKED_NEEDS_HUMAN` and the source has an access observation. A failed run with another reason stays failed. `blocked_runs_closed` is that count. Re-run the same import to close a run the first import left open.

Set `REGINTEL_EGRESS` to the network the browser was on (`box` on the test box, `vm` on the production VM) before the command.

## Done

The gap has a reason, a host, and the network, or it is superseded by the imported sha. This URL is not downloaded by another client.

## Stop conditions

This page is the stop. There is no further rung. A 403 on one network says nothing about another. Record both.

## Lessons

- **2026-12-06.** `www.fcc.gov/ecfs/document` returned 403 from the Grok Bot box to GET and to Playwright. That observation is egress `box` only. The VM re-test is still a manual step.
