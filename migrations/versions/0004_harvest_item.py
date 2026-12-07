"""Download-time URL to file ledger.

adr: docs/decisions/0004-harvest-ledger.md

Revision ID: 0004_harvest_item
Revises: 0003_checkpoint_capped
Create Date: 2026-12-07

The plan called this migration 0003. 0003_checkpoint_capped already shipped
with the worker, so the ledger is 0004. A row is inserted when a URL is
known and updated only when that same URL is downloaded. Nothing matches a
loose file to a filing by content afterwards.
"""

from __future__ import annotations

from alembic import op

revision = "0004_harvest_item"
down_revision = "0003_checkpoint_capped"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE workflow.harvest_item (
          harvest_item_id    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          scope_key          text NOT NULL,
          source_url         text NOT NULL,
          filing_ref         text,
          expected_filename  text,
          status             text NOT NULL DEFAULT 'planned'
                             CHECK (status IN ('planned', 'stored', 'gap')),
          method             text CHECK (method IS NULL OR method IN ('get', 'browser')),
          raw_sha256         text REFERENCES raw.raw_object (sha256),
          document_version_id uuid REFERENCES doc.document_version (document_version_id),
          gap_reason         text,
          observed_at        timestamptz,
          created_at         timestamptz NOT NULL DEFAULT now(),
          UNIQUE (scope_key, source_url)
        );
        """
    )
    op.execute(
        """
        CREATE INDEX harvest_item_status_idx
          ON workflow.harvest_item (scope_key, status);
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS workflow.harvest_item")
