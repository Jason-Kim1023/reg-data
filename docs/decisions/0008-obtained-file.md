# A browser-saved file uses the tabular template

Status: accepted (recorded 2026-12-07 for migration `0008_obtained_file`).

## Question

A scripted GET stops on a Cloudflare challenge. A person then saves the same URL from a normal desktop browser, without answering the challenge or changing the client. How do those bytes enter the platform?

## Decision

`regintel import <target> --file <path> --source-url <original URL> --obtained-via browser_download` loads that one file through the `tabular_file` parser, mapping, and object store. It is not a new template and not an Ofcom path.

`evidence.provenance.capture` stores `url`, `sha256`, `obtained_via`, and `egress` for each row written from that file. `registry.access_observation` stores the same URL, sha256, and obtained_via, with `outcome = ok` and the network in `egress`. A second import of the same sha and natural key inserts nothing.

The earlier coverage gap for that URL is marked `superseded_at` / `superseded_by`. It is not deleted.

A scripted captcha or HTTP block sets `workflow.workflow_run.status` to `waiting` and `state` to `BLOCKED_NEEDS_HUMAN`, and leaves `gate:access_block` at `waiting_approval`. The same egress does not GET again. A different egress may.

## Why not a new loader

The spec already names the parser and the mapping. A second writer would store the same columns a different way. The missing piece was only how bytes obtained outside the process are handed to that writer, with the original URL kept.

## What this does not do

The engine does not open a desktop browser, click through a challenge, set a user agent, or reuse cookies. `fetch browser-download` remains the planned in-process Playwright step. This command only accepts a file a person already has.
