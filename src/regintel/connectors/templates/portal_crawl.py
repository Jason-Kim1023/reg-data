"""portal_crawl template: render the public UI, then download exhibits with paced GETs.

The crawler opens pages a person can open. It does not build ServiceNow table
queries, widget filters, or list.do exports, and it does not set a user agent.
A CAPTCHA, a login wall, or HTTP 403 stops the crawl. Pace comes from the spec
(ICFS: 6 requests a minute and at least 10 seconds apart).
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy.orm import Session

from regintel.config import Settings
from regintel.db import exec_, first
from regintel.fetch.browser import BrowserBlocked, PublicUiBrowser, WallClock, assert_public_ui_url
from regintel.fetch.guard import RateLimiter, VirtualClock, check_request
from regintel.fetch.http import httpx_transport, payload_byte_count
from regintel.fetch.store import ObjectStore
from regintel.runtime.platform import PlatformIds
from regintel.workflow.engine import audit


@dataclass
class PortalProfile:
    """One JavaScript portal. The parser stays in the connector."""

    source_key: str
    spec_key: str
    scope_key: str
    home_url: str
    host: str
    per_min: int
    min_delay_ms: int
    sample_cap: int
    full_cap: int | None
    application_url: Callable[[str], str]
    natural_key: Callable[[str], str]
    parse: Callable[[str, str], dict]
    select: Callable[[list[str]], tuple[list[str], dict[str, int]]]
    shell: Callable[[str], bool]
    missing: Callable[[str, dict], bool]
    service: str
    history_gap: dict
    enumeration: str
    ready_selector: str | None


def _load_plugin(spec: dict):
    import importlib

    plugin = (spec.get("fetch") or {}).get("plugin") or {}
    module_name = plugin.get("module")
    if not module_name:
        raise KeyError(f"{spec['source']['key']} fetch.plugin.module is required for a portal")
    module = importlib.import_module(module_name)
    return (
        getattr(module, plugin.get("parse") or "parse"),
        getattr(module, plugin.get("select") or "select"),
        getattr(module, plugin.get("shell") or "shell"),
        getattr(module, plugin.get("missing") or "portal_record_missing", lambda _text, _parsed: False),
    )


def profile_from_spec(spec: dict) -> PortalProfile:
    """Build the portal profile from a bound spec. The parser is the spec's plugin."""
    from urllib.parse import urlparse

    parse, select, shell, missing = _load_plugin(spec)
    parse = _parse_with_discovery(parse, spec)
    service = str((spec.get("scope") or {}).get("filter", {}).get("subsystem") or "").upper()
    base = spec["access"]["base_url"].rstrip("/")
    home = spec["fetch"].get("home") or base
    host = urlparse(home).hostname or ""
    polite = spec["fetch"]["politeness"]
    limits = spec["fetch"].get("limits") or {}
    scope_key = spec["scope"]["key"]
    enumeration = ((spec.get("fetch") or {}).get("enumeration") or {}).get("strategy") or "rendered_lists"
    record_url = spec["fetch"].get("record_url") or "{base}?id=ibfs_application_summary&number={file_number}"
    natural = spec["fetch"].get("natural_key") or "icfs:{file_number}"
    declared_gap = ((spec.get("fetch") or {}).get("enumeration") or {}).get("gap") or {}
    return PortalProfile(
        source_key=spec["source"]["key"],
        spec_key=scope_key,
        scope_key=scope_key,
        home_url=home,
        host=host,
        per_min=int(polite["max_requests_per_min"]),
        min_delay_ms=int(polite["min_delay_ms"]),
        sample_cap=int(limits.get("sample") or 20),
        full_cap=limits.get("full"),
        application_url=lambda number, template=record_url, root=base: template.format(
            base=root, file_number=number
        ),
        natural_key=lambda number, template=natural: template.format(file_number=number),
        parse=parse,
        select=lambda numbers, code=service: select(numbers, code),
        shell=shell,
        missing=missing,
        service=service,
        enumeration=enumeration,
        ready_selector=_ready_selector(spec),
        history_gap={
            "what": declared_gap.get("what") or f"{service} history the rendered public pages do not show",
            "why": declared_gap.get("why")
            or (
                f"{scope_key} uses enumeration {enumeration}. It opens public pages only. "
                "It does not craft an internal query, and file numbers it never renders stay a gap."
            ),
            "host": host,
        },
    )


def _parse_with_discovery(parse, spec: dict):
    """Pass the spec's discover block so cells and JSON fields are record ids."""
    from regintel.connectors.discover import discovery_rules

    rules = discovery_rules(spec)
    if not rules.get("pattern"):
        return parse

    def bound(text: str, url: str = "", inner=parse, discover=rules):
        return inner(text, url, discover=discover)

    return bound


def _ready_selector(spec: dict) -> str | None:
    """The spec's wait_for selector, else the first required page selector."""
    steps = ((spec.get("fetch") or {}).get("request") or {}).get("browser_steps") or []
    for step in steps:
        if isinstance(step, dict) and step.get("action") == "wait_for" and step.get("selector"):
            return str(step["selector"])
    required = ((spec.get("fetch") or {}).get("page_signature") or {}).get("required_selectors") or []
    if required:
        return str(required[0])
    return None


def icfs_profile(spec: dict) -> PortalProfile:
    """Portal profile for a bound spec."""
    return profile_from_spec(spec)


def portal_plan(profile: PortalProfile, *, limit: int | None = None) -> dict:
    """What a crawl would open. No network."""
    return {
        "ok": True,
        "dry_run": True,
        "spec": profile.spec_key,
        "home": profile.home_url,
        "pace": {"max_requests_per_min": profile.per_min, "min_delay_ms": profile.min_delay_ms},
        "crafted_queries": False,
        "enumeration": profile.enumeration,
        "limit": limit,
    }


def crawl_portal(
    session: Session,
    settings: Settings,
    platform: PlatformIds,
    store: ObjectStore,
    run_id,
    policy,
    transport,
    *,
    profile: PortalProfile,
    persist: Callable,
    limit: int | None = None,
    recapture: list[str] | None = None,
) -> dict:
    """Render the home list and each selected record. Skip records already stored."""
    from regintel.runtime.pipelines import _finish_ingest, _ingest_run, log_fetch, write_coverage

    http = transport or httpx_transport
    source_id = platform.sources[profile.source_key]
    version_id = platform.versions[profile.scope_key]
    ingest_id = _ingest_run(session, version_id, run_id)
    clock = VirtualClock() if transport is not None else WallClock()
    limiter = RateLimiter(profile.per_min, profile.min_delay_ms, clock)

    def _log(req: dict) -> None:
        url = req["url"]
        mode = "http" if "icfs-attachment" in url else "browser"
        size = req.get("byte_size")
        log_fetch(
            session,
            source_id=source_id,
            url=url,
            method=req.get("method") or "GET",
            fetch_mode=mode,
            fetched_at=datetime.now(UTC),
            http_status=int(req.get("status") or 0),
            from_cache=False,
            byte_size=None if size is None else int(size),
        )
        audit(
            session,
            "connector:portal",
            "fetch.logged",
            url,
            {"status": req.get("status"), "bytes": size, "method": req.get("method") or "GET"},
        )

    if transport is None:
        from regintel.fetch.browser import playwright_render

        ready = profile.ready_selector

        def renderer(url: str, selector=ready):
            return playwright_render(url, ready_selector=selector)

    else:

        def renderer(url: str):
            response = http(url)
            return response.status, response.body, []

    browser = PublicUiBrowser(render=renderer, limiter=limiter, log=_log)
    gaps = [dict(profile.history_gap)]
    written: list[str] = []
    skipped: list[str] = []
    blocked = None

    def _finish(shell: bool = False) -> dict:
        _finish_ingest(
            session,
            ingest_id,
            {"applications": written, "skipped": skipped, "live": True, "blocked": blocked, "shell": shell},
        )
        history = "sample" if settings.history_mode == "sample" else "full_history"
        write_coverage(
            session,
            run_id=run_id,
            source_id=source_id,
            scope_key=profile.scope_key,
            history_mode=history,
            summary={"applications": len(written), "skipped": len(skipped), "blocked": blocked, "shell": shell},
            gaps=gaps,
        )
        session.commit()
        _remember(session, run_id, written + skipped)
        return {
            "applications": written,
            "skipped": skipped,
            "live": True,
            "file_number": written[0] if written else "",
            "blocked": blocked,
            "shell": shell,
        }

    try:
        assert_public_ui_url(profile.home_url)
        check_request(policy, "GET", profile.home_url)
        home = browser.open(profile.home_url)
    except BrowserBlocked as denied:
        blocked = denied.reason
        gaps.append(_blocked_gap(profile, denied.reason))
        return _finish()

    home_text = home.body.decode("utf-8", "replace")
    if profile.shell(home_text):
        gaps.append(
            {
                "what": f"{profile.service} home was an unrendered JavaScript shell",
                "why": "The rendered page contained no file numbers for this service. No internal query was issued.",
                "host": profile.host,
            }
        )
        return _finish(shell=True)

    numbers = profile.parse(home_text, profile.home_url)["file_numbers"]
    kept, service_counts = profile.select(numbers)
    others = {service: count for service, count in service_counts.items() if service != profile.service}
    if others:
        gaps.append(
            {
                "what": f"other services on the {profile.service} home lists",
                "why": (
                    f"{profile.spec_key} stores {profile.service} filings only. Left on the page: "
                    + ", ".join(f"{service} {count}" for service, count in sorted(others.items()))
                ),
                "host": profile.host,
            }
        )
    if limit is not None:
        cap = limit
    elif settings.history_mode != "full_history":
        cap = profile.sample_cap
    else:
        cap = profile.full_cap
    try:
        queue = list(kept)
        seen = set(queue)
        forced = {number.strip() for number in (recapture or []) if number and number.strip()}
        for number in forced:
            if number not in seen:
                seen.add(number)
                queue.append(number)
        opened = 0
        while queue:
            number = queue.pop(0)
            if _not_found_recorded(session, source_id, profile.natural_key(number)):
                skipped.append(number)
                continue
            if number not in forced and _already_stored(session, source_id, profile.natural_key(number)):
                skipped.append(number)
                _expand_stored(session, source_id, profile, number, seen, queue)
                continue
            if cap is not None and opened >= cap:
                break
            opened += 1
            url = profile.application_url(number)
            assert_public_ui_url(url)
            check_request(policy, "GET", url)
            page = browser.open(url)
            text = page.body.decode("utf-8", "replace")
            parsed = profile.parse(text, url)
            parsed["file_number"] = number
            if profile.missing(text, parsed):
                _remember_not_found(
                    session,
                    store,
                    source_id,
                    ingest_id,
                    profile.natural_key(number),
                    url,
                    page.body,
                )
                gaps.append(
                    {
                        "what": f"file number not found {number}",
                        "why": "not_found",
                        "host": profile.host,
                        "retryable": False,
                    }
                )
                continue
            if not _capture_ready(parsed, text, profile.ready_selector):
                # The shell matched a file number before the summary rendered.
                # Do not store it: a stored row would be skipped forever.
                gaps.append(
                    {
                        "what": f"incomplete capture {number}",
                        "why": (
                            "The page had no applicant and no exhibits. "
                            "It is not stored, so the next crawl can open it again."
                        ),
                        "host": profile.host,
                        "retryable": True,
                    }
                )
                continue
            missing = persist(ingest_id, parsed, page.body)
            if missing:
                gaps.append(
                    {
                        "what": f"applicant name missing for {number}",
                        "why": "The rendered summary had no applicant. No placeholder name was stored.",
                        "host": profile.host,
                    }
                )
            for exhibit in _exhibit_urls(parsed.get("exhibits") or []):
                assert_public_ui_url(exhibit)
                check_request(policy, "GET", exhibit)
                limiter.acquire()
                blob = http(exhibit)
                nbytes = payload_byte_count(blob.body, blob.headers)
                _log(
                    {
                        "url": exhibit,
                        "method": "GET",
                        "status": blob.status,
                        "byte_size": nbytes,
                    }
                )
                if blob.status == 429:
                    limiter.clock.sleep(_retry_after_seconds(blob.headers))
                    blob = http(exhibit)
                    nbytes = payload_byte_count(blob.body, blob.headers)
                    _log(
                        {
                            "url": exhibit,
                            "method": "GET",
                            "status": blob.status,
                            "byte_size": nbytes,
                        }
                    )
                if blob.status == 403:
                    raise BrowserBlocked("403")
                if blob.status >= 400:
                    why = f"HTTP {blob.status}"
                    if blob.status == 429:
                        why = "HTTP 429 after honoring Retry-After"
                    gaps.append(
                        {
                            "what": f"exhibit download failed {exhibit}",
                            "why": why,
                            "host": profile.host,
                            "http_status": blob.status,
                        }
                    )
                    continue
                name = _attachment_name(blob.headers, exhibit)
                from regintel.ingest.documents import save_downloaded_body

                try:
                    saved = save_downloaded_body(
                        session,
                        settings,
                        source_id=source_id,
                        scope_key=profile.scope_key,
                        url=exhibit,
                        body=blob.body,
                        parent_record_id=parsed.get("_source_record_id"),
                        title=name,
                        doc_kind="exhibit",
                        method="get",
                        run_id=run_id,
                    )
                except Exception as exc:
                    saved = {"ok": False, "reason": f"{type(exc).__name__}: {exc}"[:300]}
                if not saved.get("ok"):
                    gaps.append(
                        {
                            "what": f"exhibit not stored {exhibit}",
                            "why": saved.get("reason") or "not_stored",
                            "host": profile.host,
                        }
                    )
            if profile.enumeration == "follow_rendered_links":
                extra, _counts = profile.select(list(parsed.get("file_numbers") or []))
                for item in extra:
                    if item not in seen:
                        seen.add(item)
                        queue.append(item)
            written.append(parsed["file_number"])
            session.commit()
    except BrowserBlocked as denied:
        blocked = denied.reason
        gaps.append(_blocked_gap(profile, denied.reason))
    return _finish()


def _retry_after_seconds(headers) -> float:
    raw = ""
    if headers:
        raw = headers.get("Retry-After") or headers.get("retry-after") or ""
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return 1.0


def _attachment_name(headers, url: str) -> str:
    disposition = ""
    if headers:
        disposition = headers.get("content-disposition") or headers.get("Content-Disposition") or ""
    marker = "filename="
    if marker in disposition.lower():
        part = disposition[disposition.lower().index(marker) + len(marker):].strip().strip('"').split(";")[0]
        if part:
            return part
    leaf = url.rsplit("/", 1)[-1].split("?")[0]
    return leaf or "attachment.bin"


def _blocked_gap(profile: PortalProfile, reason: str) -> dict:
    return {
        "what": f"{profile.service} page blocked ({reason})",
        "why": "Stopped. CAPTCHA, login, and HTTP 403 are not evaded.",
        "host": profile.host,
        "http_status": 403 if reason == "403" else None,
    }


def _selector_hit(selector: str | None, text: str) -> bool:
    """True when the captured HTML still shows the spec's ready selector."""
    if not selector:
        return False
    if selector.startswith("text="):
        needle = selector[len("text=") :].strip().strip("'\"")
        return bool(needle) and needle in text
    quoted = re.search(r"""['"]([^'"]+)['"]""", selector)
    if quoted:
        return quoted.group(1) in text
    return selector in text


def _capture_ready(parsed: dict, text: str, selector: str | None) -> bool:
    """A summary is stored once it has an applicant, an exhibit, or the ready marker.

    A page saved before that marker, with no applicant and no exhibits, is not
    stored. The next crawl opens it again.
    """
    if str(parsed.get("applicant_name") or "").strip():
        return True
    if _exhibit_urls(parsed.get("exhibits") or []):
        return True
    return _selector_hit(selector, text)


def _not_found_recorded(session: Session, source_id, natural_key: str) -> bool:
    """A portal that said this number does not exist is not opened again."""
    row = first(
        session,
        """
        SELECT source_record_id FROM raw.source_record
         WHERE source_id = :source AND natural_key = :key
           AND locator->>'outcome' = 'not_found'
         LIMIT 1
        """,
        source=source_id,
        key=natural_key,
    )
    return row is not None


def _remember_not_found(session, store, source_id, ingest_id, natural_key: str, url: str, body: bytes) -> None:
    from regintel.ingest.canonical import ensure_raw_object, insert_source_record

    digest, uri = store.put(body, "text/html")
    ensure_raw_object(session, digest, uri, len(body), "text/html")
    insert_source_record(
        session,
        source_id=source_id,
        ingest_run_id=ingest_id,
        raw_sha=digest,
        locator={"url": url, "outcome": "not_found"},
        record_type="application",
        natural_key=natural_key,
        raw=body.decode("utf-8", "replace"),
    )


def _already_stored(session: Session, source_id, natural_key: str) -> bool:
    """A raw row is done only when its filing has an applicant.

    Provenance alone is not enough. An empty capture (no applicant) has to be
    opened again. An imported row that never became a filing is not done either.
    """
    row = first(
        session,
        """
        SELECT sr.source_record_id
          FROM raw.source_record sr
         WHERE sr.source_id = :source AND sr.natural_key = :key
           AND EXISTS (
                SELECT 1
                  FROM evidence.provenance p
                  JOIN canonical.filing_v f
                    ON f.provenance_id = p.provenance_id AND f.superseded_at IS NULL
                  JOIN graph.relationship_v r
                    ON r.from_entity_id = f.entity_id
                   AND r.rel_type = 'applied_by'
                   AND r.superseded_at IS NULL
                 WHERE p.source_record_id = sr.source_record_id
           )
         LIMIT 1
        """,
        source=source_id,
        key=natural_key,
    )
    return row is not None


def _exhibit_urls(exhibits) -> list[str]:
    urls: list[str] = []
    for item in exhibits:
        if isinstance(item, str) and item:
            urls.append(item)
        elif isinstance(item, dict) and item.get("url"):
            urls.append(str(item["url"]))
    return urls


def _stored_capture(session: Session, source_id, natural_key: str) -> str | None:
    """Bytes already saved for this record. No request."""
    from regintel.fetch.store import read_storage_uri

    row = first(
        session,
        """
        SELECT ro.storage_uri
          FROM raw.source_record sr
          JOIN raw.raw_object ro ON ro.sha256 = sr.raw_sha256
         WHERE sr.source_id = :source AND sr.natural_key = :key
         ORDER BY sr.source_record_id DESC
         LIMIT 1
        """,
        source=source_id,
        key=natural_key,
    )
    if row is None:
        return None
    data = read_storage_uri(str(row["storage_uri"]))
    if not data:
        return None
    return data.decode("utf-8", "replace")


def _expand_stored(session, source_id, profile, number: str, seen: set, queue: list) -> None:
    """Follow file numbers already present in a stored capture."""
    if profile.enumeration != "follow_rendered_links":
        return
    text = _stored_capture(session, source_id, profile.natural_key(number))
    if not text:
        return
    parsed = profile.parse(text, profile.application_url(number))
    extra, _counts = profile.select(list(parsed.get("file_numbers") or []))
    for item in extra:
        if item not in seen:
            seen.add(item)
            queue.append(item)


def _remember(session: Session, run_id, keys: list[str]) -> None:
    row = first(
        session,
        "SELECT checkpoint_id, cursor FROM workflow.backfill_checkpoint WHERE run_id = :run",
        run=run_id,
    )
    if row is None:
        return
    cursor = row["cursor"]
    if isinstance(cursor, str):
        cursor = json.loads(cursor)
    cursor = dict(cursor or {})
    cursor["file_numbers"] = keys
    exec_(
        session,
        """
        UPDATE workflow.backfill_checkpoint
           SET cursor = CAST(:cursor AS jsonb), updated_at = now()
         WHERE checkpoint_id = :id
        """,
        id=row["checkpoint_id"],
        cursor=json.dumps(cursor),
    )
