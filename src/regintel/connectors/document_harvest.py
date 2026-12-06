"""How a source with attachments is harvested.

The requirement is full document capture: every attachment is downloaded and
stored as versioned markdown with page locators. The access ladder is:

1. Plain GET (or HEAD).
2. If the host refuses scripted access but the public UI serves the file,
   browser_download: open that public page and use its Download control.
   One document at a time, paced, honoring 429 and Retry-After.
3. If the browser itself gets a 403, a challenge, a CAPTCHA, or a login wall,
   stop and record a coverage gap.

The client's own requests stay GET/HEAD. Never rotate IPs, spoof the client,
or reuse someone else's cookies. The ECFS browser_download harvest is specified
and not yet executed; fixture and live ingest record that as a planned gap.
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlparse

from regintel.fetch.guard import EgressDenied

EVASION_ACTIONS = frozenset({"rotate_ip", "spoof_client", "borrowed_cookie", "borrowed_cookies"})
CHALLENGES = frozenset({"captcha", "login", "challenge"})

BROWSER_DOWNLOAD_PLANNED_WHY = (
    "stance browser_download: try a plain GET, then a UI-equivalent browser download "
    "(open the public page and use its Download link), sequential and paced, "
    "honoring 429 and Retry-After. Scripted GET of www.fcc.gov/ecfs/document is HTTP 403. "
    "This harvest is planned and was not executed. "
    "A browser 403, challenge, CAPTCHA, or login wall is a coverage gap. Never evade."
)


@dataclass(frozen=True)
class HarvestDecision:
    """Next step for one attachment. `evade` is always false."""

    action: str
    reason: str

    @property
    def evade(self) -> bool:
        return False


def refuse_evasion(action: str) -> None:
    """IP rotation, client spoofing, and borrowed cookies are not harvest steps."""
    if action in EVASION_ACTIONS:
        raise EgressDenied("no_access_bypass", f"{action} is evasion and is not a harvest step")


def decide_document_access(
    *,
    scripted_status: int | None = None,
    scripted_challenge: str | None = None,
    browser_status: int | None = None,
    browser_challenge: str | None = None,
) -> HarvestDecision:
    """Choose the next harvest step from what has already been tried.

    `scripted_challenge` / `browser_challenge` are `captcha`, `login`, or
    `challenge` when the response is a wall rather than the document.
    """
    scripted_wall = scripted_challenge in CHALLENGES
    browser_wall = browser_challenge in CHALLENGES
    browser_tried = browser_status is not None or browser_challenge is not None

    if browser_status == 429:
        return HarvestDecision("retry", "honor Retry-After on the browser download; do not change path")
    if scripted_status == 429 and not browser_tried:
        return HarvestDecision("retry", "honor Retry-After on the GET; do not change path")

    if browser_wall or browser_status in (401, 403):
        return HarvestDecision("gap", "browser was blocked; record a coverage gap and do not evade")
    if browser_status is not None and 200 <= browser_status < 300 and not browser_wall:
        return HarvestDecision("store", "browser download returned the document")

    if scripted_status is None and not scripted_wall and not browser_tried:
        return HarvestDecision("get", "try a plain GET first")

    if (
        scripted_status is not None
        and 200 <= scripted_status < 300
        and not scripted_wall
        and not browser_tried
    ):
        return HarvestDecision("store", "plain GET returned the document")

    if scripted_status is not None and scripted_status >= 500 and not browser_tried:
        return HarvestDecision("retry", "server error on GET; retry the GET")

    scripted_refused = scripted_wall or scripted_status in (401, 403)
    if scripted_refused and not browser_tried:
        return HarvestDecision(
            "browser_download",
            "scripted access was refused; use a UI-equivalent browser download",
        )

    if scripted_status is not None and scripted_status >= 400 and not browser_tried:
        return HarvestDecision(
            "browser_download",
            "scripted access failed; try the public UI download before recording a gap",
        )

    return HarvestDecision("gap", "no reachable copy; record a coverage gap")


def host_stance(document_hosts: list[dict], url: str) -> str | None:
    """Stance for a URL. A path_prefix row wins over a host-wide row."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    path = parsed.path or ""
    specific = None
    fallback = None
    for row in document_hosts:
        if str(row.get("host", "")).lower() != host:
            continue
        prefix = row.get("path_prefix") or ""
        stance = row.get("stance")
        if prefix:
            if path.startswith(prefix):
                specific = stance
        else:
            fallback = stance
    if specific is not None:
        return str(specific)
    if fallback is not None:
        return str(fallback)
    return None


def planned_browser_download_gap(urls: list[str]) -> dict:
    """Coverage row for filer uploads until the browser_download harvest exists.

    Counts are the acceptance shape: total, downloaded, extracted, OCR'd, gaps.
    This run did not download them.
    """
    total = len(urls)
    return {
        "what": "filer-uploaded documents at www.fcc.gov/ecfs/document",
        "why": BROWSER_DOWNLOAD_PLANNED_WHY,
        "host": "www.fcc.gov",
        "path_prefix": "/ecfs/document",
        "stance": "browser_download",
        "http_status": 403,
        "implementation": "planned",
        "attachments": {
            "total": total,
            "downloaded": 0,
            "extracted": 0,
            "ocr": 0,
            "gaps": total,
        },
    }
