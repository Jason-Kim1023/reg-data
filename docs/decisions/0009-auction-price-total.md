# ADR 0009 — Auction prices total once per fee

Status: accepted (2026-12-07).

## Why

`canonical.spectrum_auction_award.price_amount` was text (`attrs->>'price_amount'`). A bidder-scoped fee is the winner's total and is stored on every range. Summing the column counts that fee once per range. Ofcom's four fees would be added ten times. Auction 105 stores a price per licence, and those rows should each count.

The view keeps one row per range. `price_amount` is numeric. `price_for_total` is the amount a total should add: the bidder fee on one row of that winner (the lowest frequency), and the licence price on every row when `price_scope` is not `bidder`.

Currencies stay separate. A cross-country total is one sum per currency, not a conversion.

```sql
SELECT price_currency, SUM(price_for_total) AS total
  FROM canonical.spectrum_auction_award
 GROUP BY price_currency;
```

One auction:

```sql
SELECT jurisdiction_code, auction_id, price_currency, SUM(price_for_total) AS auction_total
  FROM canonical.spectrum_auction_award
 GROUP BY jurisdiction_code, auction_id, price_currency;
```

## Alternatives

- Cast only in the playbook query. Rejected: the column would stay text, and `SUM(price_amount)` would still double-count.
- A new amount concept. Rejected: the facts already live on Authorization. This is a column on the existing view.

## Overlap

The view name still overlaps `SpectrumAssignment` because both contain "spectrum". `price_for_total` is not a second stored amount. It is null on the repeated bidder rows.
