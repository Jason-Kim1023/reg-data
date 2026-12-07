# Access blocks

When to use it: a fetch returns a CAPTCHA, a login wall, or HTTP 403.

## Inputs

The URL, the HTTP status, and the egress name (`box` or `vm`).

## Steps

1. Stop. Do not retry with a different client, a spoofed user agent, a borrowed cookie, or another IP.
2. The worker records `registry.access_observation` and opens `gate:fcc_access_request` when the block is a browser 403 on the VM path.
3. `regintel status` shows the parked gate. `regintel report` fails `intermediate_human_check_ins` until a person clears it.

## Done

The gap has a reason, a host, and the network. The rest of the run may finish other work. This URL is not downloaded.

## Stop conditions

This page is the stop. There is no further rung. A 403 on one network says nothing about another. Record both.

## Lessons

- **2026-12-06.** `www.fcc.gov/ecfs/document` returned 403 from the Grok Bot box to GET and to Playwright. That observation is egress `box` only. The VM re-test is still a manual step.
