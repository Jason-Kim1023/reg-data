"""Allow the import obtained_via values, and merge duplicate auction events.

Revision ID: 0012_obtained_via_and_events
Revises: 0011_auction_bid
Create Date: 2026-12-09

`regintel import --obtained-via` accepts http_get, browser_download, and
manual. Failed observations still store http. The check from 0008 allowed
only browser_download and http, so a successful http_get or manual import
could not be recorded. Existing rows stay valid.

A second load of the same auction opened a new event when the first row had
no natural key. This upgrade keeps the oldest event for each source, kind,
and auction, and moves relationships onto it. Events with no auction token
are left alone.
"""

from __future__ import annotations

from alembic import op

revision = "0012_obtained_via_and_events"
down_revision = "0011_auction_bid"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE registry.access_observation
          DROP CONSTRAINT IF EXISTS access_observation_obtained_via_check
        """
    )
    op.execute(
        """
        ALTER TABLE registry.access_observation
          ADD CONSTRAINT access_observation_obtained_via_check
          CHECK (
            obtained_via IS NULL
            OR obtained_via IN ('browser_download', 'http', 'http_get', 'manual')
          )
        """
    )
    from sqlalchemy.orm import Session

    from regintel.ingest.events import merge_duplicate_events

    merge_duplicate_events(Session(bind=op.get_bind()))


def downgrade() -> None:
    op.execute(
        """
        ALTER TABLE registry.access_observation
          DROP CONSTRAINT IF EXISTS access_observation_obtained_via_check
        """
    )
    op.execute(
        """
        ALTER TABLE registry.access_observation
          ADD CONSTRAINT access_observation_obtained_via_check
          CHECK (obtained_via IS NULL OR obtained_via IN ('browser_download', 'http'))
        """
    )
