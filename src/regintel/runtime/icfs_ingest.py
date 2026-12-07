"""Ingest for ULS, ECFS, and ICFS. Fixture files by default; live HTTP when configured."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy.orm import Session

from regintel.config import Settings
from regintel.connectors.icfs_page import (
    file_number_service,
    parse_icfs_page,
    received_from_file_number,
)
from regintel.connectors.parties import classify_party
from regintel.db import all_, exec_, first
from regintel.extract.persist import store_pdf
from regintel.fetch.guard import (
    EgressDenied,
    FetchPolicy,
    RateLimiter,
    RecordedWidgetCall,
    VirtualClock,
    check_request,
)
from regintel.fetch.store import ObjectStore
from regintel.ingest.canonical import (
    add_identifier,
    ensure_entity,
    ensure_raw_object,
    find_by_identifier,
    insert_provenance,
    insert_source_record_ex,
    link_relationship,
    normalize_name,
    record_by_natural_key,
    sha256_text,
    write_authorization,
    write_filing,
    write_party,
)
from regintel.resolution.entities import find_or_create_party
from regintel.runtime.ingest_shared import (
    _finish_ingest,
    _ingest_run,
    _load_json,
    _store_bytes,
    log_fetch,
    write_coverage,
)
from regintel.runtime.platform import PlatformIds
from regintel.workflow.engine import audit

EPOCH = datetime(2026, 12, 5, tzinfo=UTC)


def _record_has_applicant(session, source_record_id: int) -> bool:
    row = first(
        session,
        """
        SELECT 1
          FROM evidence.provenance p
          JOIN canonical.filing_v f
            ON f.provenance_id = p.provenance_id AND f.superseded_at IS NULL
          JOIN graph.relationship_v r
            ON r.from_entity_id = f.entity_id
           AND r.rel_type = 'applied_by'
           AND r.superseded_at IS NULL
         WHERE p.source_record_id = :id
         LIMIT 1
        """,
        id=source_record_id,
    )
    return row is not None


def ingest_icfs_live(
    session, settings, platform, spec, store, run_id, policy, transport, limit=None, recapture=None
) -> dict:
    """Render the public portal through the portal_crawl template.

    The page parser stays with the connector. Pace, service, and home URL come
    from the bound spec. A file number whose filing already has an applicant is skipped.
    """
    from regintel.connectors.templates.portal_crawl import crawl_portal, profile_from_spec

    def persist(ingest_id, parsed, raw):
        return _persist_icfs(session, platform, spec, ingest_id, parsed, raw, store=store)

    return crawl_portal(
        session,
        settings,
        platform,
        store,
        run_id,
        policy,
        transport,
        profile=profile_from_spec(spec),
        persist=persist,
        limit=limit,
        recapture=recapture,
    )


def map_icfs_capture(session, *, platform, spec, ingest_id, parsed, raw, store=None) -> dict:
    """Map one parsed application. The natural key is the file number, not the bytes."""
    file_number = str((parsed or {}).get("file_number") or "").strip()
    if not file_number:
        return {"record_id": None, "mapped": False, "skipped": False, "gap": "no_file_number"}
    service = str((spec.get("_params") or {}).get("service") or "")
    if service and file_number_service(file_number).lower() != service.lower():
        return {"record_id": None, "mapped": False, "skipped": True, "gap": None}
    source_id = platform.sources[spec["source"]["key"]]
    version_id = platform.versions[spec["scope"]["key"]]
    body = raw if isinstance(raw, (bytes, bytearray)) else str(raw).encode()
    text = body.decode("utf-8", "replace")
    media = "application/json" if text.lstrip()[:1] in {"{", "["} else "text/html"
    if store is not None:
        raw_sha = _store_bytes(session, store, body, media)
    else:
        raw_sha = sha256_text(text)
        ensure_raw_object(session, raw_sha, f"memory://{raw_sha}", len(body), media)
    natural_key = f"icfs:{file_number}"
    existing = record_by_natural_key(session, source_id, natural_key)
    mapped = existing is not None and int(existing["mapped"])
    if mapped and _record_has_applicant(session, int(existing["source_record_id"])):
        if store is not None and str(existing["storage_uri"]).startswith("memory://"):
            exec_(
                session,
                "UPDATE raw.source_record SET raw_sha256 = :sha WHERE source_record_id = :id",
                sha=raw_sha,
                id=int(existing["source_record_id"]),
            )
        _close_applicant_gaps(
            session,
            source_id=source_id,
            scope_key=str(spec["scope"]["key"]),
            file_number=file_number,
            url=str((parsed or {}).get("url") or ""),
            record_id=int(existing["source_record_id"]),
        )
        return {
            "record_id": int(existing["source_record_id"]),
            "mapped": False,
            "skipped": True,
            "gap": None,
        }
    if existing is not None:
        record_id = int(existing["source_record_id"])
        exec_(
            session,
            "UPDATE raw.source_record SET raw_sha256 = :sha WHERE source_record_id = :id",
            sha=raw_sha,
            id=record_id,
        )
    else:
        record_id, _created = insert_source_record_ex(
            session,
            source_id=source_id,
            ingest_run_id=ingest_id,
            raw_sha=raw_sha,
            locator={"url": (parsed or {}).get("url")},
            record_type="application",
            natural_key=natural_key,
            raw=file_number,
        )
    prov = insert_provenance(
        session,
        source_id=source_id,
        source_record_id=record_id,
        method="template_browser",
        source_identifier=f"icfs:{file_number}",
        integration_version_id=version_id,
    )
    filing_type = file_number.split("-")[1] if "-" in file_number else "LOA"
    received = received_from_file_number(file_number)
    filing_entity = find_by_identifier(session, "fcc.icfs_file_number", file_number)
    if filing_entity is None:
        filing_entity = ensure_entity(session, "Filing", authority_id=platform.authority_id)
    add_identifier(session, filing_entity, "fcc.icfs_file_number", file_number, prov, received)
    applicant = (parsed.get("applicant_name") or "").strip()
    write_filing(
        session,
        entity_id=filing_entity,
        filing_kind="application",
        application_action="new",
        provenance_id=prov,
        valid_from=received,
        received_at=received,
        status="pending",
        icfs={
            "file_number": file_number,
            "subsystem": file_number_service(file_number),
            "filing_type": filing_type,
            "extra": {"applicant_name": applicant or None},
        },
    )
    if not applicant:
        return {"record_id": record_id, "mapped": True, "skipped": False, "gap": "applicant_missing"}
    frn = parsed.get("frn") or ""
    party = find_or_create_party(
        session, name=applicant, frn=frn, scheme="fcc.frn", authority_id=platform.authority_id
    )
    if frn:
        add_identifier(session, party, "fcc.frn", frn, prov, received)
    kind, is_pii = classify_party(applicant)
    write_party(
        session,
        entity_id=party,
        party_kind=kind,
        display_name=applicant,
        normalized_name=normalize_name(applicant),
        provenance_id=prov,
        valid_from=received,
        is_pii=is_pii,
        attrs={"source": "fcc.icfs", "frn": frn},
    )
    link_relationship(
        session,
        rel_type="applied_by",
        from_id=filing_entity,
        to_id=party,
        provenance_id=prov,
        valid_from=received,
    )
    _close_applicant_gaps(
        session,
        source_id=source_id,
        scope_key=str(spec["scope"]["key"]),
        file_number=file_number,
        url=str((parsed or {}).get("url") or ""),
        record_id=record_id,
    )
    return {"record_id": record_id, "mapped": True, "skipped": False, "gap": None}


def _close_applicant_gaps(
    session, *, source_id, scope_key: str, file_number: str, url: str, record_id: int
) -> None:
    """A later capture that names the applicant closes the gap that said it was missing."""
    exec_(
        session,
        """
        UPDATE workflow.harvest_item
           SET status = 'stored', gap_reason = NULL, observed_at = now()
         WHERE scope_key = :scope
           AND status = 'gap'
           AND gap_reason = 'applicant_missing'
           AND (
                parent_record_id = :record
                OR source_url = :url
                OR (:number <> '' AND position(:number in source_url) > 0)
           )
        """,
        scope=scope_key,
        record=record_id,
        url=url,
        number=file_number,
    )
    reports = all_(
        session,
        """
        SELECT coverage_report_id, gaps
          FROM quality.coverage_report
         WHERE source_id = :source AND scope_key = :scope
        """,
        source=source_id,
        scope=scope_key,
    )
    stamp = datetime.now(UTC).isoformat()
    for report in reports:
        gaps = report["gaps"]
        if isinstance(gaps, str):
            gaps = json.loads(gaps)
        if not isinstance(gaps, list):
            continue
        changed = False
        for gap in gaps:
            if not isinstance(gap, dict) or gap.get("superseded_at"):
                continue
            what = str(gap.get("what") or "")
            why = str(gap.get("why") or gap.get("reason") or "").lower()
            if file_number and file_number in what and "applicant" in why:
                gap["superseded_at"] = stamp
                changed = True
        if changed:
            exec_(
                session,
                """
                UPDATE quality.coverage_report
                   SET gaps = CAST(:gaps AS jsonb)
                 WHERE coverage_report_id = :id
                """,
                id=report["coverage_report_id"],
                gaps=json.dumps(gaps),
            )


def _persist_icfs(session, platform, spec, ingest_id, parsed: dict, raw: bytes, store=None) -> str | None:
    result = map_icfs_capture(
        session, platform=platform, spec=spec, ingest_id=ingest_id, parsed=parsed, raw=raw, store=store
    )
    if result.get("record_id"):
        parsed["_source_record_id"] = result["record_id"]
    if result.get("gap") == "applicant_missing":
        return "applicant_missing"
    return None


def ingest_icfs(
    session: Session,
    settings: Settings,
    platform: PlatformIds,
    spec: dict,
    store: ObjectStore,
    run_id: UUID,
    policy: FetchPolicy,
    transport=None,
    limit=None,
    recapture=None,
) -> dict:
    if settings.live_http:
        return ingest_icfs_live(
            session,
            settings,
            platform,
            spec,
            store,
            run_id,
            policy,
            transport,
            limit=limit,
            recapture=recapture,
        )
    source_id = platform.sources[spec["source"]["key"]]
    version_id = platform.versions[spec["scope"]["key"]]
    ingest_id = _ingest_run(session, version_id, run_id)
    network_path = settings.fixtures_dir / "icfs" / "sat_loa_summary_network.json"
    network = _load_json(network_path)
    clock = VirtualClock()
    limiter = RateLimiter(policy.max_requests_per_min, policy.min_delay_ms, clock)
    page_url = network["url"]
    _cached_get(session, policy, limiter, source_id, page_url, "browser")
    links = network.get("links") or []
    link_blob = []
    for label, href in links:
        if "list.do" in href or "/api/now/table" in href:
            try:
                check_request(policy, "GET", href)
            except EgressDenied as denied:
                audit(session, "policy:no_crafted_internal_rpc", "fetch.blocked", href, {"rule": denied.rule})
            continue
        link_blob.append(f"{label} {href}")
    narrative = next(settings.fixtures_dir.glob("icfs/*Narrative*.pdf"), None)
    narrative_text = ""
    if narrative is not None:
        import pymupdf

        doc = pymupdf.open(narrative)
        try:
            narrative_text = doc[0].get_text("text")
        finally:
            doc.close()
    parsed = parse_icfs_page(page_url + "\n" + "\n".join(link_blob) + "\n" + narrative_text, page_url)
    file_number = parsed["file_number"]
    frn = parsed["frn"]
    call_sign = parsed["call_sign"]
    sys_id = parsed["sys_id"]
    applicant = parsed["applicant_name"]
    if not file_number or not applicant:
        raise RuntimeError("ICFS page did not yield a file number and applicant")
    filing_type = file_number.split("-")[1] if "-" in file_number else "LOA"
    received = received_from_file_number(file_number)
    raw_sha = _store_bytes(session, store, network_path.read_bytes(), "application/json")
    record_id, _created = insert_source_record_ex(
        session,
        source_id=source_id,
        ingest_run_id=ingest_id,
        raw_sha=raw_sha,
        locator={"url": page_url},
        record_type="application",
        natural_key=f"icfs:{file_number}",
        raw=file_number,
    )
    prov = insert_provenance(
        session,
        source_id=source_id,
        source_record_id=record_id,
        method="template_browser",
        source_identifier=f"icfs:{file_number}",
        integration_version_id=version_id,
    )
    filing_entity = find_by_identifier(session, "fcc.icfs_file_number", file_number)
    if filing_entity is None:
        filing_entity = ensure_entity(session, "Filing", authority_id=platform.authority_id)
    add_identifier(session, filing_entity, "fcc.icfs_file_number", file_number, prov, received)
    write_filing(
        session,
        entity_id=filing_entity,
        filing_kind="application",
        application_action="new",
        provenance_id=prov,
        valid_from=received,
        received_at=received,
        status="pending",
        icfs={
            "file_number": file_number,
            "subsystem": "SAT",
            "filing_type": filing_type,
            "extra": {"sys_id": sys_id},
        },
    )
    party = find_or_create_party(
        session, name=applicant, frn=frn, scheme="fcc.frn", authority_id=platform.authority_id
    )
    if frn:
        add_identifier(session, party, "fcc.frn", frn, prov, received)
    write_party(
        session,
        entity_id=party,
        party_kind="organization",
        display_name=applicant,
        normalized_name=normalize_name(applicant),
        provenance_id=prov,
        valid_from=received,
        attrs={"source": "fcc.icfs", "frn": frn},
    )
    link_relationship(
        session,
        rel_type="applied_by",
        from_id=filing_entity,
        to_id=party,
        provenance_id=prov,
        valid_from=received,
    )
    if call_sign:
        auth = find_by_identifier(session, "fcc.icfs_call_sign", call_sign)
        if auth is None:
            auth = ensure_entity(session, "Authorization", authority_id=platform.authority_id)
        add_identifier(session, auth, "fcc.icfs_call_sign", call_sign, prov, received)
        write_authorization(
            session,
            entity_id=auth,
            subtype="license",
            service="space_station",
            status="pending",
            source_status="Pending Review",
            valid_from=received,
            valid_to=None,
            provenance_id=prov,
        )
    meta = _load_json(settings.fixtures_dir / "icfs" / "attachments.meta.json")
    for filename, url in (meta.get("files") or {}).items():
        exhibit_path = settings.fixtures_dir / "icfs" / filename
        _cached_get(
            session,
            policy,
            limiter,
            source_id,
            url,
            "http",
            byte_size=exhibit_path.stat().st_size if exhibit_path.exists() else None,
        )
        store_pdf(
            session,
            store,
            source_id=source_id,
            path=exhibit_path,
            source_url=url,
            title=filename,
            doc_kind="exhibit",
        )
    _finish_ingest(session, ingest_id, {"file_number": file_number, "frn": frn, "applicant": applicant})
    write_coverage(
        session,
        run_id=run_id,
        source_id=source_id,
        scope_key=spec["scope"]["key"],
        history_mode="sample",
        summary={"applications": 1, "exhibits": 2, "file_number": file_number},
        gaps=[
            {
                "what": "SAT history the public UI does not list",
                "why": (
                    "No public bulk archive. This scope loads file numbers visible on the "
                    "rendered public home lists and their exhibit downloads. It does not crawl "
                    "Advanced Search history. The 2017 IBFS open data is stale."
                ),
                "host": "fccprod.servicenowservices.com",
            },
            {
                "what": "CSV/Excel list.do exports and /api/now/table",
                "why": "401 login, and crafted table/filter queries are blocked by no_crafted_internal_rpc",
                "host": "fccprod.servicenowservices.com",
                "http_status": 401,
            },
        ],
    )
    return {"file_number": file_number, "frn": frn, "applicant": applicant, "requests": len(limiter._sent)}


def _cached_get(
    session,
    policy: FetchPolicy,
    limiter: RateLimiter,
    source_id: UUID,
    url: str,
    mode: str,
    byte_size: int | None = None,
) -> None:
    check_request(policy, "GET", url)
    at = EPOCH + timedelta(seconds=limiter.acquire())
    log_fetch(
        session,
        source_id=source_id,
        url=url,
        method="GET",
        fetch_mode=mode,
        fetched_at=at,
        byte_size=byte_size,
    )
    audit(
        session,
        "connector:icfs",
        "fetch.logged",
        url,
        {"at": at.isoformat(), "method": "GET", "bytes": byte_size},
    )


def icfs_fetch_policy(spec: dict, recorded: tuple[RecordedWidgetCall, ...], approved: bool) -> FetchPolicy:
    politeness = spec["fetch"]["politeness"]
    # The portal itself returned 200. The 401 is only Table API / list.do, which the path
    # rules reject. Do not treat the whole host as blocked.
    return FetchPolicy(
        source_key=spec["source"]["key"],
        allowed_methods=tuple(spec["access"]["allowed_methods"]),
        egress_allowlist=tuple(spec["access"]["egress_allowlist"]),
        robots=spec["access"].get("robots") or "unknown",
        override_approved=approved,
        max_requests_per_min=min(6, int(politeness["max_requests_per_min"])),
        min_delay_ms=max(10000, int(politeness["min_delay_ms"])),
        recorded_widgets=recorded,
        blocked_hosts={},
    )


