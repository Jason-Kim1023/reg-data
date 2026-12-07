"""Parent record on the harvest ledger.

adr: docs/decisions/0005-harvest-parent.md

Revision ID: 0005_harvest_parent
Revises: 0004_harvest_item
Create Date: 2026-12-07

An attachment row points at the raw.source_record it was downloaded for.
The column is nullable: a gap recorded before the parent exists still has a row.
"""

from __future__ import annotations

from alembic import op

revision = "0005_harvest_parent"
down_revision = "0004_harvest_item"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE workflow.harvest_item
          ADD COLUMN parent_record_id bigint REFERENCES raw.source_record (source_record_id)
        """
    )
    op.execute(
        """
        CREATE INDEX harvest_item_parent_idx
          ON workflow.harvest_item (parent_record_id)
        """
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS workflow.harvest_item_parent_idx")
    op.execute("ALTER TABLE workflow.harvest_item DROP COLUMN IF EXISTS parent_record_id")
