"""portal_crawl template: render the public UI, then download exhibits with paced GETs.

The crawler opens pages a person can open. It does not build ServiceNow table
queries, widget filters, or list.do exports, and it does not set a user agent.
A CAPTCHA, a login wall, or HTTP 403 stops the crawl. Pace comes from the spec
(ICFS: 6 requests a minute and at least 10 seconds apart).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy.orm import Session

from regintel.config import Settings, repo_root
from regintel.db import exec_, first
from regintel.extract.persist import store_pdf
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
    service: str
    history_gap: dict


def profile_from_spec(spec: dict) -> PortalProfile:
    """Build the portal profile from a bound spec. Pace and service come from the spec."""
    from urllib.parse import urlparse

    from regintel.connectors.icfs_page import looks_like_js_shell, parse_icfs_page, select_file_numbers

    service = str((spec.get("scope") or {}).get("filter", {}).get("subsystem") or "").upper()
    base = spec["access"]["base_url"].rstrip("/")
    home = spec["fetch"].get("home") or base
    host = urlparse(home).hostname or ""
    polite = spec["fetch"]["politeness"]
    limits = spec["fetch"].get("limits") or {}
    scope_key = spec["scope"]["key"]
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
        application_url=lambda number, root=base: f"{root}?id=ibfs_application_summary&number={number}",
        natural_key=lambda number: f"icfs:{number}",
        parse=parse_icfs_page,
        select=lambda numbers, code=service: select_file_numbers(numbers, code),
        shell=looks_like_js_shell,
        service=service,
        history_gap={
            "what": f"{service} history the rendered home lists do not show",
            "why": (
                f"{scope_key} opens {service} file numbers on the rendered public home lists "
                "(Recent Filings, Recent Actions, Recent Public Notices) and downloads "
                "their exhibits. It does not run an Advanced Search history crawl and "
                "does not ingest other services shown beside them."
            ),
            "host": host,
        },
    )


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

        renderer = playwright_render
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
                "what": "ICFS home was an unrendered JavaScript shell",
                "why": "The rendered page contained no SAT file numbers. No ServiceNow table or widget query was issued.",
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
                "what": "non-SAT file numbers on the ICFS home lists",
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
        selected = kept if cap is None else kept[:cap]
        for number in selected:
            if _already_stored(session, source_id, profile.natural_key(number)):
                skipped.append(number)
                continue
            url = profile.application_url(number)
            assert_public_ui_url(url)
            check_request(policy, "GET", url)
            page = browser.open(url)
            text = page.body.decode("utf-8", "replace")
            parsed = profile.parse(text, url)
            parsed["file_number"] = number
            missing = persist(ingest_id, parsed, page.body)
            if missing:
                gaps.append(
                    {
                        "what": f"applicant name missing for {number}",
                        "why": "The rendered summary had no applicant. No placeholder name was stored.",
                        "host": profile.host,
                    }
                )
            for exhibit in parsed["exhibits"]:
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
                path = repo_root() / ".data" / "tmp" / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(blob.body)
                try:
                    store_pdf(
                        session,
                        store,
                        source_id=source_id,
                        path=path,
                        source_url=exhibit,
                        title=name,
                        doc_kind="exhibit",
                        scope_key=profile.scope_key,
                        run_id=run_id,
                    )
                except Exception as exc:
                    gaps.append(
                        {
                            "what": f"exhibit not stored {exhibit}",
                            "why": f"{type(exc).__name__}: {exc}"[:300],
                            "host": profile.host,
                        }
                    )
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
        "what": f"ICFS page blocked ({reason})",
        "why": "Stopped. CAPTCHA, login, and HTTP 403 are not evaded.",
        "host": profile.host,
        "http_status": 403 if reason == "403" else None,
    }


def _already_stored(session: Session, source_id, natural_key: str) -> bool:
    row = first(
        session,
        """
        SELECT source_record_id FROM raw.source_record
         WHERE source_id = :source AND natural_key = :key
         LIMIT 1
        """,
        source=source_id,
        key=natural_key,
    )
    return row is not None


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
