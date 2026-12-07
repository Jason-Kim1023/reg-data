# ADR 0007 — Spectrum auction awards stay on the shared concepts

Status: accepted (2026-12-07).

## Why

Ofcom's completed 700 MHz / 3.6-3.8 GHz award and FCC Auction 105 are the same question: who won which frequencies, for what price, in which auction. The baseline already has Party, Event, Authorization, and SpectrumAssignment, and the relationships `holds`, `assigned_spectrum`, and `resulted_in`. Auction 105 already loads through `tabular_file` (`docs/decisions/0006-tabular-template.md`).

A new shared concept would be a large ontology change and would wait for a person. The facts fit the existing concepts:

- One `Event`. Ofcom sets `event_kind = spectrum_auction` and `attrs.auction_id`. Auction 105 sets `event_kind = notice` and puts the auction number in the description (`Auction 105 results by license`).
- One `Party` per winning bidder.
- One `Authorization` (`subtype = license`). Ofcom stores `attrs.price_amount`, `attrs.price_currency`, and `attrs.price_scope`. `price_scope = bidder` means the amount is the winner's total and repeats on each range. Auction 105 stores `attrs.gross_license_price` and `attrs.net_license_price` per licence.
- One `SpectrumAssignment` per range when the file has frequencies. Auction 105's file has a county and no hertz range, so those columns are empty.
- `holds` from the party to the authorization, `assigned_spectrum` from the authorization to each range, `resulted_in` from the auction event to the authorization.

`canonical.spectrum_auction_award` is the one query. It reads current rows only. It does not copy them. `price_amount` is Ofcom's fee, or Auction 105's net price when the fee is absent.

## Alternatives

- A new concept and table `canonical.ext_auction_result_v` (auction id, amount). Rejected: that is a new shared concept. `regintel schema review` gates `change_size: large` to a person. The same review's recorded example already names this alternative.
- Leave the join in documentation only. Rejected: "spectrum auctions across countries" would not be one query.

## Overlap

`schema review` overlaps the view name with `SpectrumAssignment` because both contain "spectrum", and `freq_low_hz` already exists on `canonical.spectrum_assignment_v`. The view selects that column. It does not add a second column or a second concept.

## Jurisdiction

United Kingdom is `gdpr_like`. This feed's bidders are companies and the fees are public. The spec tags no personal-data fields. `onboard` does not pass `data_protection_regime` or `first_source` into the hard rules, so `new_jurisdiction_pii` does not fire. That gap is recorded in `playbooks/lessons-learned.md`. The regime on `registry.jurisdiction` is still `gdpr_like`, not `none`.
