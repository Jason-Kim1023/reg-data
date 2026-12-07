"""`python -m regintel.cli` — same entry as `python -m regintel` and the `regintel` script."""

from __future__ import annotations

import sys

from regintel.cli.main import main

if __name__ == "__main__":
    sys.exit(main())
