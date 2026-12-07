"""Allow the tabular_file template on an integration version.

adr: docs/decisions/0006-tabular-template.md

Revision ID: 0006_tabular_template
Revises: 0005_harvest_parent
Create Date: 2026-12-07

A header-row file is a template, not a new concept. The check on
registry.integration_version.template gains tabular_file.
"""

from __future__ import annotations

from alembic import op

revision = "0006_tabular_template"
down_revision = "0005_harvest_parent"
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
           WHERE conrelid = 'registry.integration_version'::regclass
             AND contype = 'c'
             AND pg_get_constraintdef(oid) ILIKE '%bulk_file%';
          IF cname IS NOT NULL THEN
            EXECUTE format('ALTER TABLE registry.integration_version DROP CONSTRAINT %I', cname);
          END IF;
        END $$;
        """
    )
    op.execute(
        """
        ALTER TABLE registry.integration_version
          ADD CONSTRAINT integration_version_template_check
          CHECK (template IN (
            'bulk_file','rest_paged','html_table','document_harvest','custom_plugin','tabular_file'
          ))
        """
    )
    op.execute(
        """
        DO $$
        DECLARE cname text;
        BEGIN
          SELECT conname INTO cname
            FROM pg_constraint
           WHERE conrelid = 'evidence.provenance'::regclass
             AND contype = 'c'
             AND pg_get_constraintdef(oid) ILIKE '%template_bulk%';
          IF cname IS NOT NULL THEN
            EXECUTE format('ALTER TABLE evidence.provenance DROP CONSTRAINT %I', cname);
          END IF;
        END $$;
        """
    )
    op.execute(
        """
        ALTER TABLE evidence.provenance
          ADD CONSTRAINT provenance_extraction_method_check
          CHECK (extraction_method IN (
            'template_bulk','template_rest','template_html','template_browser','template_tabular',
            'document_parse','ocr','vision','llm_extraction','human','plugin'
          ))
        """
    )


def downgrade() -> None:
    op.execute("ALTER TABLE evidence.provenance DROP CONSTRAINT IF EXISTS provenance_extraction_method_check")
    op.execute(
        """
        ALTER TABLE evidence.provenance
          ADD CONSTRAINT provenance_extraction_method_check
          CHECK (extraction_method IN (
            'template_bulk','template_rest','template_html','template_browser',
            'document_parse','ocr','vision','llm_extraction','human','plugin'
          ))
        """
    )
    op.execute("ALTER TABLE registry.integration_version DROP CONSTRAINT IF EXISTS integration_version_template_check")
    op.execute(
        """
        ALTER TABLE registry.integration_version
          ADD CONSTRAINT integration_version_template_check
          CHECK (template IN ('bulk_file','rest_paged','html_table','document_harvest','custom_plugin'))
        """
    )
