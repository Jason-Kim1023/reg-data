"""Record how an out-of-band file was obtained.

adr: docs/decisions/0008-obtained-file.md

Revision ID: 0008_obtained_file
Revises: 0007_spectrum_auction_award
Create Date: 2026-12-07

A browser-saved file uses the same parser and mapping as a GET. The file
facts (original URL, sha256, obtained_via, egress) live on the provenance
row. The access log gains the same obtained_via and sha, so an ok browser
save and a captcha GET are both observations.
"""

from __future__ import annotations

from alembic import op

revision = "0008_obtained_file"
down_revision = "0007_spectrum_auction_award"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE evidence.provenance
          ADD COLUMN IF NOT EXISTS capture jsonb NOT NULL DEFAULT '{}'::jsonb
        """
    )
    op.execute(
        """
        ALTER TABLE registry.access_observation
          ADD COLUMN IF NOT EXISTS obtained_via text
        """
    )
    op.execute(
        """
        ALTER TABLE registry.access_observation
          ADD COLUMN IF NOT EXISTS content_sha256 text
        """
    )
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


def downgrade() -> None:
    op.execute(
        "ALTER TABLE registry.access_observation DROP CONSTRAINT IF EXISTS access_observation_obtained_via_check"
    )
    op.execute("ALTER TABLE registry.access_observation DROP COLUMN IF EXISTS content_sha256")
    op.execute("ALTER TABLE registry.access_observation DROP COLUMN IF EXISTS obtained_via")
    op.execute("ALTER TABLE evidence.provenance DROP COLUMN IF EXISTS capture")
