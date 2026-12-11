"""Ingest for ULS, ECFS, and ICFS. Fixture files by default; live HTTP when configured."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from sqlalchemy.orm import Session

from regintel.config import Settings, repo_root
from regintel.connectors.templates.bulk_file import field_count_for, parse_member, read_text
from regintel.db import scalar
from regintel.fetch.guard import (
    FetchPolicy,
    check_request,
)
from regintel.fetch.store import ObjectStore
from regintel.ingest.canonical import (
    STATUS_CANONICAL,
    add_identifier,
    as_ts,
    ensure_entity,
    find_by_identifier,
    insert_provenance,
    insert_source_record,
    license_valid_to,
    link_relationship,
    normalize_name,
    parse_mdy,
    write_asset,
    write_authorization,
    write_event,
    write_extracted,
    write_party,
    write_spectrum,
)
from regintel.runtime.ingest_shared import _ingest_run, _store_bytes, log_fetch
from regintel.runtime.platform import PlatformIds

EPOCH = datetime(2026, 12, 5, tzinfo=UTC)


class UlsWriter:
    def __init__(self, session: Session, platform: PlatformIds, store: ObjectStore, run_id: UUID, spec: dict):
        self.session = session
        self.platform = platform
        self.spec = spec
        self.source_id = platform.sources[spec["source"]["key"]]
        self.version_id = platform.versions[spec["scope"]["key"]]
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
    directory = (spec.get("fixtures") or {}).get("directory") or ""
    daily = settings.fixtures_dir / directory if directory else settings.fixtures_dir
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
    golden = (spec.get("fixtures") or {}).get("golden_member")
    if include_golden and golden:
        en_paths.append(repo_root() / golden)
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
        "key": f"an:{rec.get(2)}:{rec.get(8)}:{rec.get(7)}:{rec.get(33)}",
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
