"""Baseline: approved Phase 2/3 schema.sql (67 tables). Do not edit the DDL here.

adr: docs/decisions/0001-baseline-schema.md

Revision ID: 0001_baseline
Revises:
Create Date: 2026-12-05
"""

from __future__ import annotations

from pathlib import Path

from alembic import op

revision = "0001_baseline"
down_revision = None
branch_labels = None
depends_on = None


def _statements(sql: str) -> list[str]:
    """Split the approved script on semicolons that end a line of code.

    Line comments are stripped first. The script has no function bodies, so a
    semicolon inside a comment or a string does not occur.
    """
    statements: list[str] = []
    buf: list[str] = []
    for line in sql.splitlines():
        code = line.split("--", 1)[0]
        buf.append(code)
        if code.rstrip().endswith(";"):
            stmt = "\n".join(buf).strip().rstrip(";").strip()
            if stmt:
                statements.append(stmt)
            buf = []
    tail = "\n".join(buf).strip().rstrip(";").strip()
    if tail:
        statements.append(tail)
    return statements


def upgrade() -> None:
    path = Path(__file__).resolve().parents[1] / "baseline" / "schema.sql"
    sql = path.read_text(encoding="utf-8")
    for stmt in _statements(sql):
        op.execute(stmt)


def downgrade() -> None:
    raise NotImplementedError("the baseline DDL is not reversed in this slice")
