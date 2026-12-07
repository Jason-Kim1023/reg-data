"""CI check: a migration that adds a table or column names an ADR.

The ADR is a markdown file under docs/decisions/. The migration names it with
a line `adr: docs/decisions/<file>.md`. Large shared-concept changes still wait
on the human gate; this check only proves the review was written down.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

_DDL = re.compile(
    r"CREATE\s+TABLE|ADD\s+COLUMN|CREATE\s+(?:OR\s+REPLACE\s+)?VIEW|CREATE\s+MATERIALIZED\s+VIEW|schema\.sql",
    re.IGNORECASE,
)
_ADR = re.compile(r"adr:\s*(docs/decisions/[A-Za-z0-9_./-]+\.md)")


def migration_errors(root: Path) -> list[str]:
    """Return one string per migration that adds schema and does not name a real ADR."""
    versions = root / "migrations" / "versions"
    errors: list[str] = []
    if not versions.is_dir():
        return [f"missing {versions}"]
    for path in sorted(versions.glob("*.py")):
        text = path.read_text(encoding="utf-8")
        if not _DDL.search(text):
            continue
        refs = _ADR.findall(text)
        if not refs:
            errors.append(f"{path.relative_to(root)} adds a table, column, or view and does not name an adr:")
            continue
        for ref in refs:
            adr = root / ref
            if not adr.is_file():
                errors.append(f"{path.relative_to(root)} names missing ADR {ref}")
    return errors


def main() -> int:
    root = Path(__file__).resolve().parents[3]
    errors = migration_errors(root)
    if errors:
        for error in errors:
            print(error, file=sys.stderr)
        return 1
    print("migration ADR check ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
