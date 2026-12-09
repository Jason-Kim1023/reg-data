"""Bitemporal canonical writes. Rows are closed by superseded_at; recorded_at is never rewritten."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, date, datetime
from uuid import UUID, uuid4

from sqlalchemy.orm import Session

from regintel.db import all_, exec_, first, scalar


def _now() -> datetime:
    return datetime.now(UTC)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def parse_mdy(value: str | None) -> tuple[date | None, str | None]:
    if not value or not value.strip():
        return None, None
    try:
        month, day, year = (int(p) for p in value.strip().split("/"))
        if year < 1900 or year > 2100:
            return None, "impossible_year"
        return date(year, month, day), None
    except ValueError:
        return None, "unparsed_date"


def as_ts(value: date | datetime | None, fallback: datetime | None = None) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=UTC)
    return fallback or datetime(1970, 1, 1, tzinfo=UTC)


def ensure_raw_object(session: Session, sha: str, uri: str, size: int, media_type: str) -> None:
    exec_(
        session,
        """
        INSERT INTO raw.raw_object (sha256, storage_uri, byte_size, media_type)
        VALUES (:sha, :uri, :size, :media)
        ON CONFLICT (sha256) DO NOTHING
        """,
        sha=sha,
        uri=uri,
        size=size,
        media=media_type,
    )


def insert_provenance(
    session: Session,
    *,
    source_id: UUID,
    source_record_id: int | None,
    method: str,
    source_identifier: str,
    integration_version_id: UUID | None = None,
    confidence: float = 1.0,
    capture: dict | None = None,
    document_span_id: UUID | None = None,
) -> UUID:
    """Record how a row was read.

    capture holds the file facts when the bytes were not fetched by this process:
    url, sha256, obtained_via, and egress. archived_copy is true when the file
    URL is an archived public copy. An empty object is a normal fetch.
    """
    pid = uuid4()
    exec_(
        session,
        """
        INSERT INTO evidence.provenance (
            provenance_id, source_id, source_record_id, document_span_id, integration_version_id,
            extraction_method, source_identifier, extracted_at, confidence, validation_status,
            capture
        ) VALUES (
            :id, :source, :record, :span, :integration, :method, :ident, now(), :confidence, 'validated',
            CAST(:capture AS jsonb)
        )
        """,
        id=pid,
        source=source_id,
        record=source_record_id,
        span=document_span_id,
        integration=integration_version_id,
        method=method,
        ident=source_identifier,
        confidence=confidence,
        capture=json.dumps(capture or {}),
    )
    return pid


def record_by_natural_key(session: Session, source_id, natural_key: str):
    """The source row for this key, preferring one that already has provenance.

    Same key and different bytes is still one record. Import uses this so a
    second copy of a filing is not inserted.
    """
    return first(
        session,
        """
        SELECT sr.source_record_id, sr.raw_sha256, ro.storage_uri,
               (SELECT count(*) FROM evidence.provenance p
                 WHERE p.source_record_id = sr.source_record_id) AS mapped
          FROM raw.source_record sr
          JOIN raw.raw_object ro ON ro.sha256 = sr.raw_sha256
         WHERE sr.source_id = :source AND sr.natural_key = :key
         ORDER BY (SELECT count(*) FROM evidence.provenance p
                    WHERE p.source_record_id = sr.source_record_id) DESC,
                  sr.source_record_id
         LIMIT 1
        """,
        source=source_id,
        key=natural_key,
    )


def insert_source_record_ex(
    session: Session,
    *,
    source_id: UUID,
    ingest_run_id: UUID,
    raw_sha: str,
    locator: dict,
    record_type: str,
    natural_key: str,
    raw: str,
) -> tuple[int, bool]:
    """Insert a source row. Return (source_record_id, created).

    created=False means those bytes were already stored. source_record_id is the
    existing row, never None, so a resume can still write provenance.
    """
    record_sha = sha256_text(raw)
    existing = first(
        session,
        """
        SELECT source_record_id FROM raw.source_record
         WHERE source_id = :source AND record_type = :rtype AND natural_key = :key
           AND record_sha256 = :sha
         ORDER BY source_record_id
         LIMIT 1
        """,
        source=source_id,
        rtype=record_type,
        key=natural_key,
        sha=record_sha,
    )
    if existing:
        return int(existing["source_record_id"]), False
    return (
        int(
            scalar(
                session,
                """
            INSERT INTO raw.source_record (
                source_id, ingest_run_id, raw_sha256, locator, record_type, natural_key, record_sha256
            ) VALUES (
                :source, :run, :raw, CAST(:locator AS jsonb), :rtype, :key, :sha
            ) RETURNING source_record_id
            """,
                source=source_id,
                run=ingest_run_id,
                raw=raw_sha,
                locator=json.dumps(locator),
                rtype=record_type,
                key=natural_key,
                sha=record_sha,
            )
        ),
        True,
    )


def insert_source_record(
    session: Session,
    *,
    source_id: UUID,
    ingest_run_id: UUID,
    raw_sha: str,
    locator: dict,
    record_type: str,
    natural_key: str,
    raw: str,
) -> int | None:
    """Insert a source row. Return None when the same bytes were already stored.

    Callers that still need the row id on resume must use insert_source_record_ex.
    """
    record_id, created = insert_source_record_ex(
        session,
        source_id=source_id,
        ingest_run_id=ingest_run_id,
        raw_sha=raw_sha,
        locator=locator,
        record_type=record_type,
        natural_key=natural_key,
        raw=raw,
    )
    return record_id if created else None


def ensure_entity(
    session: Session, concept: str, *, jurisdiction: str = "US", authority_id: UUID | None = None
) -> UUID:
    eid = uuid4()
    exec_(
        session,
        """
        INSERT INTO canonical.entity (entity_id, concept_key, jurisdiction_code, authority_id)
        VALUES (:id, :concept, :jur, :auth)
        """,
        id=eid,
        concept=concept,
        jur=jurisdiction,
        auth=authority_id,
    )
    return eid


def find_by_identifier(session: Session, scheme: str, value: str) -> UUID | None:
    row = first(
        session,
        """
        SELECT entity_id FROM canonical.identifier
         WHERE scheme = :scheme AND value = :value AND superseded_at IS NULL
         ORDER BY recorded_at
         LIMIT 1
        """,
        scheme=scheme,
        value=value,
    )
    return row["entity_id"] if row else None


def add_identifier(
    session: Session,
    entity_id: UUID,
    scheme: str,
    value: str,
    provenance_id: UUID,
    valid_from: datetime,
) -> None:
    if not value:
        return
    existing = first(
        session,
        """
        SELECT entity_id FROM canonical.identifier
         WHERE scheme = :scheme AND value = :value AND superseded_at IS NULL
        """,
        scheme=scheme,
        value=value,
    )
    if existing:
        return
    exec_(
        session,
        """
        INSERT INTO canonical.identifier (
            entity_id, scheme, value, valid_from, recorded_at, provenance_id
        ) VALUES (:entity, :scheme, :value, :valid_from, :recorded, :prov)
        """,
        entity=entity_id,
        scheme=scheme,
        value=value,
        valid_from=valid_from,
        recorded=_now(),
        prov=provenance_id,
    )


def _same_payload(stored, incoming) -> bool:
    """True when two jsonb payloads are the same object."""

    def norm(value):
        if isinstance(value, str):
            value = json.loads(value) if value else {}
        return value or {}

    return norm(stored) == norm(incoming)


def current_authorization(session: Session, entity_id: UUID):
    return first(
        session,
        """
        SELECT version_id, status, source_status, valid_from, valid_to, recorded_at, attrs
          FROM canonical.authorization_v
         WHERE entity_id = :entity AND superseded_at IS NULL
        """,
        entity=entity_id,
    )


def clamp_valid_to(
    valid_from: datetime,
    valid_to: datetime | None,
    attrs: dict | None,
) -> tuple[datetime | None, dict, bool]:
    """A cancellation before the grant date is a source anomaly, not a crash.

    PostgreSQL rejects tstzrange when the upper bound is below the lower bound.
    The stored interval is clamped and the authority's original date is kept.
    """
    merged = dict(attrs or {})
    if valid_to is not None and valid_to < valid_from:
        merged["date_anomaly"] = True
        merged["date_anomaly_reason"] = "valid_to_before_valid_from"
        merged["date_anomaly_source_valid_to"] = valid_to.isoformat()
        return valid_from, merged, True
    return valid_to, merged, False


def log_date_anomaly(session: Session, subject: str, detail: dict) -> None:
    exec_(
        session,
        """
        INSERT INTO audit.event (actor, action, subject, detail)
        VALUES ('system:ingest', 'data_quality.date_anomaly', :subject, CAST(:detail AS jsonb))
        """,
        subject=subject,
        detail=json.dumps(detail),
    )


def write_authorization(
    session: Session,
    *,
    entity_id: UUID,
    subtype: str,
    service: str,
    status: str,
    source_status: str,
    valid_from: datetime,
    valid_to: datetime | None,
    provenance_id: UUID,
    attrs: dict | None = None,
    extension: dict | None = None,
    recorded_at: datetime | None = None,
) -> UUID:
    """Close the current belief when the payload changes. recorded_at of the old row stays."""
    recorded = recorded_at or _now()
    valid_to, attrs, anomaly = clamp_valid_to(valid_from, valid_to, attrs)
    if anomaly:
        log_date_anomaly(
            session,
            f"authorization:{entity_id}",
            {
                "valid_from": valid_from.isoformat(),
                "clamped_valid_to": valid_to.isoformat() if valid_to else None,
                "source_valid_to": (attrs or {}).get("date_anomaly_source_valid_to"),
            },
        )
    current = current_authorization(session, entity_id)
    if current and current["status"] == status and current["source_status"] == source_status:
        same_end = (current["valid_to"] is None and valid_to is None) or (
            current["valid_to"] is not None and valid_to is not None and current["valid_to"] == valid_to
        )
        if same_end and _same_payload(current.get("attrs"), attrs):
            return current["version_id"]
    if current:
        exec_(
            session,
            "UPDATE canonical.authorization_v SET superseded_at = :at WHERE version_id = :id",
            at=recorded,
            id=current["version_id"],
        )
    version_id = uuid4()
    exec_(
        session,
        """
        INSERT INTO canonical.authorization_v (
            version_id, entity_id, subtype, service, status, source_status, attrs,
            valid_from, valid_to, recorded_at, provenance_id
        ) VALUES (
            :version, :entity, :subtype, :service, :status, :source_status, CAST(:attrs AS jsonb),
            :valid_from, :valid_to, :recorded, :prov
        )
        """,
        version=version_id,
        entity=entity_id,
        subtype=subtype,
        service=service,
        status=status,
        source_status=source_status,
        attrs=json.dumps(attrs or {}),
        valid_from=valid_from,
        valid_to=valid_to,
        recorded=recorded,
        prov=provenance_id,
    )
    if extension:
        exec_(
            session,
            """
            INSERT INTO canonical.ext_fcc_uls_license_v (
                version_id, uls_usi, radio_service_code, grant_date, expired_date, cancellation_date, extra
            ) VALUES (
                :version, :usi, :rsc, :grant, :expired, :cancelled, CAST(:extra AS jsonb)
            )
            """,
            version=version_id,
            usi=extension["uls_usi"],
            rsc=extension["radio_service_code"],
            grant=extension.get("grant_date"),
            expired=extension.get("expired_date"),
            cancelled=extension.get("cancellation_date"),
            extra=json.dumps(extension.get("extra") or {}),
        )
    link_evidence(session, "canonical.authorization_v", version_id, provenance_id)
    return version_id


def write_party(
    session: Session,
    *,
    entity_id: UUID,
    party_kind: str,
    display_name: str,
    normalized_name: str,
    provenance_id: UUID,
    valid_from: datetime,
    is_pii: bool = False,
    attrs: dict | None = None,
    address: dict | None = None,
) -> UUID:
    current = first(
        session,
        """
        SELECT version_id, display_name, normalized_name, attrs
          FROM canonical.party_v
         WHERE entity_id = :entity AND superseded_at IS NULL
        """,
        entity=entity_id,
    )
    merged_attrs = dict(attrs or {})
    names = []
    if current:
        prev = current["attrs"] or {}
        if isinstance(prev, str):
            prev = json.loads(prev)
        names = list(prev.get("names") or [])
        if current["display_name"] not in names:
            names.append(current["display_name"])
    if display_name not in names:
        names.append(display_name)
    merged_attrs["names"] = names
    if current and current["normalized_name"] == normalized_name and current["display_name"] == display_name:
        return current["version_id"]
    recorded = _now()
    if current:
        exec_(
            session,
            "UPDATE canonical.party_v SET superseded_at = :at WHERE version_id = :id",
            at=recorded,
            id=current["version_id"],
        )
    version_id = uuid4()
    exec_(
        session,
        """
        INSERT INTO canonical.party_v (
            version_id, entity_id, party_kind, display_name, normalized_name, address, is_pii, attrs,
            valid_from, recorded_at, provenance_id
        ) VALUES (
            :version, :entity, :kind, :name, :norm, CAST(:address AS jsonb), :pii, CAST(:attrs AS jsonb),
            :valid_from, :recorded, :prov
        )
        """,
        version=version_id,
        entity=entity_id,
        kind=party_kind,
        name=display_name,
        norm=normalized_name,
        address=json.dumps(address) if address is not None else None,
        pii=is_pii,
        attrs=json.dumps(merged_attrs),
        valid_from=valid_from,
        recorded=recorded,
        prov=provenance_id,
    )
    link_evidence(session, "canonical.party_v", version_id, provenance_id)
    return version_id


def write_filing(
    session: Session,
    *,
    entity_id: UUID,
    filing_kind: str,
    provenance_id: UUID,
    valid_from: datetime,
    application_action: str | None = None,
    received_at: datetime | None = None,
    disseminated_at: datetime | None = None,
    status: str | None = None,
    is_mass_duplicate: bool = False,
    attrs: dict | None = None,
    ecfs: dict | None = None,
    icfs: dict | None = None,
) -> UUID:
    current = first(
        session,
        "SELECT version_id FROM canonical.filing_v WHERE entity_id = :entity AND superseded_at IS NULL",
        entity=entity_id,
    )
    if current:
        return current["version_id"]
    version_id = uuid4()
    exec_(
        session,
        """
        INSERT INTO canonical.filing_v (
            version_id, entity_id, filing_kind, application_action, received_at, disseminated_at,
            status, is_mass_duplicate, attrs, valid_from, recorded_at, provenance_id
        ) VALUES (
            :version, :entity, :kind, :action, :received, :disseminated,
            :status, :mass, CAST(:attrs AS jsonb), :valid_from, :recorded, :prov
        )
        """,
        version=version_id,
        entity=entity_id,
        kind=filing_kind,
        action=application_action,
        received=received_at,
        disseminated=disseminated_at,
        status=status,
        mass=is_mass_duplicate,
        attrs=json.dumps(attrs or {}),
        valid_from=valid_from,
        recorded=_now(),
        prov=provenance_id,
    )
    if ecfs:
        exec_(
            session,
            """
            INSERT INTO canonical.ext_fcc_ecfs_filing_v (
                version_id, id_submission, submission_type, express_comment, filer_names_raw, extra
            ) VALUES (
                :version, :sid, :stype, :express, :filers, CAST(:extra AS jsonb)
            )
            """,
            version=version_id,
            sid=ecfs["id_submission"],
            stype=ecfs["submission_type"],
            express=bool(ecfs["express_comment"]),
            filers=ecfs.get("filer_names") or [],
            extra=json.dumps(ecfs.get("extra") or {}),
        )
    if icfs:
        exec_(
            session,
            """
            INSERT INTO canonical.ext_fcc_icfs_filing_v (
                version_id, icfs_file_number, subsystem, filing_type_code, extra
            ) VALUES (:version, :file_number, :subsystem, :filing_type, CAST(:extra AS jsonb))
            """,
            version=version_id,
            file_number=icfs["file_number"],
            subsystem=icfs["subsystem"],
            filing_type=icfs["filing_type"],
            extra=json.dumps(icfs.get("extra") or {}),
        )
    link_evidence(session, "canonical.filing_v", version_id, provenance_id)
    return version_id


def write_proceeding(
    session: Session,
    *,
    entity_id: UUID,
    title: str,
    provenance_id: UUID,
    valid_from: datetime,
    opened_at: datetime | None,
    status: str | None,
    attrs: dict | None = None,
    ext: dict | None = None,
) -> UUID:
    current = first(
        session,
        "SELECT version_id FROM canonical.proceeding_v WHERE entity_id = :entity AND superseded_at IS NULL",
        entity=entity_id,
    )
    if current:
        return current["version_id"]
    version_id = uuid4()
    exec_(
        session,
        """
        INSERT INTO canonical.proceeding_v (
            version_id, entity_id, proceeding_kind, title, status, opened_at, attrs,
            valid_from, recorded_at, provenance_id
        ) VALUES (
            :version, :entity, 'docket_other', :title, :status, :opened, CAST(:attrs AS jsonb),
            :valid_from, :recorded, :prov
        )
        """,
        version=version_id,
        entity=entity_id,
        title=title,
        status=status,
        opened=opened_at,
        attrs=json.dumps(attrs or {}),
        valid_from=valid_from,
        recorded=_now(),
        prov=provenance_id,
    )
    if ext:
        exec_(
            session,
            """
            INSERT INTO canonical.ext_fcc_ecfs_proceeding_v (
                version_id, docket_name, id_proceeding, bureau_code, flag_rulemaking_or_docket, extra
            ) VALUES (:version, :name, :pid, :bureau, :flag, CAST(:extra AS jsonb))
            """,
            version=version_id,
            name=ext["docket_name"],
            pid=ext["id_proceeding"],
            bureau=ext.get("bureau_code"),
            flag=ext.get("flag"),
            extra=json.dumps({}),
        )
    link_evidence(session, "canonical.proceeding_v", version_id, provenance_id)
    return version_id


def link_relationship(
    session: Session,
    *,
    rel_type: str,
    from_id: UUID,
    to_id: UUID,
    provenance_id: UUID,
    valid_from: datetime,
    basis: str = "observed",
    confidence: float = 1.0,
    supporting: list[UUID] | None = None,
) -> UUID:
    existing = first(
        session,
        """
        SELECT version_id, relationship_id FROM graph.relationship_v
         WHERE rel_type = :rel AND from_entity_id = :a AND to_entity_id = :b
           AND superseded_at IS NULL
        """,
        rel=rel_type,
        a=from_id,
        b=to_id,
    )
    if existing:
        return existing["version_id"]
    version_id = uuid4()
    relationship_id = uuid4()
    exec_(
        session,
        """
        INSERT INTO graph.relationship_v (
            version_id, relationship_id, rel_type, from_entity_id, to_entity_id,
            confidence, basis, valid_from, recorded_at, provenance_id
        ) VALUES (
            :version, :rid, :rel, :a, :b, :confidence, :basis, :valid_from, :recorded, :prov
        )
        """,
        version=version_id,
        rid=relationship_id,
        rel=rel_type,
        a=from_id,
        b=to_id,
        confidence=confidence,
        basis=basis,
        valid_from=valid_from,
        recorded=_now(),
        prov=provenance_id,
    )
    link_evidence(session, "graph.relationship_v", version_id, provenance_id, role="primary")
    for extra in supporting or []:
        link_evidence(session, "graph.relationship_v", version_id, extra, role="supporting")
    return version_id


def link_evidence(
    session: Session, table: str, version_id: UUID, provenance_id: UUID, role: str = "primary"
) -> None:
    exec_(
        session,
        """
        INSERT INTO evidence.fact_evidence (fact_table, fact_version_id, provenance_id, role)
        VALUES (:table, :version, :prov, :role)
        ON CONFLICT DO NOTHING
        """,
        table=table,
        version=version_id,
        prov=provenance_id,
        role=role,
    )


def normalize_name(name: str) -> str:
    import re

    text = name.lower().replace("&", " and ")
    text = re.sub(r"[^a-z0-9\s]", " ", text)
    text = re.sub(r"\b(incorporated|corporation|company|limited|corp|inc|llc|ltd|co)\b", " ", text)
    return re.sub(r"\s+", " ", text).strip()


STATUS_CANONICAL = {
    "A": "active",
    "C": "cancelled",
    "E": "expired",
    "L": "pending",
    "P": "cancelled",
    "T": "terminated",
    "X": "pending_termination",
}


def license_valid_to(status: str, cancellation: date | None, expired: date | None) -> date | None:
    if status in {"C", "T", "P"}:
        return cancellation
    if status == "E":
        return expired
    return None


def write_event(
    session: Session,
    *,
    entity_id: UUID,
    event_kind: str,
    occurred_at: datetime,
    provenance_id: UUID,
    description: str | None = None,
    attrs: dict | None = None,
) -> UUID:
    """One current event per entity. An unchanged payload is not written again."""
    payload = attrs or {}
    current = all_(
        session,
        """
        SELECT version_id, event_kind, description, attrs
          FROM canonical.event_v
         WHERE entity_id = :entity AND superseded_at IS NULL
         ORDER BY recorded_at
        """,
        entity=entity_id,
    )
    if (
        len(current) == 1
        and current[0]["event_kind"] == event_kind
        and current[0]["description"] == description
        and _same_payload(current[0].get("attrs"), payload)
    ):
        return current[0]["version_id"]
    if current:
        exec_(
            session,
            """
            UPDATE canonical.event_v
               SET superseded_at = now()
             WHERE entity_id = :entity AND superseded_at IS NULL
            """,
            entity=entity_id,
        )
    version_id = uuid4()
    exec_(
        session,
        """
        INSERT INTO canonical.event_v (
            version_id, entity_id, event_kind, occurred_at, description, attrs,
            valid_from, recorded_at, provenance_id
        ) VALUES (
            :version, :entity, :kind, :occurred, :description, CAST(:attrs AS jsonb),
            :valid_from, :recorded, :prov
        )
        """,
        version=version_id,
        entity=entity_id,
        kind=event_kind,
        occurred=occurred_at,
        description=description,
        attrs=json.dumps(payload),
        valid_from=occurred_at,
        recorded=_now(),
        prov=provenance_id,
    )
    link_evidence(session, "canonical.event_v", version_id, provenance_id)
    return version_id


def write_asset(
    session: Session,
    *,
    entity_id: UUID,
    asset_kind: str,
    name: str | None,
    provenance_id: UUID,
    valid_from: datetime,
    location: dict | None = None,
    attrs: dict | None = None,
) -> UUID:
    current = first(
        session,
        "SELECT version_id FROM canonical.asset_v WHERE entity_id = :entity AND superseded_at IS NULL",
        entity=entity_id,
    )
    if current:
        return current["version_id"]
    version_id = uuid4()
    exec_(
        session,
        """
        INSERT INTO canonical.asset_v (
            version_id, entity_id, asset_kind, name, location, attrs, valid_from, recorded_at, provenance_id
        ) VALUES (
            :version, :entity, :kind, :name, CAST(:location AS jsonb), CAST(:attrs AS jsonb),
            :valid_from, :recorded, :prov
        )
        """,
        version=version_id,
        entity=entity_id,
        kind=asset_kind,
        name=name,
        location=json.dumps(location) if location is not None else None,
        attrs=json.dumps(attrs or {}),
        valid_from=valid_from,
        recorded=_now(),
        prov=provenance_id,
    )
    link_evidence(session, "canonical.asset_v", version_id, provenance_id)
    return version_id


def write_spectrum(
    session: Session,
    *,
    entity_id: UUID,
    provenance_id: UUID,
    valid_from: datetime,
    freq_low_hz: float | None,
    freq_high_hz: float | None,
    attrs: dict | None = None,
) -> UUID:
    current = first(
        session,
        """
        SELECT version_id FROM canonical.spectrum_assignment_v
         WHERE entity_id = :entity AND superseded_at IS NULL
        """,
        entity=entity_id,
    )
    if current:
        return current["version_id"]
    version_id = uuid4()
    exec_(
        session,
        """
        INSERT INTO canonical.spectrum_assignment_v (
            version_id, entity_id, freq_low_hz, freq_high_hz, attrs, valid_from, recorded_at, provenance_id
        ) VALUES (
            :version, :entity, :low, :high, CAST(:attrs AS jsonb), :valid_from, :recorded, :prov
        )
        """,
        version=version_id,
        entity=entity_id,
        low=freq_low_hz,
        high=freq_high_hz,
        attrs=json.dumps(attrs or {}),
        valid_from=valid_from,
        recorded=_now(),
        prov=provenance_id,
    )
    link_evidence(session, "canonical.spectrum_assignment_v", version_id, provenance_id)
    return version_id


def write_auction_bid(
    session: Session,
    *,
    entity_id: UUID,
    provenance_id: UUID,
    valid_from: datetime,
    auction_id: str,
    stage: str,
    bidder_name: str,
    amount: str | None,
    currency: str | None,
    round_name: str | None,
    band_or_lot: str | None,
    redacted: bool,
    source_columns: dict | None = None,
    attrs: dict | None = None,
) -> UUID:
    """One current bid per entity. A second load of the same bid inserts nothing."""
    current = first(
        session,
        """
        SELECT version_id FROM canonical.auction_bid_v
         WHERE entity_id = :entity AND superseded_at IS NULL
        """,
        entity=entity_id,
    )
    if current:
        return current["version_id"]
    version_id = uuid4()
    exec_(
        session,
        """
        INSERT INTO canonical.auction_bid_v (
            version_id, entity_id, auction_id, stage, round, bidder_name, amount, currency,
            band_or_lot, redacted, source_columns, attrs, valid_from, recorded_at, provenance_id
        ) VALUES (
            :version, :entity, :auction, :stage, :round, :bidder, CAST(:amount AS numeric), :currency,
            :band, :redacted, CAST(:columns AS jsonb), CAST(:attrs AS jsonb),
            :valid_from, :recorded, :prov
        )
        """,
        version=version_id,
        entity=entity_id,
        auction=auction_id,
        stage=stage,
        round=round_name,
        bidder=bidder_name,
        amount=amount,
        currency=currency,
        band=band_or_lot,
        redacted=redacted,
        columns=json.dumps(source_columns or {}),
        attrs=json.dumps(attrs or {}),
        valid_from=valid_from,
        recorded=_now(),
        prov=provenance_id,
    )
    link_evidence(session, "canonical.auction_bid_v", version_id, provenance_id)
    return version_id


def write_extracted(
    session: Session,
    *,
    source_record_id: int,
    spec_artifact_id: UUID,
    entity: str,
    fields: dict,
    pii_fields: list[str] | None = None,
) -> None:
    exec_(
        session,
        """
        INSERT INTO extracted.extracted_record (
            source_record_id, spec_artifact_id, entity, fields, pii_fields, parse_status
        ) VALUES (
            :record, :spec, :entity, CAST(:fields AS jsonb), :pii, 'ok'
        )
        ON CONFLICT (source_record_id, spec_artifact_id) DO NOTHING
        """,
        record=source_record_id,
        spec=spec_artifact_id,
        entity=entity,
        fields=json.dumps(fields),
        pii=pii_fields or [],
    )


ECFS_FILING_KIND = {
    "COMMENT": "comment",
    "REPLY": "reply",
    "NOTICE": "ex_parte",
    "LETTER": "letter",
    "ORDER": "order",
    "COMPLAINT": "other",
    "PETITION": "other",
    "ERRATA": "other",
    "OTHER": "other",
}
