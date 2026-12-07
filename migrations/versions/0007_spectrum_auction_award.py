"""One query for spectrum auction awards across authorities.

adr: docs/decisions/0007-spectrum-auction-award.md

Revision ID: 0007_spectrum_auction_award
Revises: 0006_tabular_template
Create Date: 2026-12-07

The view reads current Party, Event, Authorization, and SpectrumAssignment
rows. Ofcom stores price_amount with price_scope bidder (the winner's total,
repeated on each range). Auction 105 stores gross_license_price and
net_license_price per licence and puts the auction number in the event
description. price_amount prefers the Ofcom fee, then the Auction 105 net.
"""

from __future__ import annotations

from alembic import op

revision = "0007_spectrum_auction_award"
down_revision = "0006_tabular_template"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE OR REPLACE VIEW canonical.spectrum_auction_award AS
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


def downgrade() -> None:
    op.execute("DROP VIEW IF EXISTS canonical.spectrum_auction_award")
