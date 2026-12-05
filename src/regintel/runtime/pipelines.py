"""Fixture ingest for the three active sources. Live HTTP is not used here."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy.orm import Session

from regintel.config import Settings, repo_root
from regintel.connectors.ecfs import (
    PHASE3_NONEXPRESS_TOTAL,
    build_filings_request,
    document_host,
    is_fcc_issued,
    is_filer_upload,
    reconcile_docket_aggregations,
    require_filter_echo,
)
from regintel.connectors.templates.bulk_file import field_count_for, parse_member, read_text
from regintel.db import exec_, scalar
from regintel.extract.persist import store_pdf
from regintel.fetch.guard import (
    EgressDenied,
    FetchPolicy,
    RateLimiter,
    RecordedWidgetCall,
    VirtualClock,
    check_request,
    load_recorded_widgets,
)
from regintel.fetch.secrets import ecfs_api_key
from regintel.fetch.store import ObjectStore
from regintel.ingest.canonical import (
    ECFS_FILING_KIND,
    STATUS_CANONICAL,
    add_identifier,
    as_ts,
    ensure_entity,
    ensure_raw_object,
    find_by_identifier,
    insert_provenance,
    insert_source_record,
    license_valid_to,
    link_relationship,
    normalize_name,
    parse_mdy,
    sha256_text,
    write_authorization,
    write_filing,
    write_party,
    write_proceeding,
)
from regintel.runtime.platform import PlatformIds
from regintel.workflow.engine import audit

EPOCH = datetime(2026, 12, 5, tzinfo=UTC)


def _load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _iso(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def log_fetch(
    session: Session,
    *,
    source_id: UUID,
    url: str,
    method: str,
    fetch_mode: str,
    fetched_at: datetime,
    sha: str | None = None,
    from_cache: bool = True,
    http_status: int = 200,
) -> None:
    exec_(
        session,
        """
        INSERT INTO raw.fetch (
            source_id, url, method, fetch_mode, http_status, sha256, fetched_at, from_cache
        ) VALUES (
            :source, :url, :method, :mode, :status, :sha, :at, :cache
        )
        """,
        source=source_id,
        url=url,
        method=method,
        mode=fetch_mode,
        status=http_status,
        sha=sha,
        at=fetched_at,
        cache=from_cache,
    )


def write_coverage(
    session: Session,
    *,
    run_id: UUID,
    source_id: UUID,
    scope_key: str,
    history_mode: str,
    summary: dict,
    gaps: list[dict],
) -> None:
    exec_(
        session,
        """
        INSERT INTO quality.coverage_report (
            run_id, source_id, scope_key, history_mode, reachable_summary, gaps
        ) VALUES (
            :run, :source, :scope, :mode, CAST(:summary AS jsonb), CAST(:gaps AS jsonb)
        )
        """,
        run=run_id,
        source=source_id,
        scope=scope_key,
        mode=history_mode,
        summary=json.dumps(summary),
        gaps=json.dumps(gaps),
    )


def _ingest_run(session: Session, version_id: UUID, workflow_run_id: UUID) -> UUID:
    ingest_id = uuid4()
    exec_(
        session,
        """
        INSERT INTO raw.ingest_run (ingest_run_id, integration_version_id, workflow_run_id, mode, status)
        VALUES (:id, :version, :run, 'shadow', 'running')
        """,
        id=ingest_id,
        version=version_id,
        run=workflow_run_id,
    )
    return ingest_id


def _finish_ingest(session: Session, ingest_id: UUID, stats: dict) -> None:
    exec_(
        session,
        """
        UPDATE raw.ingest_run
           SET status = 'completed', finished_at = now(), stats = CAST(:stats AS jsonb)
         WHERE ingest_run_id = :id
        """,
        id=ingest_id,
        stats=json.dumps(stats),
    )


def _store_bytes(session: Session, store: ObjectStore, data: bytes, media: str) -> str:
    digest, uri = store.put(data, media)
    ensure_raw_object(session, digest, uri, len(data), media)
    return digest


class UlsWriter:
    def __init__(self, session: Session, platform: PlatformIds, store: ObjectStore, run_id: UUID):
        self.session = session
        self.platform = platform
        self.source_id = platform.sources["fcc.uls"]
        self.version_id = platform.versions["uls.microwave"]
        self.ingest_id = _ingest_run(session, self.version_id, run_id)
        blob = b"uls-fixture"
        self.raw_sha = _store_bytes(session, store, blob, "text/plain")
        self.by_usi: dict[str, UUID] = {}
        self.written = 0

    def __call__(self, item: dict) -> None:
        if item["kind"] == "HD":
            self._hd(item)
        else:
            self._en(item)
        self.written += 1

    def _prov(self, record_id: int | None, ident: str) -> UUID:
        return insert_provenance(
            self.session,
            source_id=self.source_id,
            source_record_id=record_id,
            method="template_bulk",
            source_identifier=ident,
            integration_version_id=self.version_id,
        )

    def _hd(self, item: dict) -> None:
        key = f"usi:{item['usi']}"
        record_id = insert_source_record(
            self.session,
            source_id=self.source_id,
            ingest_run_id=self.ingest_id,
            raw_sha=self.raw_sha,
            locator={"member": "HD.dat", "line": item["line"]},
            record_type="HD",
            natural_key=key,
            raw=item["raw"],
        )
        if record_id is None:
            return
        prov = self._prov(record_id, key)
        entity = find_by_identifier(self.session, "fcc.uls_usi", item["usi"])
        if entity is None:
            entity = ensure_entity(self.session, "Authorization", authority_id=self.platform.authority_id)
        valid_from = as_ts(item["grant"] or item["effective"])
        valid_to_date = license_valid_to(item["code"], item["cancellation"], item["expired"])
        add_identifier(self.session, entity, "fcc.uls_usi", item["usi"], prov, valid_from)
        if item["call_sign"]:
            add_identifier(self.session, entity, "fcc.call_sign", item["call_sign"], prov, valid_from)
        write_authorization(
            self.session,
            entity_id=entity,
            subtype="license",
            service="microwave",
            status=item["status"],
            source_status=item["code"],
            valid_from=valid_from,
            valid_to=as_ts(valid_to_date) if valid_to_date else None,
            provenance_id=prov,
            attrs={"date_flag": item["date_flag"]} if item["date_flag"] else {},
            extension={
                "uls_usi": int(item["usi"]),
                "radio_service_code": item["rsc"],
                "grant_date": item["grant"],
                "expired_date": item["expired"],
                "cancellation_date": item["cancellation"],
            },
        )
        self.by_usi[item["usi"]] = entity

    def _en(self, item: dict) -> None:
        key = f"en:{item['usi']}:{item['entity_type']}:{item['name']}"
        record_id = insert_source_record(
            self.session,
            source_id=self.source_id,
            ingest_run_id=self.ingest_id,
            raw_sha=self.raw_sha,
            locator={"member": "EN.dat", "line": item["line"]},
            record_type="EN",
            natural_key=key,
            raw=item["raw"],
        )
        if record_id is None:
            return
        prov = self._prov(record_id, key)
        valid_from = datetime(1970, 1, 1, tzinfo=UTC)
        if item["frn"]:
            entity = find_by_identifier(self.session, "fcc.frn", item["frn"])
        else:
            entity = find_by_identifier(self.session, "fcc.uls_en_row", key)
        if entity is None:
            entity = ensure_entity(self.session, "Party", authority_id=self.platform.authority_id)
        if item["frn"]:
            add_identifier(self.session, entity, "fcc.frn", item["frn"], prov, valid_from)
        else:
            add_identifier(self.session, entity, "fcc.uls_en_row", key, prov, valid_from)
        kind = "person" if item.get("applicant_type") == "I" else "organization"
        if item["entity_type"] == "CL":
            kind = "unknown"
        write_party(
            self.session,
            entity_id=entity,
            party_kind=kind,
            display_name=item["name"] or "unknown",
            normalized_name=normalize_name(item["name"] or "unknown"),
            provenance_id=prov,
            valid_from=valid_from,
            is_pii=kind == "person",
            attrs={"entity_type": item["entity_type"], "frn": item["frn"]},
        )
        holder = self.by_usi.get(item["usi"]) or find_by_identifier(self.session, "fcc.uls_usi", item["usi"])
        if holder and item["entity_type"] == "L":
            link_relationship(
                self.session,
                rel_type="holds",
                from_id=entity,
                to_id=holder,
                provenance_id=prov,
                valid_from=valid_from,
            )


def uls_items(settings: Settings, spec: dict) -> list[dict]:
    allowed = set(spec["scope"]["filter"]["in"])
    daily = settings.fixtures_dir / "uls" / "l_mw_fri"
    hd_width = field_count_for(spec, "HD") or 59
    en_width = field_count_for(spec, "EN") or 30
    items: list[dict] = []
    for rec in parse_member(read_text(daily / "HD.dat"), "HD", hd_width).records:
        code = rec.get(7)
        if code not in allowed:
            continue
        grant, grant_flag = parse_mdy(rec.get(8))
        expired, expired_flag = parse_mdy(rec.get(9))
        cancelled, cancel_flag = parse_mdy(rec.get(10))
        effective, _ = parse_mdy(rec.get(43))
        items.append(
            {
                "kind": "HD",
                "usi": rec.get(2),
                "call_sign": rec.get(5),
                "code": rec.get(6),
                "status": STATUS_CANONICAL.get(rec.get(6), rec.get(6) or "unknown"),
                "rsc": code,
                "grant": grant,
                "expired": expired,
                "cancellation": cancelled,
                "effective": effective,
                "date_flag": grant_flag or expired_flag or cancel_flag,
                "line": rec.start_line,
                "raw": rec.raw,
                "key": f"usi:{rec.get(2)}",
            }
        )
    en_paths = [daily / "EN.dat", repo_root() / "tests" / "golden" / "spacex_en.dat"]
    for path in en_paths:
        for rec in parse_member(read_text(path), "EN", en_width).records:
            if rec.get(6) not in {"L", "CL"}:
                continue
            items.append(
                {
                    "kind": "EN",
                    "usi": rec.get(2),
                    "entity_type": rec.get(6),
                    "name": rec.get(8),
                    "frn": rec.get(23),
                    "applicant_type": rec.get(24),
                    "line": rec.start_line,
                    "raw": rec.raw,
                    "key": f"en:{rec.get(2)}:{rec.get(6)}:{rec.get(8)}",
                }
            )
    return items


def ingest_ecfs(
    session: Session,
    settings: Settings,
    platform: PlatformIds,
    spec: dict,
    store: ObjectStore,
    run_id: UUID,
    policy: FetchPolicy,
) -> dict:
    source_id = platform.sources["fcc.ecfs"]
    version_id = platform.versions["ecfs.docket.23-320"]
    ingest_id = _ingest_run(session, version_id, run_id)
    key = ecfs_api_key(settings)
    method, url = build_filings_request(
        docket="23-320", offset=0, limit=25, api_key=key, extra={"express_comment": "0"}
    )
    check_request(policy, method, url)
    page_path = settings.fixtures_dir / "ecfs" / "filings_23-320_nonexpress_p1.json"
    payload = _load_json(page_path)
    require_filter_echo(payload["filing"], {"proceedings.name": "23-320", "express_comment": "0"})
    recon = reconcile_docket_aggregations(payload)
    if not recon["ok"]:
        raise RuntimeError(f"ECFS aggregation reconcile failed: {recon}")
    raw = page_path.read_bytes()
    raw_sha = _store_bytes(session, store, raw, "application/json")
    log_fetch(
        session,
        source_id=source_id,
        url=url.split("api_key=")[0] + "api_key=REDACTED",
        method="GET",
        fetch_mode="http",
        fetched_at=datetime.now(UTC),
        sha=raw_sha,
    )
    proc_payload = _load_json(settings.fixtures_dir / "ecfs" / "proceedings_23-320.json")
    proceedings: dict[str, UUID] = {}
    for proc in proc_payload.get("proceeding") or []:
        proceedings[str(proc["name"])] = _proceeding(session, platform, proc, raw_sha, ingest_id)
    filer_gaps: list[dict] = []
    filing_count = 0
    for index, filing in enumerate(payload["filing"]):
        _one_filing(session, platform, filing, raw_sha, ingest_id, proceedings, filer_gaps, index)
        filing_count += 1
    named = {"Astranis Space Technologies Corp.", "Space Exploration Technologies Corp."}
    q_path = settings.fixtures_dir / "ecfs" / "filings_q_Astranis.json"
    q_payload = _load_json(q_path)
    for filing in q_payload.get("filing") or []:
        filers = [f.get("name") for f in filing.get("filers") or [] if isinstance(f, dict)]
        if not any(name in named for name in filers):
            continue
        _one_filing(
            session,
            platform,
            filing,
            raw_sha,
            ingest_id,
            proceedings,
            filer_gaps,
            0,
            parties_only_names=named,
        )
    _finish_ingest(
        session,
        ingest_id,
        {"filings": filing_count, "reported_nonexpress": PHASE3_NONEXPRESS_TOTAL, "reconcile": recon},
    )
    gaps = [
        {
            "what": "filer-uploaded PDFs at www.fcc.gov/ecfs/document",
            "why": "access_pending: Akamai 403 from the box; harvest only after a VM re-test returns 200. Not fetched.",
            "host": "www.fcc.gov",
            "http_status": 403,
            "count": len(filer_gaps),
        }
    ]
    write_coverage(
        session,
        run_id=run_id,
        source_id=source_id,
        scope_key="ecfs.docket.23-320",
        history_mode="sample",
        summary={"filings_loaded": filing_count, "aggregation_nonexpress": PHASE3_NONEXPRESS_TOTAL},
        gaps=gaps,
    )
    return {"filings": filing_count, "filer_upload_urls": len(filer_gaps), "reconcile": recon}


def _proceeding(session, platform, proc: dict, raw_sha: str, ingest_id: UUID) -> UUID:
    source_id = platform.sources["fcc.ecfs"]
    name = str(proc["name"])
    record_id = insert_source_record(
        session,
        source_id=source_id,
        ingest_run_id=ingest_id,
        raw_sha=raw_sha,
        locator={"json_pointer": f"/proceeding/{name}"},
        record_type="proceeding",
        natural_key=f"docket:{name}",
        raw=json.dumps({"name": name}),
    )
    prov = insert_provenance(
        session,
        source_id=source_id,
        source_record_id=record_id,
        method="template_rest",
        source_identifier=f"docket:{name}",
        integration_version_id=platform.versions["ecfs.docket.23-320"],
    )
    entity = find_by_identifier(session, "fcc.docket", name)
    if entity is None:
        entity = ensure_entity(session, "Proceeding", authority_id=platform.authority_id)
    opened = _iso(proc.get("date_proceeding_created") or proc.get("created_date"))
    valid_from = opened or datetime(1970, 1, 1, tzinfo=UTC)
    add_identifier(session, entity, "fcc.docket", name, prov, valid_from)
    if proc.get("id_proceeding"):
        add_identifier(
            session, entity, "fcc.ecfs_proceeding_id", str(proc["id_proceeding"]), prov, valid_from
        )
    write_proceeding(
        session,
        entity_id=entity,
        title=proc.get("description") or name,
        provenance_id=prov,
        valid_from=valid_from,
        opened_at=opened,
        status="open" if not proc.get("date_closed") else "closed",
        ext={
            "docket_name": name,
            "id_proceeding": int(proc["id_proceeding"]),
            "bureau_code": (proc.get("bureau") or {}).get("code")
            if isinstance(proc.get("bureau"), dict)
            else proc.get("bureau_code"),
            "flag": proc.get("flag_rulemaking_or_docket"),
        }
        if proc.get("id_proceeding")
        else None,
    )
    return entity


def _one_filing(
    session,
    platform,
    filing: dict,
    raw_sha: str,
    ingest_id: UUID,
    proceedings: dict[str, UUID],
    filer_gaps: list[dict],
    index: int,
    parties_only_names: set[str] | None = None,
) -> None:
    source_id = platform.sources["fcc.ecfs"]
    sid = str(filing["id_submission"])
    record_id = insert_source_record(
        session,
        source_id=source_id,
        ingest_run_id=ingest_id,
        raw_sha=raw_sha,
        locator={"json_pointer": f"/filing/{index}", "id_submission": sid},
        record_type="filing",
        natural_key=f"ecfs:{sid}",
        raw=sid,
    )
    if record_id is None and parties_only_names is None:
        return
    prov = insert_provenance(
        session,
        source_id=source_id,
        source_record_id=record_id,
        method="template_rest",
        source_identifier=f"ecfs:{sid}",
        integration_version_id=platform.versions["ecfs.docket.23-320"],
    )
    short = ((filing.get("submissiontype") or {}).get("short")) or "OTHER"
    disseminated = _iso(filing.get("date_disseminated"))
    received = _iso(filing.get("date_received"))
    valid_from = disseminated or received or datetime(1970, 1, 1, tzinfo=UTC)
    entity = find_by_identifier(session, "fcc.ecfs_submission", sid)
    if entity is None:
        entity = ensure_entity(session, "Filing", authority_id=platform.authority_id)
        add_identifier(session, entity, "fcc.ecfs_submission", sid, prov, valid_from)
    names = [f.get("name") for f in filing.get("filers") or [] if isinstance(f, dict) and f.get("name")]
    if parties_only_names is not None:
        names = [n for n in names if n in parties_only_names]
    write_filing(
        session,
        entity_id=entity,
        filing_kind=ECFS_FILING_KIND.get(short, "other"),
        provenance_id=prov,
        valid_from=valid_from,
        received_at=received,
        disseminated_at=disseminated,
        status="disseminated",
        ecfs={
            "id_submission": sid,
            "submission_type": short,
            "express_comment": int(filing.get("express_comment") or 0) == 1,
            "filer_names": names,
        },
    )
    for proc in filing.get("proceedings") or []:
        if not isinstance(proc, dict) or not proc.get("name"):
            continue
        name = str(proc["name"])
        if name not in proceedings and proc.get("id_proceeding"):
            proceedings[name] = _proceeding(session, platform, proc, raw_sha, ingest_id)
        if name in proceedings:
            link_relationship(
                session,
                rel_type="filed_in",
                from_id=entity,
                to_id=proceedings[name],
                provenance_id=prov,
                valid_from=valid_from,
            )
    for name in names:
        party = _ecfs_party(session, platform, name, prov, valid_from)
        link_relationship(
            session,
            rel_type="filed_by",
            from_id=party,
            to_id=entity,
            provenance_id=prov,
            valid_from=valid_from,
        )
    for doc in filing.get("documents") or []:
        src = doc.get("src") or ""
        if is_filer_upload(src):
            filer_gaps.append({"url": src, "stance": "access_pending"})
            continue
        if src and not is_fcc_issued(src):
            filer_gaps.append({"url": src, "stance": "out_of_host"})


def _ecfs_party(session, platform, name: str, prov: UUID, valid_from: datetime) -> UUID:
    norm = normalize_name(name)
    entity = find_by_identifier(session, "fcc.ecfs_filer_name", norm)
    if entity is None:
        entity = ensure_entity(session, "Party", authority_id=platform.authority_id)
        add_identifier(session, entity, "fcc.ecfs_filer_name", norm, prov, valid_from)
    write_party(
        session,
        entity_id=entity,
        party_kind="organization",
        display_name=name,
        normalized_name=norm,
        provenance_id=prov,
        valid_from=valid_from,
        attrs={"source": "fcc.ecfs"},
    )
    return entity


def ingest_icfs(
    session: Session,
    settings: Settings,
    platform: PlatformIds,
    store: ObjectStore,
    run_id: UUID,
    policy: FetchPolicy,
) -> dict:
    source_id = platform.sources["fcc.icfs"]
    version_id = platform.versions["icfs.sat"]
    ingest_id = _ingest_run(session, version_id, run_id)
    network_path = settings.fixtures_dir / "icfs" / "sat_loa_summary_network.json"
    network = _load_json(network_path)
    clock = VirtualClock()
    limiter = RateLimiter(policy.max_requests_per_min, policy.min_delay_ms, clock)
    page_url = network["url"]
    _cached_get(session, policy, limiter, source_id, page_url, "browser")
    links = network.get("links") or []
    file_number = "SAT-LOA-20261119-00459"
    frn = ""
    call_sign = ""
    sys_id = ""
    for label, href in links:
        if "list.do" in href or "/api/now/table" in href:
            try:
                check_request(policy, "GET", href)
            except EgressDenied as denied:
                audit(session, "policy:no_crafted_internal_rpc", "fetch.blocked", href, {"rule": denied.rule})
            continue
        if "ibfs_frn_summary" in href and label and label.isdigit():
            frn = label
        if "ibfs_callsign_summary" in href and label:
            call_sign = label
        if "icfs_form_view" in href and "sys_id=" in href:
            sys_id = href.split("sys_id=", 1)[1].split("&", 1)[0]
    narrative = settings.fixtures_dir / "icfs" / "SAT-LOA-20261119-00459_System_Narrative.pdf"
    import pymupdf

    doc = pymupdf.open(narrative)
    try:
        first_page = doc[0].get_text("text")
    finally:
        doc.close()
    match = re.search(r"Astranis Projects USA LLC", first_page)
    if not match:
        raise RuntimeError("ICFS exhibit did not contain the applicant name")
    applicant = match.group(0)
    received = datetime(2026, 11, 19, tzinfo=UTC)
    raw_sha = _store_bytes(session, store, network_path.read_bytes(), "application/json")
    record_id = insert_source_record(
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
            "filing_type": "LOA",
            "extra": {"sys_id": sys_id},
        },
    )
    party = find_by_identifier(session, "fcc.frn", frn) if frn else None
    if party is None:
        party = ensure_entity(session, "Party", authority_id=platform.authority_id)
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
        _cached_get(session, policy, limiter, source_id, url, "http")
        store_pdf(
            session,
            store,
            source_id=source_id,
            path=settings.fixtures_dir / "icfs" / filename,
            source_url=url,
            title=filename,
            doc_kind="exhibit",
        )
    _finish_ingest(session, ingest_id, {"file_number": file_number, "frn": frn, "applicant": applicant})
    write_coverage(
        session,
        run_id=run_id,
        source_id=source_id,
        scope_key="icfs.sat",
        history_mode="sample",
        summary={"applications": 1, "exhibits": 2, "file_number": file_number},
        gaps=[
            {
                "what": "SAT history the public UI does not list",
                "why": "No public bulk archive. Recent Filings / Recent Actions cover about 7 days. The 2017 IBFS open data is stale. Reachable mode loads UI-visible file numbers and exhibit downloads only.",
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
    session, policy: FetchPolicy, limiter: RateLimiter, source_id: UUID, url: str, mode: str
) -> None:
    check_request(policy, "GET", url)
    at = EPOCH + timedelta(seconds=limiter.acquire())
    log_fetch(session, source_id=source_id, url=url, method="GET", fetch_mode=mode, fetched_at=at)
    audit(session, "connector:icfs", "fetch.logged", url, {"at": at.isoformat(), "method": "GET"})


def harvest_official_pdfs(
    session, settings: Settings, platform: PlatformIds, store: ObjectStore
) -> list[str]:
    """FCC-issued docs.fcc.gov PDFs. Filer-upload URLs are not opened."""
    source_id = platform.sources["fcc.ecfs"]
    stored: list[str] = []
    meta = (settings.fixtures_dir / "ecfs" / "documents.meta.tsv").read_text(encoding="utf-8")
    for line in meta.splitlines():
        if not line.strip():
            continue
        filename, url, _when = line.split("\t")
        if is_filer_upload(url):
            continue
        if document_host(url) != "docs.fcc.gov":
            continue
        store_pdf(
            session,
            store,
            source_id=source_id,
            path=settings.fixtures_dir / "ecfs" / filename,
            source_url=url,
            title=filename,
            doc_kind="order",
        )
        stored.append(filename)
    return stored


def ingest_els_name_mentions(session: Session, settings: Settings, platform: PlatformIds) -> int:
    """Read the saved ELS RSS locally. This is not a connector fetch and is not onboard(fcc.els)."""
    text = (settings.fixtures_dir / "els" / "rss_NewGrants.webfetch.txt").read_text(
        encoding="utf-8", errors="replace"
    )
    names = re.findall(r"to (.+?), experiment type:", text)
    source_id = platform.sources["fcc.els"]
    count = 0
    for name in names:
        if "space exploration" not in name.lower() and "spacex" not in name.lower():
            continue
        prov = insert_provenance(
            session,
            source_id=source_id,
            source_record_id=None,
            method="human",
            source_identifier=f"els-rss:{name}",
        )
        norm = normalize_name(name)
        entity = find_by_identifier(session, "fcc.els_applicant_name", norm)
        if entity is None:
            entity = ensure_entity(session, "Party", authority_id=platform.authority_id)
            add_identifier(
                session, entity, "fcc.els_applicant_name", norm, prov, datetime(2026, 12, 4, tzinfo=UTC)
            )
        write_party(
            session,
            entity_id=entity,
            party_kind="organization",
            display_name=name,
            normalized_name=norm,
            provenance_id=prov,
            valid_from=datetime(2026, 12, 4, tzinfo=UTC),
            attrs={"source": "fcc.els", "frn": None, "note": "saved RSS mention, no FRN, not a live fetch"},
        )
        count += 1
    return count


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


def ecfs_fetch_policy(spec: dict) -> FetchPolicy:
    blocked = {}
    for barrier in spec["access"].get("observed_barriers") or []:
        if barrier.get("status") in (401, 403) and barrier.get("host") == "www.fcc.gov":
            blocked["www.fcc.gov"] = "access_pending"
    return FetchPolicy(
        source_key="fcc.ecfs",
        allowed_methods=tuple(spec["access"]["allowed_methods"]),
        egress_allowlist=tuple(spec["access"]["egress_allowlist"]),
        robots=spec["access"].get("robots") or "unknown",
        override_approved=False,
        max_requests_per_min=int(spec["fetch"]["politeness"]["max_requests_per_min"]),
        min_delay_ms=int(spec["fetch"]["politeness"]["min_delay_ms"]),
        blocked_hosts=blocked,
    )


def recorded_from_fixture(settings: Settings) -> tuple[RecordedWidgetCall, ...]:
    path = settings.fixtures_dir / "icfs" / "sat_loa_summary_network.json"
    if not path.exists():
        return ()
    return load_recorded_widgets(_load_json(path))


def fetch_count(session: Session, source_id: UUID) -> int:
    return int(scalar(session, "SELECT count(*) FROM raw.fetch WHERE source_id = :id", id=source_id))


def sha256_of(text: str) -> str:
    return sha256_text(text)
