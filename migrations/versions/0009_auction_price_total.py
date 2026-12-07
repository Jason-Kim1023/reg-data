"""Auction prices are numeric, and a bidder fee counts once.

adr: docs/decisions/0009-auction-price-total.md

Revision ID: 0009_auction_price_total
Revises: 0008_obtained_file
Create Date: 2026-12-07

price_amount was text, so a sum concatenated or, after a cast in the client,
added the same winner fee once per range. price_for_total is the amount to
add: a bidder-scoped fee on one row of that winner, and a per-licence price
on every row.
"""

from __future__ import annotations

from alembic import op

revision = "0009_auction_price_total"
down_revision = "0008_obtained_file"
branch_labels = None
depends_on = None

_VIEW = """
CREATE OR REPLACE VIEW canonical.spectrum_auction_award AS
SELECT
  jurisdiction_code,
  auction_id,
  auction_name,
  occurred_at,
  winner_name,
  price_amount,
  price_currency,
  price_scope,
  gross_license_price,
  net_license_price,
  freq_low_hz,
  freq_high_hz,
  freq_label,
  CASE
    WHEN price_scope = 'bidder' AND bidder_row > 1 THEN NULL
    ELSE price_amount
  END AS price_for_total
FROM (
  SELECT
    ent_event.jurisdiction_code,
    COALESCE(
      ev.attrs->>'auction_id',
      substring(ev.description from 'Auction ([0-9]+)')
    ) AS auction_id,
    ev.description AS auction_name,
    ev.occurred_at,
    party.display_name AS winner_name,
    CASE
      WHEN btrim(COALESCE(auth_v.attrs->>'price_amount', auth_v.attrs->>'net_license_price', ''))
           ~ '^[0-9]+(\\.[0-9]+)?$'
      THEN btrim(COALESCE(auth_v.attrs->>'price_amount', auth_v.attrs->>'net_license_price'))::numeric
      ELSE NULL
    END AS price_amount,
    auth_v.attrs->>'price_currency' AS price_currency,
    auth_v.attrs->>'price_scope' AS price_scope,
    auth_v.attrs->>'gross_license_price' AS gross_license_price,
    auth_v.attrs->>'net_license_price' AS net_license_price,
    spectrum.freq_low_hz,
    spectrum.freq_high_hz,
    spectrum.attrs->>'label' AS freq_label,
    row_number() OVER (
      PARTITION BY ent_event.jurisdiction_code,
                   COALESCE(
                     ev.attrs->>'auction_id',
                     substring(ev.description from 'Auction ([0-9]+)')
                   ),
                   party.entity_id
      ORDER BY spectrum.freq_low_hz NULLS LAST, auth_v.version_id
    ) AS bidder_row
  FROM canonical.event_v ev
  JOIN canonical.entity ent_event
    ON ent_event.entity_id = ev.entity_id
  JOIN graph.relationship_v resulted
    ON resulted.from_entity_id = ev.entity_id
   AND resulted.rel_type = 'resulted_in'
   AND resulted.superseded_at IS NULL
  JOIN canonical.authorization_v auth_v
    ON auth_v.entity_id = resulted.to_entity_id
   AND auth_v.superseded_at IS NULL
  JOIN graph.relationship_v holds
    ON holds.to_entity_id = auth_v.entity_id
   AND holds.rel_type = 'holds'
   AND holds.superseded_at IS NULL
  JOIN canonical.party_v party
    ON party.entity_id = holds.from_entity_id
   AND party.superseded_at IS NULL
  LEFT JOIN graph.relationship_v assigned
    ON assigned.from_entity_id = auth_v.entity_id
   AND assigned.rel_type = 'assigned_spectrum'
   AND assigned.superseded_at IS NULL
  LEFT JOIN canonical.spectrum_assignment_v spectrum
    ON spectrum.entity_id = assigned.to_entity_id
   AND spectrum.superseded_at IS NULL
  WHERE ev.superseded_at IS NULL
    AND (
      ev.event_kind = 'spectrum_auction'
      OR ev.description LIKE 'Auction % results by license'
    )
) award
"""


def upgrade() -> None:
    # CREATE OR REPLACE cannot change price_amount from text to numeric.
    op.execute("DROP VIEW IF EXISTS canonical.spectrum_auction_award")
    op.execute(_VIEW)


def downgrade() -> None:
    op.execute("DROP VIEW IF EXISTS canonical.spectrum_auction_award")
    op.execute(
        """
        CREATE VIEW canonical.spectrum_auction_award AS
        SELECT
          ent_event.jurisdiction_code,
          COALESCE(
            ev.attrs->>'auction_id',
            substring(ev.description from 'Auction ([0-9]+)')
          ) AS auction_id,
          ev.description AS auction_name,
          ev.occurred_at,
          party.display_name AS winner_name,
          COALESCE(auth_v.attrs->>'price_amount', auth_v.attrs->>'net_license_price') AS price_amount,
          auth_v.attrs->>'price_currency' AS price_currency,
          auth_v.attrs->>'price_scope' AS price_scope,
          auth_v.attrs->>'gross_license_price' AS gross_license_price,
          auth_v.attrs->>'net_license_price' AS net_license_price,
          spectrum.freq_low_hz,
          spectrum.freq_high_hz,
          spectrum.attrs->>'label' AS freq_label
        FROM canonical.event_v ev
        JOIN canonical.entity ent_event
          ON ent_event.entity_id = ev.entity_id
        JOIN graph.relationship_v resulted
          ON resulted.from_entity_id = ev.entity_id
         AND resulted.rel_type = 'resulted_in'
         AND resulted.superseded_at IS NULL
        JOIN canonical.authorization_v auth_v
          ON auth_v.entity_id = resulted.to_entity_id
         AND auth_v.superseded_at IS NULL
        JOIN graph.relationship_v holds
          ON holds.to_entity_id = auth_v.entity_id
         AND holds.rel_type = 'holds'
         AND holds.superseded_at IS NULL
        JOIN canonical.party_v party
          ON party.entity_id = holds.from_entity_id
         AND party.superseded_at IS NULL
        LEFT JOIN graph.relationship_v assigned
          ON assigned.from_entity_id = auth_v.entity_id
         AND assigned.rel_type = 'assigned_spectrum'
         AND assigned.superseded_at IS NULL
        LEFT JOIN canonical.spectrum_assignment_v spectrum
          ON spectrum.entity_id = assigned.to_entity_id
         AND spectrum.superseded_at IS NULL
        WHERE ev.superseded_at IS NULL
          AND (
            ev.event_kind = 'spectrum_auction'
            OR ev.description LIKE 'Auction % results by license'
          )
        """
    )
