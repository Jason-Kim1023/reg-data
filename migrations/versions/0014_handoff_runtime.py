"""Allow audit.agent_run.runtime = handoff.

Revision ID: 0014_handoff_runtime
Revises: 0013_browser_automation
Create Date: 2026-12-11

A live box with no grok binary and no XAI key records the question on the
existing agent_run row. This widens the runtime check. No new table or column.
adr: docs/decisions/0011-regulator-discovery.md
"""

from __future__ import annotations

from alembic import op

revision = "0014_handoff_runtime"
down_revision = "0013_browser_automation"
branch_labels = None
depends_on = None

_VALUES = "'xai_api', 'grok_cli', 'fixture', 'handoff'"
_PREVIOUS = "'xai_api', 'grok_cli', 'fixture'"


def upgrade() -> None:
    op.execute(
        """
        DO $$
        DECLARE
          cname text;
        BEGIN
          SELECT con.conname INTO cname
            FROM pg_constraint con
            JOIN pg_class rel ON rel.oid = con.conrelid
            JOIN pg_namespace nsp ON nsp.oid = rel.relnamespace
           WHERE nsp.nspname = 'audit'
             AND rel.relname = 'agent_run'
             AND con.contype = 'c'
             AND pg_get_constraintdef(con.oid) ILIKE '%runtime%';
          IF cname IS NOT NULL THEN
            EXECUTE format('ALTER TABLE audit.agent_run DROP CONSTRAINT %I', cname);
          END IF;
        END $$;
        """
    )
    op.execute(
        f"""
        ALTER TABLE audit.agent_run
          ADD CONSTRAINT agent_run_runtime_check
          CHECK (runtime IN ({_VALUES}))
        """
    )


def downgrade() -> None:
    op.execute(
        """
        UPDATE audit.agent_run
           SET runtime = 'fixture'
         WHERE runtime = 'handoff'
        """
    )
    op.execute(
        """
        ALTER TABLE audit.agent_run
          DROP CONSTRAINT IF EXISTS agent_run_runtime_check
        """
    )
    op.execute(
        f"""
        ALTER TABLE audit.agent_run
          ADD CONSTRAINT agent_run_runtime_check
          CHECK (runtime IN ({_PREVIOUS}))
        """
    )
