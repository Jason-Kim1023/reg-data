"""A bid in one round or stage of an auction.

adr: docs/decisions/0010-auction-bid.md

Revision ID: 0011_auction_bid
Revises: 0010_party_name_lookup
Create Date: 2026-12-07

The grant stays on Authorization. A round bid or an assignment-stage option
is AuctionBid. REDACTED is a null amount with redacted true. Zero is a real
bid. Award-specific columns stay in source_columns.
"""

from __future__ import annotations

from alembic import op

revision = "0011_auction_bid"
down_revision = "0010_party_name_lookup"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        INSERT INTO ontology.ontology_version (version, change_summary)
        VALUES ('1.0.0', 'Phase 4 slice seed')
        ON CONFLICT (version) DO NOTHING
        """
    )
    op.execute(
        """
        INSERT INTO ontology.concept (concept_key, definition, canonical_table, introduced_in)
        VALUES (
            'AuctionBid',
            'A bid in one round or stage of an auction',
            'canonical.auction_bid_v',
            '1.0.0'
        )
        ON CONFLICT (concept_key) DO NOTHING
        """
    )
    op.execute(
        """
        CREATE TABLE canonical.auction_bid_v (
          version_id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          entity_id             uuid NOT NULL REFERENCES canonical.entity,
          auction_id            text NOT NULL,
          stage                 text NOT NULL,
          round                 text,
          bidder_name           text NOT NULL,
          amount                numeric,
          currency              text,
          band_or_lot           text,
          redacted              boolean NOT NULL DEFAULT false,
          source_columns        jsonb NOT NULL DEFAULT '{}',
          attrs                 jsonb NOT NULL DEFAULT '{}',
          valid_from            timestamptz NOT NULL,
          valid_to              timestamptz,
          recorded_at           timestamptz NOT NULL DEFAULT now(),
          superseded_at         timestamptz,
          provenance_id         uuid NOT NULL REFERENCES evidence.provenance,
          EXCLUDE USING gist (
            entity_id WITH =,
            tstzrange(valid_from, valid_to) WITH &&,
            tstzrange(recorded_at, superseded_at) WITH &&
          )
        )
        """
    )
    op.execute(
        """
        CREATE INDEX auction_bid_lookup
            ON canonical.auction_bid_v (auction_id, bidder_name, stage, round)
         WHERE superseded_at IS NULL
        """
    )
    op.execute(
        """
        INSERT INTO ontology.rel_type (rel_type, from_concept, to_concept, definition, introduced_in)
        VALUES
          ('placed', 'Party', 'AuctionBid', 'A party placed a bid', '1.0.0'),
          ('bid_in', 'AuctionBid', 'Event', 'A bid was placed in an auction', '1.0.0')
        ON CONFLICT (rel_type) DO NOTHING
        """
    )


def downgrade() -> None:
    op.execute("DELETE FROM ontology.rel_type WHERE rel_type IN ('placed', 'bid_in')")
    op.execute("DROP TABLE IF EXISTS canonical.auction_bid_v")
    op.execute("DELETE FROM ontology.concept WHERE concept_key = 'AuctionBid'")
