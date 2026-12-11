"""Record an automated browser fetch as browser_automation.

Revision ID: 0013_browser_automation
Revises: 0012_obtained_via_and_events
Create Date: 2026-12-11

Headless and headed Playwright are the engine's own fetches. browser_download
stays the value for a file a person saved in a desktop browser. This widens
the check on registry.access_observation.obtained_via. No new table or column.
"""

from __future__ import annotations

from alembic import op

revision = "0013_browser_automation"
down_revision = "0012_obtained_via_and_events"
branch_labels = None
depends_on = None

_VALUES = "'browser_automation', 'browser_download', 'http', 'http_get', 'manual'"
_PREVIOUS = "'browser_download', 'http', 'http_get', 'manual'"


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE registry.access_observation
          DROP CONSTRAINT IF EXISTS access_observation_obtained_via_check
        """
    )
    op.execute(
        f"""
        ALTER TABLE registry.access_observation
          ADD CONSTRAINT access_observation_obtained_via_check
          CHECK (
            obtained_via IS NULL
            OR obtained_via IN ({_VALUES})
          )
        """
    )


def downgrade() -> None:
    op.execute(
        """
        UPDATE registry.access_observation
           SET obtained_via = NULL
         WHERE obtained_via = 'browser_automation'
        """
    )
    op.execute(
        """
        ALTER TABLE registry.access_observation
          DROP CONSTRAINT IF EXISTS access_observation_obtained_via_check
        """
    )
    op.execute(
        f"""
        ALTER TABLE registry.access_observation
          ADD CONSTRAINT access_observation_obtained_via_check
          CHECK (
            obtained_via IS NULL
            OR obtained_via IN ({_PREVIOUS})
          )
        """
    )
