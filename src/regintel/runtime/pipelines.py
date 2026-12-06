"""Ingest for ULS, ECFS, and ICFS. Fixture files by default; live HTTP when configured."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy.orm import Session

from regintel.config import Settings, repo_root
from regintel.connectors.document_harvest import planned_browser_download_gap
from regintel.connectors.ecfs import (
    PHASE3_NONEXPRESS_TOTAL,
    attachment_srcs,
    build_filings_request,
    document_host,
    is_fcc_issued,
    is_filer_upload,
    reconcile_docket_aggregations,
    require_filter_echo,
)
from regintel.connectors.icfs_page import (
    file_number_service,
    looks_like_js_shell,
    parse_icfs_page,
    received_from_file_number,
    select_file_numbers,
)
from regintel.connectors.parties import classify_party
from regintel.connectors.templates.bulk_file import field_count_for, parse_member, read_text
from regintel.db import exec_, first, scalar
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
    insert_source_record_ex,
    license_valid_to,
    link_relationship,
    normalize_name,
    parse_mdy,
    sha256_text,
    write_asset,
    write_authorization,
    write_event,
    write_extracted,
    write_filing,
    write_party,
    write_proceeding,
    write_spectrum,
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
    byte_size: int | None = None,
    response_headers: dict | None = None,
) -> None:
    """Record a fetch. `byte_size` is the payload length, never a zero Content-Length."""
    headers = dict(response_headers or {})
    if byte_size is not None:
        headers["byte_size"] = int(byte_size)
    exec_(
        session,
        """
        INSERT INTO raw.fetch (
            source_id, url, method, fetch_mode, http_status, sha256, fetched_at, from_cache,
            response_headers
        ) VALUES (
            :source, :url, :method, :mode, :status, :sha, :at, :cache, CAST(:headers AS jsonb)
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
        headers=json.dumps(headers) if headers else None,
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

    def spec_artifact(self) -> UUID:
        if getattr(self, "_spec_artifact", None) is None:
            self._spec_artifact = scalar(
                self.session,
                "SELECT spec_artifact_id FROM registry.integration_version WHERE integration_version_id = :id",
                id=self.version_id,
            )
        return self._spec_artifact

    def __call__(self, item: dict) -> None:
        kind = item["kind"]
        if kind == "HD":
            self._hd(item)
        elif kind == "EN":
            self._en(item)
        elif kind == "HS":
            self._hs(item)
        elif kind == "LO":
            self._lo(item)
        elif kind == "AN":
            self._an(item)
        elif kind == "FR":
            self._fr(item)
        elif kind == "PA":
            self._pa(item)
        else:
            raise KeyError(kind)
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

    def _license_entity(self, usi: str) -> UUID | None:
        return self.by_usi.get(usi) or find_by_identifier(self.session, "fcc.uls_usi", usi)

    def _source(self, item: dict, record_type: str, key: str) -> int | None:
        return insert_source_record(
            self.session,
            source_id=self.source_id,
            ingest_run_id=self.ingest_id,
            raw_sha=self.raw_sha,
            locator={"member": f"{record_type}.dat", "line": item["line"]},
            record_type=record_type,
            natural_key=key,
            raw=item["raw"],
        )

    def _hs(self, item: dict) -> None:
        key = item["key"]
        record_id = self._source(item, "HS", key)
        if record_id is None:
            return
        prov = self._prov(record_id, key)
        entity = self._license_entity(item["usi"])
        if entity is None:
            entity = ensure_entity(self.session, "Event", authority_id=self.platform.authority_id)
        occurred = as_ts(item["log_date"])
        write_event(
            self.session,
            entity_id=entity,
            event_kind=item["code"] or "history",
            occurred_at=occurred,
            provenance_id=prov,
            description=f"ULS history {item['code']} {item['call_sign']}",
            attrs={"usi": item["usi"], "call_sign": item["call_sign"], "code": item["code"]},
        )

    def _lo(self, item: dict) -> None:
        key = item["key"]
        record_id = self._source(item, "LO", key)
        if record_id is None:
            return
        prov = self._prov(record_id, key)
        entity = find_by_identifier(self.session, "fcc.uls_location", key)
        if entity is None:
            entity = ensure_entity(self.session, "Asset", authority_id=self.platform.authority_id)
            add_identifier(
                self.session, entity, "fcc.uls_location", key, prov, datetime(1970, 1, 1, tzinfo=UTC)
            )
        write_asset(
            self.session,
            entity_id=entity,
            asset_kind="radio_station",
            name=f"{item['call_sign']}#{item['location_number']}",
            provenance_id=prov,
            valid_from=datetime(1970, 1, 1, tzinfo=UTC),
            location={"lat": item.get("lat"), "lon": item.get("lon"), "state": item.get("state")},
            attrs={"usi": item["usi"], "location_number": item["location_number"]},
        )
        holder = self._license_entity(item["usi"])
        if holder:
            link_relationship(
                self.session,
                rel_type="authorizes_operation_at",
                from_id=holder,
                to_id=entity,
                provenance_id=prov,
                valid_from=datetime(1970, 1, 1, tzinfo=UTC),
            )

    def _an(self, item: dict) -> None:
        record_id = self._source(item, "AN", item["key"])
        if record_id is None:
            return
        write_extracted(
            self.session,
            source_record_id=record_id,
            spec_artifact_id=self.spec_artifact(),
            entity="AN",
            fields={
                "usi": item["usi"],
                "location_number": item["location_number"],
                "antenna_number": item["antenna_number"],
                "antenna_make": item.get("make"),
                "antenna_model": item.get("model"),
            },
        )

    def _fr(self, item: dict) -> None:
        record_id = self._source(item, "FR", item["key"])
        if record_id is None:
            return
        prov = self._prov(record_id, item["key"])
        entity = find_by_identifier(self.session, "fcc.uls_frequency", item["key"])
        if entity is None:
            entity = ensure_entity(
                self.session, "SpectrumAssignment", authority_id=self.platform.authority_id
            )
            add_identifier(
                self.session,
                entity,
                "fcc.uls_frequency",
                item["key"],
                prov,
                datetime(1970, 1, 1, tzinfo=UTC),
            )
        mhz = item.get("mhz")
        try:
            hz = float(mhz) * 1_000_000 if mhz not in (None, "") else None
        except (TypeError, ValueError):
            hz = None
        write_spectrum(
            self.session,
            entity_id=entity,
            provenance_id=prov,
            valid_from=datetime(1970, 1, 1, tzinfo=UTC),
            freq_low_hz=hz,
            freq_high_hz=hz,
            attrs={"usi": item["usi"], "mhz": mhz},
        )
        holder = self._license_entity(item["usi"])
        if holder:
            link_relationship(
                self.session,
                rel_type="assigned_spectrum",
                from_id=holder,
                to_id=entity,
                provenance_id=prov,
                valid_from=datetime(1970, 1, 1, tzinfo=UTC),
            )

    def _pa(self, item: dict) -> None:
        record_id = self._source(item, "PA", item["key"])
        if record_id is None:
            return
        prov = self._prov(record_id, item["key"])
        entity = find_by_identifier(self.session, "fcc.uls_path", item["key"])
        if entity is None:
            entity = ensure_entity(self.session, "Asset", authority_id=self.platform.authority_id)
            add_identifier(
                self.session, entity, "fcc.uls_path", item["key"], prov, datetime(1970, 1, 1, tzinfo=UTC)
            )
        write_asset(
            self.session,
            entity_id=entity,
            asset_kind="fixed_link",
            name=f"{item['usi']}#{item['path_number']}",
            provenance_id=prov,
            valid_from=datetime(1970, 1, 1, tzinfo=UTC),
            attrs={
                "usi": item["usi"],
                "path_number": item["path_number"],
                "rx_call_sign": item.get("rx_call_sign"),
            },
        )


def _dms(deg: str, minute: str, sec: str, direction: str) -> float | None:
    if not deg:
        return None
    try:
        value = float(deg) + float(minute or 0) / 60 + float(sec or 0) / 3600
    except ValueError:
        return None
    if direction in {"S", "W"}:
        value = -value
    return value


# History rows are not in the microwave spec's mapped records. The daily file is 6 fields:
# record type, USI, file number, call sign, log date, code.
HS_FIELD_COUNT = 6
FIXTURE_EXTRA_CAP = 20


def uls_items(settings: Settings, spec: dict, *, include_golden: bool | None = None) -> list[dict]:
    allowed = set(spec["scope"]["filter"]["in"])
    daily = settings.fixtures_dir / "uls" / "l_mw_fri"
    hd_width = field_count_for(spec, "HD") or 59
    en_width = field_count_for(spec, "EN") or 30
    items: list[dict] = []
    hd_path = daily / "HD.dat"
    hd_records = parse_member(read_text(hd_path), "HD", hd_width).records if hd_path.exists() else []
    for rec in hd_records:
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
    en_paths = [path for path in [daily / "EN.dat"] if path.exists()]
    # Synthetic SpaceX rows exist only for the offline acceptance fixture. Live runs must not see them.
    if include_golden is None:
        include_golden = not settings.live_http
    if include_golden:
        en_paths.append(repo_root() / "tests" / "golden" / "spacex_en.dat")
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
                    "key": f"en:{path.name}:{rec.get(2)}:{rec.get(6)}:{rec.get(8)}",
                }
            )
    cap = None if settings.history_mode == "full_history" else FIXTURE_EXTRA_CAP
    items.extend(_member_items(daily / "HS.dat", "HS", HS_FIELD_COUNT, _hs_item, cap))
    items.extend(_member_items(daily / "LO.dat", "LO", field_count_for(spec, "LO") or 51, _lo_item, cap))
    items.extend(_member_items(daily / "AN.dat", "AN", field_count_for(spec, "AN") or 38, _an_item, cap))
    items.extend(_member_items(daily / "FR.dat", "FR", field_count_for(spec, "FR") or 30, _fr_item, cap))
    items.extend(_member_items(daily / "PA.dat", "PA", field_count_for(spec, "PA") or 24, _pa_item, cap))
    return items


def _member_items(path: Path, record_type: str, width: int, builder, cap: int | None) -> list[dict]:
    if not path.exists():
        return []
    records = parse_member(read_text(path), record_type, width).records
    if cap is not None:
        records = records[:cap]
    return [builder(rec) for rec in records]


def _hs_item(rec) -> dict:
    logged, _ = parse_mdy(rec.get(5))
    return {
        "kind": "HS",
        "usi": rec.get(2),
        "call_sign": rec.get(4),
        "log_date": logged,
        "code": rec.get(6),
        "line": rec.start_line,
        "raw": rec.raw,
        "key": f"hs:{rec.get(2)}:{rec.start_line}:{rec.get(6)}",
    }


def _lo_item(rec) -> dict:
    return {
        "kind": "LO",
        "usi": rec.get(2),
        "call_sign": rec.get(5),
        "location_number": rec.get(9),
        "state": rec.get(15),
        "lat": _dms(rec.get(20), rec.get(21), rec.get(22), rec.get(23)),
        "lon": _dms(rec.get(24), rec.get(25), rec.get(26), rec.get(27)),
        "line": rec.start_line,
        "raw": rec.raw,
        "key": f"lo:{rec.get(2)}:{rec.get(9)}",
    }


def _an_item(rec) -> dict:
    return {
        "kind": "AN",
        "usi": rec.get(2),
        "antenna_number": rec.get(7),
        "location_number": rec.get(8),
        "make": rec.get(13),
        "model": rec.get(14),
        "line": rec.start_line,
        "raw": rec.raw,
        "key": f"an:{rec.get(2)}:{rec.get(8)}:{rec.get(7)}",
    }


def _fr_item(rec) -> dict:
    return {
        "kind": "FR",
        "usi": rec.get(2),
        "location_number": rec.get(7),
        "antenna_number": rec.get(8),
        "mhz": rec.get(11),
        "line": rec.start_line,
        "raw": rec.raw,
        "key": f"fr:{rec.get(2)}:{rec.get(7)}:{rec.get(8)}:{rec.get(11)}:{rec.start_line}",
    }


def _pa_item(rec) -> dict:
    return {
        "kind": "PA",
        "usi": rec.get(2),
        "path_number": rec.get(7),
        "rx_call_sign": rec.get(17),
        "line": rec.start_line,
        "raw": rec.raw,
        "key": f"pa:{rec.get(2)}:{rec.get(7)}:{rec.start_line}",
    }


def _ecfs_url(docket: str, api_key: str, window: str, offset: int, limit: int) -> str:
    from urllib.parse import urlencode

    params = {
        "proceedings.name": docket,
        "sort": "date_disseminated,ASC",
        "api_key": api_key,
        "date_disseminated": window,
        "offset": str(offset),
        "limit": str(limit),
    }
    return "https://publicapi.fcc.gov/ecfs/filings?" + urlencode(params)


def _redact_url(url: str) -> str:
    if "api_key=" not in url:
        return url
    return url.split("api_key=")[0] + "api_key=REDACTED"


def _ecfs_history_mode(settings: Settings) -> str:
    if settings.history_mode in {"sample", "full_history", "reachable_plus_gap_report"}:
        return settings.history_mode
    return "full_history"


def _cursor_dict(value) -> dict:
    if not value:
        return {}
    if isinstance(value, str):
        return json.loads(value)
    return dict(value)


def ingest_ecfs_live(
    session,
    settings,
    platform,
    spec,
    store,
    run_id,
    policy,
    transport,
    *,
    sleep=None,
    now=None,
    only_plan: bool = False,
    only_page: tuple[int, int] | None = None,
    record_planned_gap: bool = True,
) -> dict:
    """Page ECFS by frozen date windows. Each page is stored and committed on its own.

    A restart keeps the frozen end and the next offset. It does not re-split from
    the current time. A 400 'Failed to get filing' is a format bug and is not retried.
    """
    import time

    from regintel.connectors.ecfs_paging import (
        ECFS_PAGE_LIMIT,
        EcfsPageError,
        backoff_seconds,
        date_window_param,
        decode_ecfs_response,
        format_ecfs_instant,
        offsets_for_total,
        parse_ecfs_instant,
        parse_retry_after,
        split_windows,
    )
    from regintel.fetch.http import httpx_transport, payload_byte_count
    from regintel.workflow.engine import audit, checkpoint_row, ensure_checkpoint, save_checkpoint
    from regintel.workflow.queue import release_host_slot, reserve_host_slot

    sleeper = sleep or time.sleep
    clock = now or (lambda: datetime.now(UTC))
    transport = transport or httpx_transport
    source_id = platform.sources["fcc.ecfs"]
    version_id = platform.versions["ecfs.docket.23-320"]
    ingest_id = _ingest_run(session, version_id, run_id)
    api_key = ecfs_api_key(settings)
    docket = spec["scope"]["key"].split(".")[-1]
    scope_key = spec["scope"]["key"]
    interval = float(settings.ecfs_min_interval_s)
    commit_every = max(1, int(settings.ecfs_commit_every))
    mode = _ecfs_history_mode(settings)
    checkpoint_id = ensure_checkpoint(
        session,
        run_id=run_id,
        source_id=source_id,
        scope_key=scope_key,
        mode=mode,
        sample_limit=None,
    )
    state = checkpoint_row(session, checkpoint_id)
    cursor = _cursor_dict(state.get("cursor"))
    records_done = int(state["records_done"] or 0)
    ecfs_host = "publicapi.fcc.gov"
    interval_ms = int(round(interval * 1000)) if interval > 0 else 0
    # A test sleeper may not move the database clock. Remember a deadline this
    # caller already waited so the retry proceeds, while other workers still
    # see next_allowed_at in the future.
    paid_until: dict[str, datetime | None] = {"t": None}

    def _await_slot() -> None:
        while True:
            wait_until = reserve_host_slot(session, ecfs_host, interval_ms)
            session.commit()
            if wait_until is None:
                return
            paid = paid_until["t"]
            if paid is not None and wait_until <= paid:
                return
            remaining = (wait_until - datetime.now(UTC)).total_seconds()
            if remaining > 0:
                sleeper(remaining)
            paid_until["t"] = wait_until

    def _release_slot(attempt: int, status: int, retry_after: float | None, *, audit_backoff: bool) -> None:
        base = interval if interval > 0 else 0.0
        seconds = max(base, backoff_seconds(attempt, retry_after, base=base))
        release_host_slot(
            session,
            ecfs_host,
            interval_ms,
            retry_after_s=seconds if audit_backoff else None,
        )
        session.commit()
        if audit_backoff:
            audit(
                session,
                "connector:ecfs",
                "fetch.backoff",
                _redact_url(url_for_audit["url"]),
                {
                    "seconds": seconds,
                    "status": status,
                    "attempt": attempt,
                    "retry_after": retry_after,
                },
            )

    url_for_audit = {"url": ""}

    def _get(url: str):
        last_error: EcfsPageError | None = None
        url_for_audit["url"] = url
        for attempt in range(4):
            _await_slot()
            check_request(policy, "GET", url)
            try:
                response = transport(url)
            except Exception:
                _release_slot(attempt, 0, None, audit_backoff=False)
                raise
            log_fetch(
                session,
                source_id=source_id,
                url=_redact_url(url),
                method="GET",
                fetch_mode="http",
                fetched_at=datetime.now(UTC),
                http_status=response.status,
                from_cache=False,
                byte_size=payload_byte_count(response.body, response.headers),
            )
            if response.status == 429:
                last_error = EcfsPageError("429", retryable=True)
                _release_slot(attempt, 429, parse_retry_after(response.headers), audit_backoff=True)
                continue
            try:
                decoded = decode_ecfs_response(response.status, response.headers, response.body)
            except EcfsPageError as exc:
                last_error = exc
                if exc.format_error or exc.parameter_error or not exc.retryable:
                    _release_slot(attempt, response.status, None, audit_backoff=False)
                    raise
                _release_slot(attempt, response.status, None, audit_backoff=True)
                continue
            _release_slot(attempt, response.status, None, audit_backoff=False)
            return decoded
        raise last_error or EcfsPageError("ECFS request failed", retryable=True)

    def total_of(t0, t1) -> int:
        url = _ecfs_url(docket, api_key, date_window_param(t0, t1), 0, 1)
        return _get(url).total

    if cursor.get("phase") == "done" and cursor.get("windows"):
        return {
            "filings": records_done,
            "windows": len(cursor["windows"]),
            "live": True,
            "resumed": "checkpoint_done",
            "frozen_end": cursor.get("frozen_end"),
            "delta": bool(cursor.get("delta")),
            "attachment_urls": list(cursor.get("attachment_urls") or []),
        }

    if not cursor.get("frozen_end"):
        previous = first(
            session,
            """
            SELECT cursor FROM workflow.backfill_checkpoint
             WHERE source_id = :source AND scope_key = :scope AND status = 'completed'
               AND run_id <> :run
             ORDER BY updated_at DESC
             LIMIT 1
            """,
            source=source_id,
            scope=scope_key,
            run=run_id,
        )
        start = datetime(2023, 9, 1, tzinfo=UTC)
        prev_cursor = _cursor_dict(previous["cursor"]) if previous else {}
        if prev_cursor.get("frozen_end"):
            start = parse_ecfs_instant(prev_cursor["frozen_end"])
        frozen = clock()
        if frozen.tzinfo is None:
            frozen = frozen.replace(tzinfo=UTC)
        if frozen <= start:
            frozen = start + timedelta(seconds=1)
        cursor = {
            "start": format_ecfs_instant(start),
            "frozen_end": format_ecfs_instant(frozen),
            "windows": [],
            "window_index": 0,
            "phase": "plan",
            "delta": bool(prev_cursor.get("frozen_end")),
        }
        save_checkpoint(
            session,
            checkpoint_id,
            cursor=cursor,
            records_done=records_done,
            status="running",
            last_natural_key=None,
        )
        session.commit()

    start = parse_ecfs_instant(cursor["start"])
    frozen_end = parse_ecfs_instant(cursor["frozen_end"])
    if not cursor.get("windows"):
        planned = split_windows(start, frozen_end, total_of)
        cursor["windows"] = [
            {
                "start": format_ecfs_instant(t0),
                "end": format_ecfs_instant(t1),
                "total": total,
                "next_offset": 0,
            }
            for t0, t1, total in planned
        ]
        cursor["phase"] = "fetch"
        cursor["window_index"] = 0
        save_checkpoint(
            session,
            checkpoint_id,
            cursor=cursor,
            records_done=records_done,
            status="running",
            last_natural_key=None,
        )
        session.commit()

    if only_plan:
        return {
            "windows": cursor["windows"],
            "frozen_end": cursor.get("frozen_end"),
            "live": True,
            "planned": True,
        }

    gaps: list[dict] = []
    filer_gaps: list[dict] = []
    proceedings: dict[str, UUID] = {}
    windows = cursor["windows"]
    window_index = int(cursor.get("window_index") or 0)
    pending = 0
    for index in range(window_index, len(windows)):
        if only_page is not None and index != only_page[0]:
            continue
        window = windows[index]
        total = int(window["total"])
        if total > 10_000:
            gaps.append(
                {
                    "what": f"ECFS window {window['start']}..{window['end']} still over the 10000 cap",
                    "why": "date window could not be split under the API cap",
                    "host": "publicapi.fcc.gov",
                }
            )
            cursor["window_index"] = index + 1
            continue
        offsets = [
            item
            for item in offsets_for_total(total, limit=ECFS_PAGE_LIMIT)
            if item >= int(window.get("next_offset") or 0)
        ]
        for offset in offsets:
            if only_page is not None and offset != only_page[1]:
                continue
            url = _ecfs_url(
                docket,
                api_key,
                date_window_param(parse_ecfs_instant(window["start"]), parse_ecfs_instant(window["end"])),
                offset,
                ECFS_PAGE_LIMIT,
            )
            try:
                page = _get(url)
            except EcfsPageError as exc:
                if exc.parameter_error:
                    gaps.append(
                        {
                            "what": f"ECFS parameter error at offset {offset}",
                            "why": str(exc),
                            "host": "publicapi.fcc.gov",
                            "http_status": 200,
                        }
                    )
                    break
                if exc.format_error:
                    gaps.append(
                        {
                            "what": f"ECFS date window rejected at offset {offset}",
                            "why": str(exc),
                            "host": "publicapi.fcc.gov",
                            "http_status": 400,
                        }
                    )
                    save_checkpoint(
                        session,
                        checkpoint_id,
                        cursor=cursor,
                        records_done=records_done,
                        status="failed",
                        last_natural_key=f"{window['start']}:{offset}",
                    )
                    session.commit()
                raise
            require_filter_echo(page.filings, {"proceedings.name": docket})
            raw = json.dumps({"filing": page.filings}).encode()
            raw_sha = _store_bytes(session, store, raw, "application/json")
            # Stay on this page offset until every filing in it is stored, so a
            # mid-page commit resumes by re-reading the page and skipping rows.
            window["next_offset"] = offset
            page_urls = []
            for filing_index, filing in enumerate(page.filings):
                for src in attachment_srcs(filing):
                    if src not in page_urls:
                        page_urls.append(src)
                created = _one_filing(
                    session,
                    platform,
                    filing,
                    raw_sha,
                    ingest_id,
                    proceedings,
                    filer_gaps,
                    filing_index,
                )
                if only_page:
                    if created:
                        records_done += 1
                        pending += 1
                else:
                    records_done += 1
                    pending += 1
                if pending >= commit_every:
                    cursor["window_index"] = index
                    cursor["windows"] = windows
                    save_checkpoint(
                        session,
                        checkpoint_id,
                        cursor=cursor,
                        records_done=records_done,
                        status="running",
                        last_natural_key=f"{window['start']}:{offset}:{filing_index}",
                    )
                    session.commit()
                    pending = 0
            _remember_urls(cursor, page_urls)
            window["next_offset"] = offset + ECFS_PAGE_LIMIT
            cursor["window_index"] = index
            cursor["windows"] = windows
            save_checkpoint(
                session,
                checkpoint_id,
                cursor=cursor,
                records_done=records_done,
                status="running",
                last_natural_key=f"{window['start']}:{offset}",
            )
            session.commit()
            pending = 0
            if only_page is not None:
                return {
                    "page": True,
                    "filings": records_done,
                    "attachment_urls": list(cursor.get("attachment_urls") or []),
                    "live": True,
                }
        cursor["window_index"] = index + 1
        save_checkpoint(
            session,
            checkpoint_id,
            cursor=cursor,
            records_done=records_done,
            status="running",
            last_natural_key=window["end"],
        )
        session.commit()

    if only_page is not None:
        return {
            "page": True,
            "filings": records_done,
            "attachment_urls": list(cursor.get("attachment_urls") or []),
            "live": True,
            "skipped": True,
        }

    if record_planned_gap and filer_gaps:
        gaps.append(planned_browser_download_gap([gap["url"] for gap in filer_gaps]))
    cursor["phase"] = "done"
    save_checkpoint(
        session,
        checkpoint_id,
        cursor=cursor,
        records_done=records_done,
        status="completed",
        last_natural_key=cursor.get("frozen_end"),
    )
    _finish_ingest(
        session,
        ingest_id,
        {"filings": records_done, "windows": len(windows), "live": True, "frozen_end": cursor["frozen_end"]},
    )
    write_coverage(
        session,
        run_id=run_id,
        source_id=source_id,
        scope_key=scope_key,
        history_mode=mode,
        summary={"filings_loaded": records_done, "windows": len(windows), "frozen_end": cursor["frozen_end"]},
        gaps=gaps,
    )
    session.commit()
    return {
        "filings": records_done,
        "windows": len(windows),
        "live": True,
        "frozen_end": cursor["frozen_end"],
        "delta": bool(cursor.get("delta")),
        "attachment_urls": list(cursor.get("attachment_urls") or []),
    }


def ingest_ecfs(
    session: Session,
    settings: Settings,
    platform: PlatformIds,
    spec: dict,
    store: ObjectStore,
    run_id: UUID,
    policy: FetchPolicy,
    transport=None,
    *,
    record_planned_gap: bool = True,
) -> dict:
    if settings.live_http:
        return ingest_ecfs_live(
            session,
            settings,
            platform,
            spec,
            store,
            run_id,
            policy,
            transport,
            record_planned_gap=record_planned_gap,
        )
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
    express_path = repo_root() / "tests" / "golden" / "ecfs_express.json"
    if express_path.exists():
        express_payload = _load_json(express_path)
        for filing in express_payload.get("filing") or []:
            _one_filing(session, platform, filing, raw_sha, ingest_id, proceedings, filer_gaps, 0)
            filing_count += 1
    _finish_ingest(
        session,
        ingest_id,
        {"filings": filing_count, "reported_nonexpress": PHASE3_NONEXPRESS_TOTAL, "reconcile": recon},
    )
    urls = [gap["url"] for gap in filer_gaps]
    gaps = [planned_browser_download_gap(urls)] if record_planned_gap and urls else []
    write_coverage(
        session,
        run_id=run_id,
        source_id=source_id,
        scope_key="ecfs.docket.23-320",
        history_mode="sample",
        summary={"filings_loaded": filing_count, "aggregation_nonexpress": PHASE3_NONEXPRESS_TOTAL},
        gaps=gaps,
    )
    return {
        "filings": filing_count,
        "filer_upload_urls": len(filer_gaps),
        "attachment_urls": urls,
        "reported": PHASE3_NONEXPRESS_TOTAL,
        "reconcile": recon,
    }


def _proceeding(session, platform, proc: dict, raw_sha: str, ingest_id: UUID) -> UUID:
    source_id = platform.sources["fcc.ecfs"]
    name = str(proc["name"])
    record_id, created = insert_source_record_ex(
        session,
        source_id=source_id,
        ingest_run_id=ingest_id,
        raw_sha=raw_sha,
        locator={"json_pointer": f"/proceeding/{name}"},
        record_type="proceeding",
        natural_key=f"docket:{name}",
        raw=json.dumps({"name": name}),
    )
    if not created:
        existing = find_by_identifier(session, "fcc.docket", name)
        if existing is not None:
            return existing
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
) -> bool:
    source_id = platform.sources["fcc.ecfs"]
    sid = str(filing["id_submission"])
    record_id, created = insert_source_record_ex(
        session,
        source_id=source_id,
        ingest_run_id=ingest_id,
        raw_sha=raw_sha,
        locator={"json_pointer": f"/filing/{index}", "id_submission": sid},
        record_type="filing",
        natural_key=f"ecfs:{sid}",
        raw=sid,
    )
    if not created and parties_only_names is None:
        return False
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
    express = int(filing.get("express_comment") or 0) == 1
    write_filing(
        session,
        entity_id=entity,
        filing_kind=ECFS_FILING_KIND.get(short, "other"),
        provenance_id=prov,
        valid_from=valid_from,
        received_at=received,
        disseminated_at=disseminated,
        status="disseminated",
        is_mass_duplicate=express,
        ecfs={
            "id_submission": sid,
            "submission_type": short,
            "express_comment": express,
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
            filer_gaps.append({"url": src, "stance": "browser_download"})
            continue
        if src and not is_fcc_issued(src):
            filer_gaps.append({"url": src, "stance": "out_of_host"})
    return True


def _remember_urls(cursor: dict, urls: list[str]) -> None:
    known = list(cursor.get("attachment_urls") or [])
    for url in urls:
        if url not in known:
            known.append(url)
    if known:
        cursor["attachment_urls"] = known


def _ecfs_party(session, platform, name: str, prov: UUID, valid_from: datetime) -> UUID:
    norm = normalize_name(name)
    kind, is_pii = classify_party(name)
    entity = find_by_identifier(session, "fcc.ecfs_filer_name", norm)
    if entity is None:
        entity = ensure_entity(session, "Party", authority_id=platform.authority_id)
        add_identifier(session, entity, "fcc.ecfs_filer_name", norm, prov, valid_from)
    write_party(
        session,
        entity_id=entity,
        party_kind=kind,
        display_name=name,
        normalized_name=norm,
        provenance_id=prov,
        valid_from=valid_from,
        is_pii=is_pii,
        attrs={"source": "fcc.ecfs", "party_kind": kind},
    )
    return entity


def ingest_icfs_live(session, settings, platform, store, run_id, policy, transport) -> dict:
    """Render the public ICFS UI, then download exhibits with paced plain GETs.

    A plain GET of the home page is a JavaScript shell with no file numbers.
    Playwright (or an injected renderer in tests) renders the lists the UI shows.
    No ServiceNow table query is constructed. CAPTCHA, login, and 403 stop the crawl.
    """
    from regintel.fetch.browser import (
        BrowserBlocked,
        PublicUiBrowser,
        WallClock,
        icfs_limiter,
        playwright_render,
    )
    from regintel.fetch.guard import VirtualClock
    from regintel.fetch.http import httpx_transport, payload_byte_count
    from regintel.workflow.engine import audit

    http = transport or httpx_transport
    base = "https://fccprod.servicenowservices.com/icfs"
    home_url = base + "?id=ibfs_home"
    source_id = platform.sources["fcc.icfs"]
    version_id = platform.versions["icfs.sat"]
    ingest_id = _ingest_run(session, version_id, run_id)
    clock = VirtualClock() if transport is not None else WallClock()
    limiter = icfs_limiter(clock)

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
            "connector:icfs",
            "fetch.logged",
            url,
            {"status": req.get("status"), "bytes": size, "method": req.get("method") or "GET"},
        )

    if transport is None:
        renderer = playwright_render
    else:

        def renderer(url: str):
            response = http(url)
            return response.status, response.body, []

    browser = PublicUiBrowser(render=renderer, limiter=limiter, log=_log)
    gaps = [
        {
            "what": "SAT history the rendered home lists do not show",
            "why": (
                "icfs.sat opens SAT file numbers on the rendered public home lists "
                "(Recent Filings, Recent Actions, Recent Public Notices) and downloads "
                "their exhibits. It does not run an Advanced Search history crawl and "
                "does not ingest SES, ITC, or SCL numbers shown beside them."
            ),
            "host": "fccprod.servicenowservices.com",
        }
    ]
    written: list[str] = []
    blocked = None

    def _finish(shell: bool = False) -> dict:
        _finish_ingest(
            session,
            ingest_id,
            {"applications": written, "live": True, "blocked": blocked, "shell": shell},
        )
        write_coverage(
            session,
            run_id=run_id,
            source_id=source_id,
            scope_key="icfs.sat",
            history_mode="sample" if settings.history_mode == "sample" else "full_history",
            summary={"applications": len(written), "blocked": blocked, "shell": shell},
            gaps=gaps,
        )
        session.commit()
        return {
            "applications": written,
            "live": True,
            "file_number": written[0] if written else "",
            "blocked": blocked,
            "shell": shell,
        }

    try:
        check_request(policy, "GET", home_url)
        home = browser.open(home_url)
    except BrowserBlocked as denied:
        blocked = denied.reason
        gaps.append(
            {
                "what": f"ICFS page blocked ({denied.reason})",
                "why": "Stopped. CAPTCHA, login, and HTTP 403 are not evaded.",
                "host": "fccprod.servicenowservices.com",
                "http_status": 403 if denied.reason == "403" else None,
            }
        )
        return _finish()

    home_text = home.body.decode("utf-8", "replace")
    if looks_like_js_shell(home_text):
        gaps.append(
            {
                "what": "ICFS home was an unrendered JavaScript shell",
                "why": "The rendered page contained no SAT file numbers. No ServiceNow table or widget query was issued.",
                "host": "fccprod.servicenowservices.com",
            }
        )
        return _finish(shell=True)

    numbers = parse_icfs_page(home_text, home_url)["file_numbers"]
    sat_numbers, service_counts = select_file_numbers(numbers, "SAT")
    others = {service: count for service, count in service_counts.items() if service != "SAT"}
    if others:
        gaps.append(
            {
                "what": "non-SAT file numbers on the ICFS home lists",
                "why": (
                    "icfs.sat stores SAT filings only. Left on the page: "
                    + ", ".join(f"{service} {count}" for service, count in sorted(others.items()))
                ),
                "host": "fccprod.servicenowservices.com",
            }
        )
    cap = 20 if settings.history_mode != "full_history" else 500
    try:
        for number in sat_numbers[:cap]:
            url = f"{base}?id=ibfs_application_summary&number={number}"
            check_request(policy, "GET", url)
            page = browser.open(url)
            text = page.body.decode("utf-8", "replace")
            parsed = parse_icfs_page(text, url)
            parsed["file_number"] = number
            missing = _persist_icfs(session, platform, ingest_id, parsed, page.body)
            if missing:
                gaps.append(
                    {
                        "what": f"applicant name missing for {number}",
                        "why": "The rendered summary had no applicant. No placeholder name was stored.",
                        "host": "fccprod.servicenowservices.com",
                    }
                )
            for exhibit in parsed["exhibits"]:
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
                if blob.status == 403:
                    raise BrowserBlocked("403")
                if blob.status >= 400:
                    gaps.append(
                        {
                            "what": f"exhibit download failed {exhibit}",
                            "why": f"HTTP {blob.status}",
                            "host": "api-prod.fcc.gov",
                            "http_status": blob.status,
                        }
                    )
                    continue
                name = exhibit.rsplit("/", 1)[-1] + ".bin"
                path = repo_root() / ".data" / "tmp" / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(blob.body)
                store_pdf(
                    session,
                    store,
                    source_id=source_id,
                    path=path,
                    source_url=exhibit,
                    title=name,
                    doc_kind="exhibit",
                    scope_key="icfs.sat",
                    run_id=run_id,
                )
            written.append(parsed["file_number"])
            session.commit()
    except BrowserBlocked as denied:
        blocked = denied.reason
        gaps.append(
            {
                "what": f"ICFS page blocked ({denied.reason})",
                "why": "Stopped. CAPTCHA, login, and HTTP 403 are not evaded.",
                "host": "fccprod.servicenowservices.com",
                "http_status": 403 if denied.reason == "403" else None,
            }
        )
    return _finish()


def _persist_icfs(session, platform, ingest_id, parsed: dict, raw: bytes) -> str | None:
    source_id = platform.sources["fcc.icfs"]
    version_id = platform.versions["icfs.sat"]
    file_number = parsed["file_number"]
    raw_sha = sha256_text(raw.decode("utf-8", "replace"))
    ensure_raw_object(session, raw_sha, f"memory://{raw_sha}", len(raw), "text/html")
    record_id, created = insert_source_record_ex(
        session,
        source_id=source_id,
        ingest_run_id=ingest_id,
        raw_sha=raw_sha,
        locator={"url": parsed.get("url")},
        record_type="application",
        natural_key=f"icfs:{file_number}",
        raw=file_number,
    )
    if not created:
        return None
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
        return "applicant_missing"
    frn = parsed.get("frn") or ""
    party = find_by_identifier(session, "fcc.frn", frn) if frn else None
    if party is None:
        party = ensure_entity(session, "Party", authority_id=platform.authority_id)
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
    return None


def ingest_icfs(
    session: Session,
    settings: Settings,
    platform: PlatformIds,
    store: ObjectStore,
    run_id: UUID,
    policy: FetchPolicy,
    transport=None,
) -> dict:
    if settings.live_http:
        return ingest_icfs_live(session, settings, platform, store, run_id, policy, transport)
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
        scope_key="icfs.sat",
        history_mode="sample",
        summary={"applications": 1, "exhibits": 2, "file_number": file_number},
        gaps=[
            {
                "what": "SAT history the public UI does not list",
                "why": (
                    "No public bulk archive. icfs.sat loads SAT file numbers visible on the "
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


def harvest_official_pdfs(
    session, settings: Settings, platform: PlatformIds, store: ObjectStore
) -> list[str]:
    """FCC-issued docs.fcc.gov PDFs from fixtures.

    Filer-upload URLs are left for the planned browser_download harvest. This
    fixture path does not open them and does not treat that as the policy.
    """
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
    # A scripted 403 on www.fcc.gov/ecfs/document is the first rung of
    # browser_download. It does not mark the whole host egress-blocked.
    return FetchPolicy(
        source_key="fcc.ecfs",
        allowed_methods=tuple(spec["access"]["allowed_methods"]),
        egress_allowlist=tuple(spec["access"]["egress_allowlist"]),
        robots=spec["access"].get("robots") or "unknown",
        override_approved=False,
        max_requests_per_min=int(spec["fetch"]["politeness"]["max_requests_per_min"]),
        min_delay_ms=int(spec["fetch"]["politeness"]["min_delay_ms"]),
        blocked_hosts={},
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


def load_uls_items(
    session, settings: Settings, spec: dict, platform: PlatformIds, transport=None
) -> list[dict]:
    """Fixture directory, or a live zip download. Golden rows are never mixed into a live download."""
    if not settings.live_http:
        return uls_items(settings, spec, include_golden=True)
    import io
    import zipfile
    from dataclasses import replace

    from regintel.fetch.http import httpx_transport

    policy = FetchPolicy(
        source_key="fcc.uls",
        allowed_methods=tuple(spec["access"]["allowed_methods"]),
        egress_allowlist=tuple(spec["access"]["egress_allowlist"]),
        robots=spec["access"].get("robots") or "allow",
        override_approved=False,
        max_requests_per_min=int(spec["fetch"]["politeness"]["max_requests_per_min"]),
        min_delay_ms=int(spec["fetch"]["politeness"]["min_delay_ms"]),
    )
    base = spec["access"]["base_url"].rstrip("/") + "/"
    relative = "complete/l_micro.zip" if settings.history_mode == "full_history" else "daily/l_mw_fri.zip"
    url = base + relative
    check_request(policy, "GET", url)
    client = transport or httpx_transport
    response = client(url)
    log_fetch(
        session,
        source_id=platform.sources["fcc.uls"],
        url=url,
        method="GET",
        fetch_mode="http",
        fetched_at=datetime.now(UTC),
        http_status=getattr(response, "status", 200),
        from_cache=False,
    )
    root = repo_root() / ".data" / "uls-live"
    member_dir = root / "uls" / "l_mw_fri"
    member_dir.mkdir(parents=True, exist_ok=True)
    for old in member_dir.glob("*.dat"):
        old.unlink()
    with zipfile.ZipFile(io.BytesIO(response.body)) as archive:
        for info in archive.infolist():
            name = Path(info.filename).name
            if name.lower().endswith(".dat"):
                (member_dir / name).write_bytes(archive.read(info))
    local = replace(settings, fixtures_dir=root, live_http=False)
    return uls_items(local, spec, include_golden=False)
