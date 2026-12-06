"""Allow a capped backfill checkpoint.

A filing cap finishes between pages. That checkpoint is `capped`, not
`completed`, so a later full onboard does not treat it as the history watermark.

Revision ID: 0003_checkpoint_capped
Revises: 0002_worker_queue
Create Date: 2026-12-06
"""

from __future__ import annotations

from alembic import op

revision = "0003_checkpoint_capped"
down_revision = "0002_worker_queue"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        DO $$
        DECLARE cname text;
        BEGIN
          SELECT conname INTO cname
            FROM pg_constraint
           WHERE conrelid = 'workflow.backfill_checkpoint'::regclass
             AND contype = 'c'
             AND pg_get_constraintdef(oid) ILIKE '%running%'
             AND pg_get_constraintdef(oid) ILIKE '%completed%';
          IF cname IS NOT NULL THEN
            EXECUTE format('ALTER TABLE workflow.backfill_checkpoint DROP CONSTRAINT %I', cname);
          END IF;
        END $$;
        """
    )
    op.execute(
        """
        ALTER TABLE workflow.backfill_checkpoint ADD CONSTRAINT backfill_checkpoint_status_check
          CHECK (status IN ('running','paused','completed','failed','capped'));
        """
    )


def downgrade() -> None:
    op.execute("ALTER TABLE workflow.backfill_checkpoint DROP CONSTRAINT IF EXISTS backfill_checkpoint_status_check")
    op.execute(
        """
        ALTER TABLE workflow.backfill_checkpoint ADD CONSTRAINT backfill_checkpoint_status_check
          CHECK (status IN ('running','paused','completed','failed'));
        """
    )
