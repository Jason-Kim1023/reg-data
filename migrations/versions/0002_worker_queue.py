"""Worker queue: job payload, waiting status, host pace, completion record.

adr: docs/decisions/0002-worker-queue.md

Revision ID: 0002_worker_queue
Revises: 0001_baseline
Create Date: 2026-12-06
"""

from __future__ import annotations

from alembic import op

revision = "0002_worker_queue"
down_revision = "0001_baseline"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE workflow.job ADD COLUMN IF NOT EXISTS payload jsonb NOT NULL DEFAULT '{}';
        """
    )
    op.execute(
        """
        DO $$
        DECLARE cname text;
        BEGIN
          SELECT conname INTO cname
            FROM pg_constraint
           WHERE conrelid = 'workflow.job'::regclass
             AND contype = 'c'
             AND pg_get_constraintdef(oid) ILIKE '%status%';
          IF cname IS NOT NULL THEN
            EXECUTE format('ALTER TABLE workflow.job DROP CONSTRAINT %I', cname);
          END IF;
        END $$;
        """
    )
    op.execute(
        """
        ALTER TABLE workflow.job ADD CONSTRAINT job_status_check
          CHECK (status IN ('ready','claimed','succeeded','failed','dead','waiting'));
        """
    )
    op.execute(
        """
        DO $$
        DECLARE cname text;
        BEGIN
          SELECT conname INTO cname
            FROM pg_constraint
           WHERE conrelid = 'registry.access_observation'::regclass
             AND contype = 'c'
             AND pg_get_constraintdef(oid) ILIKE '%egress%';
          IF cname IS NOT NULL THEN
            EXECUTE format('ALTER TABLE registry.access_observation DROP CONSTRAINT %I', cname);
          END IF;
        END $$;
        """
    )
    op.execute(
        """
        ALTER TABLE registry.access_observation ADD CONSTRAINT access_observation_egress_check
          CHECK (egress IN ('box','webfetch','vm','browser','other'));
        """
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS workflow.host_slot (
          host text PRIMARY KEY,
          min_interval_ms int NOT NULL CHECK (min_interval_ms >= 0),
          next_allowed_at timestamptz NOT NULL DEFAULT now()
        );
        """
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS workflow.completion (
          completion_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          run_id uuid NOT NULL UNIQUE REFERENCES workflow.workflow_run,
          source_id uuid REFERENCES registry.source,
          scope_key text NOT NULL,
          records_loaded bigint NOT NULL DEFAULT 0,
          records_reported bigint,
          attachments jsonb NOT NULL DEFAULT '{}',
          coverage_report_id uuid,
          parked jsonb NOT NULL DEFAULT '[]',
          notify_hook text,
          created_at timestamptz NOT NULL DEFAULT now()
        );
        """
    )


def downgrade() -> None:
    raise NotImplementedError("worker queue objects stay in place")
