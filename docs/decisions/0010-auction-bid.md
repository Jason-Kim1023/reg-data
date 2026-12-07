# ADR 0010 — An auction bid needs its own concept

Status: accepted. Jason approved this concept at 8:19 AM ET on 7 December 2026. The human gate is closed. This change records that approval. It does not add the table.

## Why

The results notice is already loaded. It is the licence grant: one Party, one Authorization, one SpectrumAssignment per range, one Event for the award. `canonical.spectrum_auction_award` is that query. `price_scope = bidder` counts the licence fee once.

Ofcom also publishes the bids that produced the grant.

- 700 MHz / 3.6-3.8 GHz, principal stage, CSV. One row per bidder per round. Columns include Round, Bidder, lot prices, and Financial exposure (GBP). https://www.ofcom.org.uk/siteassets/resources/documents/spectrum/spectrum-management/spectrum-awards/700-mhz-and-3.6-3.8-ghz/auction-data/principal-stage-bid-data.csv?v=191059
- Same award, assignment stage, CSV. One row per bidder option. 3.6 GHz amounts are the token `REDACTED`. https://www.ofcom.org.uk/siteassets/resources/documents/spectrum/spectrum-management/spectrum-awards/700-mhz-and-3.6-3.8-ghz/auction-data/assignment-stage-bid-data.csv?v=191058
- mmWave, principal stage and assignment stage, PDFs, with different columns from the 2021 CSVs. https://www.ofcom.org.uk/siteassets/resources/documents/consultations/category-1-10-weeks/237135-enabling-mmwave-spectrum-for-new-uses/associated-documents/oct-25-updates/mmwave-auction---principal-stage-bids-and-results.pdf?v=407419 and https://www.ofcom.org.uk/siteassets/resources/documents/consultations/category-1-10-weeks/237135-enabling-mmwave-spectrum-for-new-uses/associated-documents/oct-25-updates/mmwave-auction---assignment-stage-bids-and-results.pdf?v=407420

Those files are full history. They are not the grant.

## What does not fit

- **Authorization.** A round bid is not a licence. `price_amount` and `price_for_total` are the fee on the grant. A bid in that column would be summed with the fee.
- **Event.** One event is the award (`event_kind = spectrum_auction`). A bid is one row in one round, and the columns differ by award.
- **Filing.** A bid is not a docket submission. There is no filing number.
- **SpectrumAssignment.** A bid option is not a granted range. Assignment-stage rows that lost are not spectrum the bidder holds.

Award-specific lot columns stay in `source_columns`. The shared columns are the auction, the stage, the round, the bidder, the amount, the currency, and the band or lot when the file has one.

## Proposal

A new concept `AuctionBid`, table `canonical.auction_bid_v`. This is `change_size: large`. `regintel schema review` gates it to a person. Jason approved it at 8:19 AM ET on 7 December 2026. This ADR does not add the table. The results notices stay on the concepts in ADR 0007.

The bidder is the existing Party. The award is the existing Event, linked by `auction_id`. The bid is not an Authorization.

A published amount token `REDACTED` is a null amount with `redacted` true. A zero is a real bid. Award-specific lot columns stay in `source_columns`. The shared columns are `auction_id`, `stage`, `round`, `bidder_name`, `amount`, `currency`, `band_or_lot`, `redacted`, and `source_columns`.

FCC Public Reporting System round results use this same concept when they are loaded. `auction_id` is the auction number, `stage` is the round stage, `round` is the round, `bidder_name` is the bidder, `amount` is that round's bid, `currency` is USD, and `band_or_lot` is the license or market. The rest of the PRS columns stay in `source_columns`. The results-by-license file already loaded for Auction 105 is the grant, not those round rows.

## Alternatives

- Authorization attrs, Event attrs, or Filing. Rejected above.
- Leave the bid files unloaded. That was the onboard until this approval. The load is the next change.

## Overlap

`regintel schema review --proposal docs/decisions/0010-auction-bid.proposal.yaml` on 2026-12-07 returned gate `human`. Overlap:

- `canonical.spectrum_auction_award` shares the token `auction`.
- `canonical.spectrum_auction_award.auction_id` already exists.

That view is the grant (ADR 0007). A bid row would point at the same `auction_id`. It would not add a second grant column and it would not be a row of that view. No existing concept key shares `bid`.
