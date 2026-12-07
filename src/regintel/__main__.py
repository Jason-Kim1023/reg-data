"""`python -m regintel` — the worker launcher and the CLI.

`runtime/supervise.py` starts the worker with this module. `python -m regintel.cli`
is the same entry point.
"""

from __future__ import annotations

import sys

from regintel.cli.main import main

if __name__ == "__main__":
    sys.exit(main())
