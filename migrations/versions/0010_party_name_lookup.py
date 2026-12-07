"""Btree lookup for a party's normalized name.

adr: docs/decisions/0010-party-name-lookup.md

Revision ID: 0010_party_name_lookup
Revises: 0009_auction_price_total
Create Date: 2026-12-07

Finding a party by normalized name scanned every current party. The trigram
index serves resemblance, not equality. This partial btree is the equality
lookup the importer and the merge use.
"""

from __future__ import annotations

from alembic import op

revision = "0010_party_name_lookup"
down_revision = "0009_auction_price_total"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS party_name_lookup
            ON canonical.party_v (normalized_name)
         WHERE superseded_at IS NULL
        """
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS canonical.party_name_lookup")
