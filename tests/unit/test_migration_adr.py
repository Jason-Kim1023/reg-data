"""Migrations that add tables or columns name an ADR that exists."""

from __future__ import annotations

from pathlib import Path

from regintel.validation.migration_adr import migration_errors

ROOT = Path(__file__).resolve().parents[2]


def test_checked_in_migrations_name_an_adr():
    assert migration_errors(ROOT) == []


def test_a_new_table_without_an_adr_fails(tmp_path: Path):
    versions = tmp_path / "migrations" / "versions"
    versions.mkdir(parents=True)
    (versions / "0009_extra.py").write_text(
        'def upgrade():\n    op.execute("CREATE TABLE canonical.bid (id int)")\n',
        encoding="utf-8",
    )
    errors = migration_errors(tmp_path)
    assert len(errors) == 1
    assert "0009_extra.py" in errors[0]


def test_a_named_adr_must_exist(tmp_path: Path):
    versions = tmp_path / "migrations" / "versions"
    versions.mkdir(parents=True)
    (versions / "0009_extra.py").write_text(
        '"""adr: docs/decisions/0009-bid.md"""\n'
        'def upgrade():\n    op.execute("ALTER TABLE canonical.filing_v ADD COLUMN bid int")\n',
        encoding="utf-8",
    )
    errors = migration_errors(tmp_path)
    assert len(errors) == 1
    assert "0009-bid.md" in errors[0]
