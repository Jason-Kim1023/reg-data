"""Run the document access ladder for one URL.

Plain GET first. A refusal falls through to the browser callable, which is a
real page view plus the page's Download control. A CAPTCHA, a login wall, or
a 403 on that browser is a hard stop. Nothing in this module evades.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from regintel.connectors.document_harvest import decide_document_access
from regintel.fetch.browser import block_reason
from regintel.fetch.http import FetchResponse


@dataclass
class HarvestResult:
    action: str  # store, gap, retry, park
    body: bytes | None
    reason: str
    notes: list[dict] = field(default_factory=list)
    retry_after: float | None = None


def _challenge(status: int, body: bytes, url: str) -> str | None:
    reason = block_reason(status, body or b"", url)
    if reason == "captcha":
        return "captcha"
    if reason == "login":
        return "login"
    return None


def harvest_one(url: str, get, browser) -> HarvestResult:
    """`get(url) -> FetchResponse`. `browser(url) -> (status, body, challenge or None)`."""
    response: FetchResponse = get(url)
    challenge = _challenge(response.status, response.body, url)
    notes = [{"mode": "get", "status": int(response.status), "challenge": challenge}]
    decision = decide_document_access(
        scripted_status=int(response.status),
        scripted_challenge=challenge,
    )
    if decision.action == "retry":
        retry_after = None
        header = (response.headers or {}).get("retry-after")
        if header is not None:
            try:
                retry_after = float(header)
            except (TypeError, ValueError):
                retry_after = None
        return HarvestResult("retry", None, decision.reason, notes, retry_after)
    if decision.action == "store":
        return HarvestResult("store", bytes(response.body), decision.reason, notes)
    if decision.action != "browser_download":
        return HarvestResult("gap", None, decision.reason, notes)

    result = browser(url)
    if isinstance(result, tuple) and len(result) == 4:
        status, body, browser_challenge, attempt_notes = result
        notes.extend(attempt_notes)
    else:
        status, body, browser_challenge = result
        notes.append({"mode": "browser", "status": int(status), "challenge": browser_challenge})
    body = bytes(body or b"")
    if browser_challenge is None:
        browser_challenge = _challenge(int(status), body, url)
    decision = decide_document_access(
        scripted_status=int(response.status),
        scripted_challenge=challenge,
        browser_status=int(status),
        browser_challenge=browser_challenge,
    )
    if decision.action == "retry":
        return HarvestResult("retry", None, decision.reason, notes)
    if decision.action == "store":
        return HarvestResult("store", body, decision.reason, notes)
    if browser_challenge in {"captcha", "login", "challenge"}:
        return HarvestResult("park", None, decision.reason, notes)
    return HarvestResult("gap", None, decision.reason, notes)
