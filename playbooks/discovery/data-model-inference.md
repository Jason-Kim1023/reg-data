# Data model inference

## When to use it

Use this after a sample file has been fetched, to record what the file might contain. This does not write a spec and does not load rows.

## Inputs

The discover inventory for one source, and the sample stored in `raw.raw_object`.

## Steps

1. Read the template line. It is `inferred`. A hint on the seed that disagrees with the sample is an open question, not a correction of the fetch.
2. Leave field lists, pagination proof, and winner tables for a later phase. Phase 1 does not parse a CSV or PDF into records.
3. Do not write `specs/<regulator>/<source>.spec.yaml` from this step. `regintel spec validate` is the later check.
4. Do not promote the guess onto `registry.integration_version`.

## Done

The artifact payload has `template_guess.basis` = `inferred`, status `submitted`, and any observed URL backed by `raw.raw_object`.

## Stop conditions

If the sample was a challenge page or a block, there is no template from bytes. The gap stands. Do not guess a template from an unfetched lead and mark it observed.

## Lessons

- 2026-12-10: Typed fixtures can pass while the real file fails. A template guess is not a verified layout. The scratch-database gate is Phase 3, in `docs/plans/discovery-phase1-scope.md`.
