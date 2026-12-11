# Source discovery

## When to use it

Use this to turn an authority's own index into one source row or one coverage gap per item.

## Inputs

An `index` seed for the regulator's list, and one `index_item` seed for each item on that list. The orchestrator extracts the items. The engine does not scrape a regulator-specific menu.

## Steps

1. Fetch the index with `regintel source discover <target> --input seeds.json`. `--max-sources` defaults to 25. Items past the cap are gaps with reason `past_max_sources` and are not fetched.
2. Confirm the inventory has one line per item: `observed` with status, media type, and sha256, or `gap` with a reason.
3. If the index was fetched and no `index_item` seeds were supplied, the gap reason is `index_fetched_without_items`. Add the items and run the command again with a new input.
4. A second run of the same input adds no artifact version. Resume after a crash is the same command; the worker continues from `workflow.backfill_checkpoint`.

## Done

Every index item is a source row or a gap whose reason cites a fetch or an `access_observation`. Overflow is a gap, not a silent drop.

## Stop conditions

A blocked item is `needs_desktop_browser` on that source. The run waits on `gate:access_block`. Other items that already fetched stay observed. Do not retry the blocked URL on the same egress.

## Lessons

- 2026-12-10: Completeness means every index item is accounted for, with its own reason. ADR 0011 and `docs/plans/discovery-phase1-scope.md`.
