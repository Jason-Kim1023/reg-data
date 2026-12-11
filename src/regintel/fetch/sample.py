"""One sample GET for discovery. Stores bytes, or records a block and stops.

The desktop browser is not a client here. A block after GET, and after the
optional Playwright callable, is `needs_desktop_browser`.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.orm import Session

from regintel.connectors.document_harvest import observation_egress, observation_note
from regintel.db import exec_, first
from regintel.fetch.guard import EgressDenied, FetchPolicy, host_of
from regintel.fetch.http import FetchResponse, RetryableFetchError, access_block, get_ok
from regintel.fetch.store import ObjectStore
from regintel.ingest.canonical import ensure_raw_object
from regintel.runtime.ingest_shared import log_fetch

TEMPLATES = ("tabular_file", "rest_paged", "bulk_file", "custom_plugin", "html_table")
BLOCK_OUTCOMES = ("captcha", "http_block", "login_required")


@dataclass(frozen=True)
class SampleResult:
    url: str
    outcome: str
    http_status: int | None = None
    sha256: str | None = None
    media_type: str | None = None
    fetch_mode: str | None = None
    reason: str | None = None
    note: str | None = None
    needs_desktop_browser: bool = False


def infer_template(media_type: str, body: bytes, hinted: str | None) -> tuple[str | None, str | None]:
    """Return (template, disagreement). Both values are inferences, never observed facts."""
    media = (media_type or "").split(";", 1)[0].strip().lower()
    sample = body[:200].lstrip().lower()
    guessed: str | None = None
    if "json" in media or sample.startswith(b"{") or sample.startswith(b"["):
        guessed = "rest_paged"
    elif "csv" in media or "tab-separated" in media:
        guessed = "tabular_file"
    elif "zip" in media or sample.startswith(b"pk"):
        guessed = "bulk_file"
    elif "html" in media or sample.startswith(b"<"):
        guessed = "html_table"
    hint = hinted if hinted in TEMPLATES else None
    if guessed and hint and guessed != hint:
        return guessed, hint
    return guessed or hint, None


def media_type_of(headers: dict, body: bytes) -> str:
    raw = str((headers or {}).get("content-type") or (headers or {}).get("Content-Type") or "")
    media = raw.split(";", 1)[0].strip().lower()
    if media:
        return media
    head = body[:8]
    if head.startswith(b"%PDF"):
        return "application/pdf"
    if head.lstrip().startswith(b"<"):
        return "text/html"
    if head.startswith(b"PK"):
        return "application/zip"
    return "application/octet-stream"


def policy_for(source_key: str, url: str) -> FetchPolicy:
    """Allow GET of the seed host only. Portal RPCs stay denied."""
    return FetchPolicy(
        source_key=source_key,
        allowed_methods=("GET", "HEAD"),
        egress_allowlist=(host_of(url),),
        robots="unknown",
        override_approved=False,
        max_requests_per_min=30,
        min_delay_ms=0,
    )


def prior_block(session: Session, source_id, url: str, egress: str) -> dict | None:
    """A previous stop on this egress. The caller must not GET the URL again."""
    return first(
        session,
        """
        SELECT outcome, http_status FROM registry.access_observation
         WHERE source_id = :source AND url = :url AND egress = :egress
           AND outcome IN ('captcha', 'http_block', 'login_required')
         ORDER BY observed_at DESC
         LIMIT 1
        """,
        source=source_id,
        url=url,
        egress=observation_egress(egress),
    )


def _record(
    session: Session,
    *,
    source_id,
    url: str,
    egress: str,
    outcome: str,
    status: int | None,
    mode: str,
    sha: str | None = None,
    note: str | None = None,
) -> None:
    network = observation_egress(egress)
    text = observation_note(egress, mode)
    if note:
        text = f"{text}; {note}"
    exec_(
        session,
        """
        INSERT INTO registry.access_observation (
            source_id, host, url, egress, http_status, outcome, note, obtained_via, content_sha256
        ) VALUES (
            :source, :host, :url, :egress, :status, :outcome, :note, :via, :sha
        )
        """,
        source=source_id,
        host=host_of(url),
        url=url,
        egress=network,
        status=status,
        outcome=outcome,
        note=text,
        via="http" if sha else None,
        sha=sha,
    )


def _block_kind(status: int, headers: dict, body: bytes) -> str | None:
    kind = access_block(status, headers, body)
    if kind == "captcha":
        return "captcha"
    sample = body[:4000].decode("utf-8", "replace").lower()
    login = "log in" in sample or "sign in" in sample
    if status == 401 or (kind and login):
        return "login_required"
    if status == 429:
        return "rate_limited"
    if kind:
        return "http_block"
    return None


def _store(
    session: Session,
    *,
    source_id,
    url: str,
    response: FetchResponse,
    fetch_mode: str,
    store: ObjectStore,
    egress: str,
    fetched_at,
) -> SampleResult:
    media = media_type_of(response.headers, response.body)
    digest, uri = store.put(response.body, media)
    ensure_raw_object(session, digest, uri, len(response.body), media)
    log_fetch(
        session,
        source_id=source_id,
        url=url,
        method="GET",
        fetch_mode=fetch_mode,
        fetched_at=fetched_at,
        sha=digest,
        from_cache=False,
        http_status=response.status,
        byte_size=len(response.body),
        response_headers={"content-type": media},
    )
    _record(
        session,
        source_id=source_id,
        url=url,
        egress=egress,
        outcome="ok",
        status=response.status,
        mode=fetch_mode,
        sha=digest,
    )
    return SampleResult(
        url=url,
        outcome="ok",
        http_status=response.status,
        sha256=digest,
        media_type=media,
        fetch_mode=fetch_mode,
    )


def take_sample(
    session: Session,
    *,
    source_id,
    source_key: str,
    url: str,
    transport,
    store: ObjectStore,
    egress: str,
    fetched_at,
    browser=None,
) -> SampleResult:
    """GET once. On a block, try `browser` once when it was supplied, then stop."""
    prior = prior_block(session, source_id, url, egress)
    if prior is not None:
        status = int(prior["http_status"] or 0)
        hard = prior["outcome"] in {"captcha", "login_required"} or status in {401, 403}
        return SampleResult(
            url=url,
            outcome="skipped_blocked",
            http_status=status or None,
            reason="needs_desktop_browser" if hard else str(prior["outcome"]),
            note="same egress already blocked",
            needs_desktop_browser=hard,
        )
    policy = policy_for(source_key, url)
    try:
        response = get_ok(policy, url, transport, attempts=1, backoff_s=0.0)
    except EgressDenied as exc:
        _record(
            session,
            source_id=source_id,
            url=url,
            egress=egress,
            outcome="error",
            status=None,
            mode="http",
            note=exc.rule,
        )
        return SampleResult(url=url, outcome="error", reason=exc.rule, note=exc.detail)
    except RetryableFetchError as exc:
        _record(
            session,
            source_id=source_id,
            url=url,
            egress=egress,
            outcome="rate_limited",
            status=429,
            mode="http",
            note="retry-after honored by stopping",
        )
        return SampleResult(
            url=url, outcome="rate_limited", http_status=429, reason="rate_limited", note=str(exc)
        )
    kind = _block_kind(response.status, response.headers, response.body)
    if kind is None and 200 <= response.status < 300 and response.body:
        return _store(
            session,
            source_id=source_id,
            url=url,
            response=response,
            fetch_mode="http",
            store=store,
            egress=egress,
            fetched_at=fetched_at,
        )
    browser_note = "browser_unavailable"
    hard = kind in {"captcha", "login_required"} or response.status in {401, 403}
    if browser is not None and hard:
        browser_note = "playwright_attempted"
        try:
            rendered = browser(url)
        except Exception as exc:
            rendered = None
            browser_note = f"browser_unavailable; {type(exc).__name__}"
        if isinstance(rendered, FetchResponse):
            rendered_kind = _block_kind(rendered.status, rendered.headers, rendered.body)
            if rendered_kind is None and 200 <= rendered.status < 300 and rendered.body:
                return _store(
                    session,
                    source_id=source_id,
                    url=url,
                    response=rendered,
                    fetch_mode="browser",
                    store=store,
                    egress=egress,
                    fetched_at=fetched_at,
                )
            browser_note = "playwright_blocked"
            if rendered_kind:
                kind = rendered_kind
                response = rendered
            hard = kind in {"captcha", "login_required"} or rendered.status in {401, 403}
    if kind not in {"captcha", "http_block", "login_required", "rate_limited", "error"}:
        kind = "http_block" if response.status >= 400 else "error"
    reason = "needs_desktop_browser" if hard else kind
    _record(
        session,
        source_id=source_id,
        url=url,
        egress=egress,
        outcome=kind
        if kind in {"captcha", "http_block", "login_required", "rate_limited", "error"}
        else "error",
        status=response.status,
        mode="http",
        note=browser_note if hard else reason,
    )
    return SampleResult(
        url=url,
        outcome=kind,
        http_status=response.status,
        reason=reason,
        note=browser_note if hard else None,
        needs_desktop_browser=hard,
    )
