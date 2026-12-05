"""Secrets come from the environment. DEMO_KEY is refused outside an explicit mock run."""

from __future__ import annotations

import os

from regintel.config import Settings
from regintel.fetch.guard import EgressDenied


def ecfs_api_key(settings: Settings) -> str:
    key = os.environ.get("FCC_API_DATA_GOV_KEY", "")
    if key == "DEMO_KEY":
        if not settings.allow_demo_key:
            raise EgressDenied(
                "secret", "DEMO_KEY is only allowed when REGINTEL_ALLOW_DEMO_KEY=1 (mock smoke)"
            )
        return key
    if key:
        return key
    if settings.allow_demo_key and not settings.live_http:
        return "DEMO_KEY"
    raise EgressDenied("secret", "FCC_API_DATA_GOV_KEY is not set; it is not read from the repo")
