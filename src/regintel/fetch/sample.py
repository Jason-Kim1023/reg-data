"""One sample fetch for discovery.

The ladder is plain GET, then the Playwright callable (headless, then headed
under Xvfb when the worker supplies it). A CAPTCHA, a login wall, or a 403
with a WAF signature stops only after that last automated rung, and only that
case is `needs_desktop_browser`. The engine does not open a desktop browser.
The same rung is not tried again from the same egress. A later rung still runs.
"""

from __future__ import annotations

import inspect
import os
import socket
import ssl
from dataclasses import dataclass

from sqlalchemy.orm import Session

from regintel.connectors.document_harvest import observation_egress, observation_note
from regintel.db import exec_, first
from regintel.fetch.guard import EgressDenied, FetchPolicy, check_request, host_of
from regintel.fetch.http import FetchResponse, challenge_signal, header_values
from regintel.fetch.store import ObjectStore
from regintel.ingest.canonical import ensure_raw_object
from regintel.runtime.ingest_shared import log_fetch

TEMPLATES = ("tabular_file", "rest_paged", "bulk_file", "custom_plugin", "html_table")
ESCALATE = frozenset({"captcha", "login_required", "waf_block", "http_denied"})
DESKTOP = frozenset({"captcha", "login_required", "waf_block"})
RETRYABLE = frozenset({"rate_limited", "retryable", "empty"})
ATTEMPTS = 3
_API_KEY = (
    "api_key_missing",
    "api key",
    "apikey",
    "invalid api key",
    "missing api key",
    "no api key",
    "api_key",
)
_WAF = (
    "cloudflare",
    "cf-ray",
    "akamai",
    "incapsula",
    "datadome",
    "sucuri",
    "perimeterx",
    "attention required",
    "request blocked",
    "errors.edgesuite.net",
)
_OUTCOME = {
    "captcha": "captcha",
    "login_required": "login_required",
    "waf_block": "http_block",
    "http_denied": "http_block",
    "not_found": "error",
    "rate_limited": "rate_limited",
    "retryable": "error",
    "needs_api_key": "error",
    "network_error": "error",
    "empty": "error",
    "egress_denied": "error",
    "browser_unavailable": "error",
    "http_status": "error",
    "host_challenged": "error",
}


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
    stops_host: bool = False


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


def sniff_media(body: bytes) -> str | None:
    """Media type from the bytes when the header is missing or generic."""
    if not body:
        return None
    head = body.lstrip()[:16]
    if head.startswith(b"%PDF"):
        return "application/pdf"
    if head.startswith(b"PK"):
        return "application/zip"
    if head[:1] in (b"{", b"["):
        return "application/json"
    if body[:400].lstrip().lower().startswith(b"<"):
        return "text/html"
    first = body.splitlines()[0]
    if b"," in first:
        return "text/csv"
    return None


def media_type_of(headers: dict, body: bytes) -> str:
    raw = str((headers or {}).get("content-type") or (headers or {}).get("Content-Type") or "")
    header = raw.split(";", 1)[0].strip().lower()
    sniffed = sniff_media(body)
    generic = {"", "application/octet-stream", "binary/octet-stream", "text/plain"}
    if header in generic:
        return sniffed or header or "application/octet-stream"
    if header == "text/html" and sniffed and sniffed != "text/html":
        return sniffed
    return header


def response_from_download(url: str, status: int, data: bytes) -> FetchResponse:
    """Browser-download response. The content type comes from the bytes."""
    media = media_type_of({}, data)
    return FetchResponse(status=int(status), headers={"content-type": media}, body=data, url=url)


def policy_for(source_key: str, url: str) -> FetchPolicy:
    """Allow GET of the seed host only. Portal RPCs stay denied."""
    return FetchPolicy(
        source_key=source_key,
        allowed_methods=("GET", "HEAD"),
        egress_allowlist=(host_of(url),),
        robots="unknown",
        override_approved=False,
        max_requests_per_min=30,
        min_delay_ms=2000,
    )


def _cf_or_akamai(lowered: dict[str, str], sample: str) -> bool:
    if "cf-ray" in lowered or "cloudflare" in lowered.get("server", ""):
        return True
    if any("akamai" in key or "akamai" in value for key, value in lowered.items()):
        return True
    return any(marker in sample for marker in _WAF)


def ladder_stops(status: int, headers: dict | None, body: bytes) -> bool:
    """A WAF challenge other than a 403 does not get another rung on that host."""
    lowered = header_values(headers)
    action = lowered.get("x-amzn-waf-action", "")
    if "captcha" in action or "challenge" in action:
        return True
    finding = classify_response(status, headers, body)
    return finding in {"captcha", "waf_block"} and status != 403


def classify_response(status: int, headers: dict | None, body: bytes) -> str:
    """Name the finding. A bare 403 is not a desktop-browser block."""
    sample = body[:8000].decode("utf-8", "replace").lower()
    lowered = header_values(headers)
    if challenge_signal(headers, body):
        return "captcha"
    if status in {401, 403} and any(marker in sample for marker in _API_KEY):
        return "needs_api_key"
    login = "log in" in sample or "sign in" in sample or "login" in sample
    if status == 401 or (status == 403 and login):
        return "login_required"
    if status in {404, 410}:
        return "not_found"
    if status >= 500:
        return "retryable"
    if status == 429 and not _cf_or_akamai(lowered, sample):
        return "rate_limited"
    if status in {403, 429} and _cf_or_akamai(lowered, sample):
        return "waf_block"
    if status == 429:
        return "rate_limited"
    if status == 403:
        return "http_denied"
    if 200 <= status < 300 and body:
        return "ok"
    if 200 <= status < 300:
        return "empty"
    if status >= 400:
        return "http_status"
    return "http_status"


def prior_block(session: Session, source_id, url: str, egress: str, mode: str) -> dict | None:
    """A previous stop on this rung and egress. A later rung is not this row."""
    return first(
        session,
        """
        SELECT outcome, http_status, note FROM registry.access_observation
         WHERE source_id = :source AND url = :url AND egress = :egress
           AND outcome IN ('captcha', 'http_block', 'login_required', 'rate_limited', 'error')
           AND note LIKE :mode
         ORDER BY observed_at DESC
         LIMIT 1
        """,
        source=source_id,
        url=url,
        egress=observation_egress(egress),
        mode=f"%mode={mode};%",
    )


def _network_types() -> tuple[type[BaseException], ...]:
    kinds: tuple[type[BaseException], ...] = (
        TimeoutError,
        ConnectionError,
        socket.gaierror,
        ssl.SSLError,
    )
    try:
        import httpx
    except ImportError:
        return kinds
    return kinds + (httpx.TransportError,)


def api_key_headers(key_env: str | None) -> dict[str, str]:
    """Read the named variable at fetch time. The value is not returned in logs.

    api.data.gov accepts `api_key` in the query or `X-Api-Key`. The header is
    preferred so the secret never lands in a stored URL.
    """
    if not key_env:
        return {}
    value = os.environ.get(key_env) or ""
    if not value:
        return {}
    return {"X-Api-Key": value}


def _secrets(headers: dict[str, str]) -> tuple[str, ...]:
    return tuple(value for value in headers.values() if value)


def redact_text(text: str, headers: dict[str, str]) -> str:
    for secret in _secrets(headers):
        if secret in text:
            text = text.replace(secret, "REDACTED")
    return text


def redact_bytes(body: bytes, headers: dict[str, str]) -> bytes:
    for secret in _secrets(headers):
        raw = secret.encode("utf-8")
        if raw and raw in body:
            body = body.replace(raw, b"REDACTED")
    return body


def _accepts_headers(fn) -> bool:
    try:
        signature = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for name, param in signature.parameters.items():
        if name == "headers":
            return True
        if param.kind is inspect.Parameter.VAR_KEYWORD:
            return True
    return False


def _bind_key(fn, headers: dict[str, str]):
    """Call `fn` with the key header and strip the secret from anything it returns."""
    if not headers or fn is None or not _accepts_headers(fn):
        return fn

    def bound(url: str):
        value = fn(url, headers=headers)
        if not isinstance(value, FetchResponse):
            return value
        return FetchResponse(
            status=value.status,
            headers={key: redact_text(str(item), headers) for key, item in value.headers.items()},
            body=redact_bytes(value.body, headers),
            url=redact_text(value.url, headers),
            rung=value.rung,
            ladder=value.ladder,
        )

    return bound


def _rung_of(response) -> str | None:
    rung = getattr(response, "rung", None)
    return str(rung) if rung else None


def _with_rung(note: str, response) -> str:
    rung = _rung_of(response)
    if not rung:
        return note
    return f"{note}; rung={rung}" if note else f"rung={rung}"


def _record_prior_rungs(session, response, *, source_id, url: str, egress: str) -> None:
    """Headless and headed are separate observations. The last rung is recorded by the caller."""
    ladder = list(getattr(response, "ladder", None) or ())
    if len(ladder) < 2:
        return
    for step in ladder[:-1]:
        finding = str(step.get("finding") or "http_denied")
        outcome = _OUTCOME.get(finding, "error")
        rung = str(step.get("mode") or "browser")
        status = step.get("status")
        _record(
            session,
            source_id=source_id,
            url=url,
            egress=egress,
            outcome=outcome,
            status=int(status) if status is not None else None,
            mode="browser",
            note=f"finding={finding}; rung={rung}",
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
    obtained_via: str | None = None,
) -> None:
    network = observation_egress(egress)
    text = observation_note(egress, mode)
    if note:
        text = f"{text}; {note}"
    if obtained_via is None and sha:
        obtained_via = "browser_automation" if mode == "browser" else "http"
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
        via=obtained_via,
        sha=sha,
    )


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
    headers: dict[str, str] | None = None,
    note: str | None = None,
) -> SampleResult:
    clean_url = redact_text(url, headers or {})
    media = media_type_of(response.headers, response.body)
    digest, uri = store.put(response.body, media)
    ensure_raw_object(session, digest, uri, len(response.body), media)
    log_fetch(
        session,
        source_id=source_id,
        url=clean_url,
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
        url=clean_url,
        egress=egress,
        outcome="ok",
        status=response.status,
        mode=fetch_mode,
        sha=digest,
        note=note,
    )
    return SampleResult(
        url=clean_url,
        outcome="ok",
        http_status=response.status,
        sha256=digest,
        media_type=media,
        fetch_mode=fetch_mode,
    )


def _finish(
    session: Session,
    *,
    source_id,
    url: str,
    egress: str,
    finding: str,
    status: int | None,
    mode: str,
    key_env: str | None,
    detail: str | None = None,
    rung: str | None = None,
    headers: dict[str, str] | None = None,
    stops_host: bool = False,
) -> SampleResult:
    outcome = _OUTCOME.get(finding, "error")
    note = f"finding={finding}"
    if finding == "needs_api_key" and key_env:
        note = f"{note}; key_env={key_env}"
    if detail:
        note = f"{note}; error={detail}"
    if rung:
        note = f"{note}; rung={rung}"
    clean_url = redact_text(url, headers or {})
    desktop = finding in DESKTOP and mode == "browser"
    _record(
        session,
        source_id=source_id,
        url=clean_url,
        egress=egress,
        outcome=outcome,
        status=status,
        mode=mode,
        note=note,
    )
    return SampleResult(
        url=clean_url,
        outcome=outcome,
        http_status=status,
        reason="needs_desktop_browser" if desktop else finding,
        note=note,
        needs_desktop_browser=desktop,
        stops_host=stops_host,
    )


def _skipped(url: str, prior: dict, mode: str) -> SampleResult:
    note = str(prior.get("note") or "")
    finding = "unfetched"
    for part in note.split(";"):
        part = part.strip()
        if part.startswith("finding="):
            finding = part.split("=", 1)[1].strip() or finding
    status = int(prior["http_status"] or 0) or None
    desktop = finding in DESKTOP and mode == "browser"
    return SampleResult(
        url=url,
        outcome="skipped_blocked",
        http_status=status,
        reason="needs_desktop_browser" if desktop else finding,
        note="same egress already blocked this rung",
        needs_desktop_browser=desktop,
    )


def _call(fn, url: str) -> tuple[FetchResponse | None, BaseException | None]:
    try:
        value = fn(url)
    except _network_types() as exc:
        return None, exc
    if not isinstance(value, FetchResponse):
        return None, None
    return value, None


def _with_retry(fn, url: str) -> tuple[FetchResponse | None, BaseException | None]:
    last: FetchResponse | None = None
    for attempt in range(ATTEMPTS):
        value, exc = _call(fn, url)
        if exc is not None or value is None:
            return value, exc
        last = value
        finding = classify_response(value.status, value.headers, value.body)
        if finding not in RETRYABLE or attempt + 1 == ATTEMPTS:
            return value, None
    return last, None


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
    rung: str = "http",
    key_env: str | None = None,
) -> SampleResult:
    """GET, then the browser callable when the GET finding still needs a later rung.

    `rung="browser"` is the Playwright download itself. A prior GET block does
    not skip it. Network errors are stored and returned; they do not raise.
    """
    policy = policy_for(source_key, url)
    key_headers = api_key_headers(key_env)
    transport = _bind_key(transport, key_headers)
    browser = _bind_key(browser, key_headers)
    try:
        check_request(policy, "GET", url)
    except EgressDenied as exc:
        return _finish(
            session,
            source_id=source_id,
            url=url,
            egress=egress,
            finding="egress_denied",
            status=None,
            mode="http" if rung != "browser" else "browser",
            key_env=key_env,
            detail=exc.rule,
            headers=key_headers,
        )

    if rung == "browser":
        prior = prior_block(session, source_id, url, egress, "browser")
        if prior is not None:
            return _skipped(url, prior, "browser")
        response, exc = _with_retry(transport, url)
        if exc is not None:
            return _finish(
                session,
                source_id=source_id,
                url=url,
                egress=egress,
                finding="network_error",
                status=None,
                mode="browser",
                key_env=key_env,
                detail=type(exc).__name__,
                headers=key_headers,
            )
        if response is None:
            return _finish(
                session,
                source_id=source_id,
                url=url,
                egress=egress,
                finding="browser_unavailable",
                status=None,
                mode="browser",
                key_env=key_env,
            )
        _record_prior_rungs(
            session, response, source_id=source_id, url=redact_text(url, key_headers), egress=egress
        )
        finding = classify_response(response.status, response.headers, response.body)
        if finding == "ok":
            return _store(
                session,
                source_id=source_id,
                url=url,
                response=response,
                fetch_mode="browser",
                store=store,
                egress=egress,
                fetched_at=fetched_at,
                headers=key_headers,
                note=_with_rung("", response) or None,
            )
        return _finish(
            session,
            source_id=source_id,
            url=url,
            egress=egress,
            finding=finding,
            status=response.status,
            mode="browser",
            key_env=key_env,
            rung=_rung_of(response),
            headers=key_headers,
        )

    http_prior = prior_block(session, source_id, url, egress, "http")
    http_finding = "unfetched"
    http_status: int | None = None
    if http_prior is None:
        response, exc = _with_retry(transport, url)
        if exc is not None:
            return _finish(
                session,
                source_id=source_id,
                url=url,
                egress=egress,
                finding="network_error",
                status=None,
                mode="http",
                key_env=key_env,
                detail=type(exc).__name__,
                headers=key_headers,
            )
        if response is None:
            raise RuntimeError("transport returned no response")
        finding = classify_response(response.status, response.headers, response.body)
        if finding == "ok":
            return _store(
                session,
                source_id=source_id,
                url=url,
                response=response,
                fetch_mode="http",
                store=store,
                egress=egress,
                fetched_at=fetched_at,
                headers=key_headers,
            )
        stopped = ladder_stops(response.status, response.headers, response.body)
        recorded = _finish(
            session,
            source_id=source_id,
            url=url,
            egress=egress,
            finding=finding,
            status=response.status,
            mode="http",
            key_env=key_env,
            headers=key_headers,
            stops_host=stopped,
        )
        if stopped:
            return recorded
        http_finding = finding
        http_status = response.status
    else:
        skipped = _skipped(url, http_prior, "http")
        http_finding = skipped.reason or "unfetched"
        http_status = skipped.http_status
        if http_finding not in ESCALATE or browser is None:
            return skipped

    if http_finding in ESCALATE and browser is not None:
        browser_prior = prior_block(session, source_id, url, egress, "browser")
        if browser_prior is not None:
            return _skipped(url, browser_prior, "browser")
        try:
            rendered, exc = _with_retry(browser, url)
        except AssertionError:
            raise
        except Exception as exc:  # noqa: BLE001 — a browser failure must not refail the other seeds
            return _finish(
                session,
                source_id=source_id,
                url=url,
                egress=egress,
                finding="browser_unavailable",
                status=None,
                mode="browser",
                key_env=key_env,
                detail=type(exc).__name__,
                headers=key_headers,
            )
        if exc is not None:
            return _finish(
                session,
                source_id=source_id,
                url=url,
                egress=egress,
                finding="network_error",
                status=None,
                mode="browser",
                key_env=key_env,
                detail=type(exc).__name__,
                headers=key_headers,
            )
        if rendered is None:
            return _finish(
                session,
                source_id=source_id,
                url=url,
                egress=egress,
                finding="browser_unavailable",
                status=None,
                mode="browser",
                key_env=key_env,
            )
        _record_prior_rungs(
            session, rendered, source_id=source_id, url=redact_text(url, key_headers), egress=egress
        )
        finding = classify_response(rendered.status, rendered.headers, rendered.body)
        if finding == "ok":
            return _store(
                session,
                source_id=source_id,
                url=url,
                response=rendered,
                fetch_mode="browser",
                store=store,
                egress=egress,
                fetched_at=fetched_at,
                headers=key_headers,
                note=_with_rung("", rendered) or None,
            )
        return _finish(
            session,
            source_id=source_id,
            url=url,
            egress=egress,
            finding=finding,
            status=rendered.status,
            mode="browser",
            key_env=key_env,
            rung=_rung_of(rendered),
            headers=key_headers,
        )

    return SampleResult(
        url=redact_text(url, key_headers),
        outcome=_OUTCOME.get(http_finding, "error"),
        http_status=http_status,
        reason=http_finding,
        needs_desktop_browser=False,
    )


def record_unfetched(session: Session, *, source_id, url: str, egress: str, finding: str) -> SampleResult:
    """A coverage gap for a URL this run did not request."""
    return _finish(
        session,
        source_id=source_id,
        url=url,
        egress=egress,
        finding=finding,
        status=None,
        mode="http",
        key_env=None,
    )
