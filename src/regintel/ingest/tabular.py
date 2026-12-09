"""Load a header-row table into the shared concepts named by the spec.

The engine does not know which source the file came from. Columns, identifiers,
and relationships are the spec's mapping. A zip is opened only when the body
is a zip; an HTML page at the file URL is a gap, not a table.
"""

from __future__ import annotations

import csv
import hashlib
import importlib
import io
import json
import re
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlparse
from uuid import UUID, uuid4

from sqlalchemy.orm import Session

from regintel.config import Settings
from regintel.connectors.targets import substitute
from regintel.db import all_, exec_, first
from regintel.fetch.http import FetchResponse
from regintel.fetch.ledger import plan_item
from regintel.fetch.store import store_for
from regintel.ingest.canonical import (
    add_identifier,
    ensure_entity,
    ensure_raw_object,
    find_by_identifier,
    insert_provenance,
    insert_source_record_ex,
    link_evidence,
    link_relationship,
    normalize_name,
    write_asset,
    write_auction_bid,
    write_authorization,
    write_event,
    write_filing,
    write_party,
    write_proceeding,
    write_spectrum,
)
from regintel.runtime.ingest_shared import _finish_ingest, _ingest_run, log_fetch, write_coverage
from regintel.runtime.platform import PlatformIds
from regintel.workflow.engine import ensure_checkpoint, save_checkpoint

_TOKEN = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
_DEFAULT_FROM = datetime(1970, 1, 1, tzinfo=UTC)

_PARTY_KINDS = {"person", "organization", "government_body", "unknown"}
_AUTH_SUBTYPES = {
    "license",
    "special_temporary_authority",
    "registration",
    "lease",
    "permit",
    "grant",
    "other",
}
_FILING_KINDS = {
    "application",
    "comment",
    "reply",
    "ex_parte",
    "pleading",
    "letter",
    "notice",
    "order",
    "other",
}
_ASSET_KINDS = {
    "radio_station",
    "fixed_link",
    "earth_station",
    "space_station",
    "submarine_cable",
    "experiment",
    "other",
}
_DATE_FIELDS = {"valid_from", "valid_to", "opened_at", "occurred_at", "received_at", "disseminated_at"}
_FLOAT_FIELDS = {"freq_low_hz", "freq_high_hz"}
_PARTY_FIELDS = {"display_name", "name", "party_kind"}
_AUTH_FIELDS = {"subtype", "service", "status", "source_status", "valid_from", "valid_to"}
_PROCEEDING_FIELDS = {"title", "status", "opened_at", "valid_from"}
_FILING_FIELDS = {"filing_kind", "status", "received_at", "disseminated_at", "valid_from"}
_EVENT_FIELDS = {"event_kind", "occurred_at", "description", "valid_from"}
_SPECTRUM_FIELDS = {"freq_low_hz", "freq_high_hz", "valid_from"}
_ASSET_FIELDS = {"asset_kind", "name", "valid_from"}
_AUCTION_BID_FIELDS = {
    "auction_id",
    "stage",
    "round",
    "bidder_name",
    "amount",
    "currency",
    "band_or_lot",
    "redacted",
    "source_columns",
    "valid_from",
}


def table_from_bytes(
    body: bytes, spec: dict, *, content_type: str = "", file_entry: dict | None = None
) -> dict:
    """Parse one CSV, or the first matching member of a zip. HTML is not a table.

    A spec may name parse.parser when the file is not a header row (a notice
    PDF, for example). The module returns the rows. The mapping stays in the spec.
    """
    media = (content_type or "").split(";")[0].strip().lower()
    if not body:
        return {"ok": False, "rows": [], "reason": "empty_body", "content_type": media, "reported": 0}
    if _parser_name(spec) and not _looks_like_html(body) and "html" not in media:
        try:
            rows = _parser_rows(body, spec, file_entry)
        except (KeyError, ValueError, UnicodeError) as exc:
            return {
                "ok": False,
                "rows": [],
                "reason": "parse_error",
                "content_type": media,
                "reported": 0,
                "detail": str(exc),
            }
        return {
            "ok": True,
            "rows": rows,
            "reason": None,
            "content_type": media or ("application/pdf" if body.startswith(b"%PDF") else "text/plain"),
            "reported": len(rows),
            "member": None,
        }
    if "html" in media or _looks_like_html(body):
        reason = "captcha" if _challenge(body) else "unexpected_media"
        return {
            "ok": False,
            "rows": [],
            "reason": reason,
            "content_type": media or "text/html",
            "reported": 0,
        }
    member = None
    payload = body
    archive = str((file_entry or {}).get("archive") or _archive(spec))
    if archive == "zip" or body[:2] == b"PK":
        try:
            payload, member = _zip_member(body, spec, file_entry)
        except (zipfile.BadZipFile, ValueError) as exc:
            return {
                "ok": False,
                "rows": [],
                "reason": "bad_archive",
                "content_type": media,
                "reported": 0,
                "detail": str(exc),
            }
        if _looks_like_html(payload):
            return {
                "ok": False,
                "rows": [],
                "reason": "unexpected_media",
                "content_type": media,
                "reported": 0,
                "member": member,
            }
    try:
        rows = _csv_rows(payload, spec)
    except csv.Error as exc:
        return {
            "ok": False,
            "rows": [],
            "reason": "parse_error",
            "content_type": media,
            "reported": 0,
            "detail": str(exc),
        }
    return {
        "ok": True,
        "rows": rows,
        "reason": None,
        "content_type": media or "text/csv",
        "reported": len(rows),
        "member": member,
    }


OBTAINED_VIA = frozenset({"http_get", "browser_download", "manual"})


def ingest_obtained_file(
    session: Session,
    settings: Settings,
    platform: PlatformIds,
    spec: dict,
    run_id: UUID,
    path: str,
    source_url: str,
    obtained_via: str,
) -> dict:
    """Load a file a person already saved, through this spec's parser and mapping.

    The original URL is the locator. The bytes are stored under their sha256.
    A second call with the same sha and natural keys inserts nothing.
    """
    if spec.get("fetch", {}).get("template") != "tabular_file":
        return {"ok": False, "reason": "obtained file import is for tabular_file specs", "records": 0}
    if obtained_via not in OBTAINED_VIA:
        return {"ok": False, "reason": "obtained_via must be http_get, browser_download, or manual", "records": 0}
    if not str(source_url).startswith("http"):
        return {"ok": False, "reason": "source_url must be the original http(s) URL", "records": 0}
    file_path = Path(path)
    if not file_path.is_file():
        return {"ok": False, "reason": "missing_file", "records": 0, "path": str(file_path)}
    body = file_path.read_bytes()
    if not body:
        return {"ok": False, "reason": "empty_file", "records": 0, "path": str(file_path)}
    entry = next((item for item in _file_entries(spec) if str(item.get("url") or "") == source_url), None)
    parsed = table_from_bytes(body, spec, file_entry=entry)
    if not parsed.get("ok"):
        return {
            "ok": False,
            "reason": parsed.get("reason") or "parse_error",
            "detail": parsed.get("detail"),
            "records": 0,
            "reported": 0,
        }
    sha = hashlib.sha256(body).hexdigest()
    egress = settings.egress if settings.egress in _EGRESS else "other"
    parsed["body"] = body
    parsed["url"] = source_url
    parsed["http_status"] = None
    parsed["sha256"] = sha
    parsed["content_type"] = parsed.get("content_type") or _header_type({}, body)
    parsed["record"] = str((entry or {}).get("record") or "")
    parsed["archived_copy"] = bool((entry or {}).get("archived_copy"))
    capture = {"url": source_url, "sha256": sha, "obtained_via": obtained_via, "egress": egress}
    if parsed["archived_copy"]:
        capture["archived_copy"] = True
    detail = ingest_tabular(session, settings, platform, spec, run_id, prepared=parsed, capture=capture)
    detail["sha256"] = sha
    detail["obtained_via"] = obtained_via
    detail["egress"] = egress
    detail["url"] = source_url
    return detail


def ingest_tabular(
    session: Session,
    settings: Settings,
    platform: PlatformIds,
    spec: dict,
    run_id: UUID,
    *,
    limit: int | None = None,
    transport=None,
    prepared: dict | None = None,
    capture: dict | None = None,
) -> dict:
    """Store the spec's table and map each row onto the shared concepts."""
    source_key = spec["source"]["key"]
    scope_key = spec["scope"]["key"]
    source_id = platform.sources[source_key]
    params = {str(key): str(value) for key, value in (spec.get("_params") or {}).items()}
    loaded = prepared if prepared is not None else load_table(spec, settings, transport=transport)
    version_id = platform.versions[scope_key]
    ingest_id = _ingest_run(session, version_id, run_id)
    gaps: list[dict] = []
    if not loaded["ok"]:
        if loaded.get("http_status"):
            _observe(session, source_id, settings.egress, loaded)
        gaps.append(
            {
                "what": loaded.get("url") or "table",
                "why": loaded.get("reason"),
                "host": _host(str(loaded.get("url") or "")),
                "http_status": loaded.get("http_status"),
            }
        )
        _record_run(session, settings, run_id, source_id, scope_key, loaded, 0, gaps)
        _finish_ingest(session, ingest_id, {"records": 0, "reason": loaded.get("reason")})
        return {
            "ok": False,
            "records": 0,
            "created": 0,
            "skipped": 0,
            "reported": 0,
            "reason": loaded.get("reason"),
            "url": loaded.get("url"),
            "http_status": loaded.get("http_status"),
            "content_type": loaded.get("content_type"),
            "gaps": gaps,
        }

    parts = _stored_parts(session, settings, source_id, loaded, capture)
    if capture is not None and parts:
        capture = {**capture, "sha256": parts[0]["digest"]}
    cap = _cap(spec, settings, limit)
    parser_version = _parser_version(spec)
    home = _home_authority(session, source_id)
    file_ids: dict[str, UUID] = {}
    walked = 0
    created_n = 0
    skipped_n = 0
    planned = 0
    planned_rows: list[tuple[int, dict, dict, dict, str, str]] = []
    for index, row in enumerate(loaded["rows"]):
        if cap is not None and len(planned_rows) >= cap:
            break
        part = _part_at(parts, index)
        row_mapping = _mapping_for(spec, str(part.get("record") or ""))
        natural = row_mapping.get("natural_key") or (spec.get("mapping") or {}).get("natural_key") or "{row}"
        record_type = (
            row_mapping.get("record_type")
            or ((spec.get("records") or [{}])[0].get("name") or "row")
        )
        mapped = _apply_aliases(row, spec)
        key = _fill(str(natural), row, params) or f"row:{index + 1}"
        planned_rows.append((index, row, mapped, row_mapping, str(record_type), key))
    if not planned_rows:
        empty = _empty_tabular_file(
            session,
            settings,
            source_id,
            scope_key,
            run_id,
            ingest_id,
            loaded,
            params,
            gaps,
        )
        if empty is not None:
            return empty
    keys_by_type: dict[str, set[str]] = {}
    for _index, _row, _mapped, _row_mapping, record_type, key in planned_rows:
        keys_by_type.setdefault(record_type, set()).add(key)
    file_urls = {str(part.get("url") or "") for part in parts if part.get("url")}
    for record_type, keys in keys_by_type.items():
        _retire_stale_parses(
            session,
            source_id,
            record_type,
            parser_version,
            keys,
            auction=str(params.get("auction") or ""),
            urls=file_urls,
        )
    for index, row, mapped, row_mapping, record_type, key in planned_rows:
        walked += 1
        raw = json.dumps(row, sort_keys=True, ensure_ascii=False)
        stored_version = _stored_parser_version(session, source_id, record_type, key)
        part = _part_at(parts, index)
        digest = part["digest"]
        locator = {
            "url": part["url"],
            "row": index + 1 - int(part["start"]),
            "member": part.get("member"),
            "parser_version": parser_version,
        }
        if capture:
            locator.update(
                {
                    "sha256": capture["sha256"],
                    "obtained_via": capture["obtained_via"],
                    "egress": capture["egress"],
                }
            )
        record_id, created = insert_source_record_ex(
            session,
            source_id=source_id,
            ingest_run_id=ingest_id,
            raw_sha=digest,
            locator=locator,
            record_type=record_type,
            natural_key=key,
            raw=raw,
        )
        if not created and stored_version >= parser_version:
            skipped_n += 1
            continue
        if not created:
            _stamp_parser_version(session, record_id, parser_version)
        created_n += 1
        row_capture = dict(capture or {})
        if part.get("archived_copy"):
            row_capture["archived_copy"] = True
        provenance_id = insert_provenance(
            session,
            source_id=source_id,
            source_record_id=record_id,
            method="template_tabular",
            source_identifier=key,
            integration_version_id=version_id,
            capture=row_capture or None,
        )
        row_ids = _write_entities(
            session,
            spec,
            mapped,
            params,
            provenance_id,
            file_ids,
            first_row=not file_ids,
            jurisdiction=home["jurisdiction_code"],
            authority_id=home["authority_id"],
            mapping=row_mapping,
        )
        planned += _plan_attachments(session, spec, scope_key, row, record_id, key)
        _write_relationships(
            session, spec, mapped, params, provenance_id, {**file_ids, **row_ids}, mapping=row_mapping
        )
    _record_run(
        session,
        settings,
        run_id,
        source_id,
        scope_key,
        loaded,
        walked,
        gaps,
        capped=cap is not None and walked < loaded["reported"],
    )
    if capture is not None:
        _observe(
            session,
            source_id,
            str(capture["egress"]),
            {**loaded, "ok": True},
            obtained_via=str(capture["obtained_via"]),
            sha=str(capture["sha256"]),
        )
        _supersede_gaps(
            session,
            source_id,
            scope_key,
            str(capture["url"]),
            str(capture["sha256"]),
            str(capture["obtained_via"]),
        )
    _finish_ingest(
        session,
        ingest_id,
        {
            "records": walked,
            "reported": loaded["reported"],
            "attachments_planned": planned,
            "created": created_n,
        },
    )
    filled = fill_declared_price_currency(session, spec, source_id)
    return {
        "ok": True,
        "records": walked,
        "created": created_n,
        "skipped": skipped_n,
        "reported": loaded["reported"],
        "attachments_planned": planned,
        "currency_filled": filled,
        "capped": cap is not None and walked < int(loaded["reported"]),
    }


def load_table(spec: dict, settings: Settings, *, transport=None) -> dict:
    """Read every declared file, or GET each one when live HTTP is on.

    One file returns the same shape as before. Several files are one row list,
    and `parts` records which rows came from which bytes.
    """
    entries = _file_entries(spec)
    if not entries:
        if settings.live_http:
            return {"ok": False, "rows": [], "reason": "missing_file_url", "reported": 0, "body": b"", "url": ""}
        return {"ok": False, "rows": [], "reason": "missing_fixture", "reported": 0, "body": b"", "url": ""}
    loaded = [
        _load_live_entry(spec, entry, transport) if settings.live_http else _load_fixture_entry(spec, settings, entry)
        for entry in entries
    ]
    return _merge_loaded(loaded)


def _file_entries(spec: dict) -> list[dict]:
    files = (spec.get("fetch") or {}).get("files") or []
    if files:
        return [dict(item) for item in files]
    rel = (spec.get("fixtures") or {}).get("file")
    if rel:
        return [{"role": "full", "url": "", "fixture": rel}]
    return []


def _fixture_rel(spec: dict, entry: dict) -> str:
    return str(entry.get("fixture") or (spec.get("fixtures") or {}).get("file") or "")


def _load_fixture(spec: dict, settings: Settings) -> dict:
    entries = _file_entries(spec)
    if not entries:
        return {"ok": False, "rows": [], "reason": "missing_fixture", "reported": 0, "body": b"", "url": ""}
    return _merge_loaded([_load_fixture_entry(spec, settings, entry) for entry in entries])


def _load_fixture_entry(spec: dict, settings: Settings, entry: dict) -> dict:
    rel = _fixture_rel(spec, entry)
    if not rel:
        return {"ok": False, "rows": [], "reason": "missing_fixture", "reported": 0, "body": b"", "url": ""}
    path = settings.fixtures_dir / rel
    if not path.is_file():
        return {
            "ok": False,
            "rows": [],
            "reason": "missing_fixture",
            "reported": 0,
            "body": b"",
            "url": path.as_uri(),
        }
    body = path.read_bytes()
    parsed = table_from_bytes(body, spec, file_entry=entry)
    parsed["body"] = body
    parsed["url"] = str(entry.get("url") or path.as_uri())
    parsed["http_status"] = 200
    parsed["record"] = str(entry.get("record") or "")
    parsed["archived_copy"] = bool(entry.get("archived_copy"))
    return parsed


def _load_live(spec: dict, transport) -> dict:
    entries = _file_entries(spec)
    if not entries:
        return {"ok": False, "rows": [], "reason": "missing_file_url", "reported": 0, "body": b"", "url": ""}
    return _merge_loaded([_load_live_entry(spec, entry, transport) for entry in entries])


def _stored_parts(session, settings: Settings, source_id: UUID, loaded: dict, capture: dict | None) -> list[dict]:
    """Store each file once. A single-file load has one part covering every row."""
    raw_parts = loaded.get("parts")
    if not raw_parts:
        raw_parts = [
            {
                "body": loaded.get("body") or b"",
                "url": loaded.get("url") or "",
                "content_type": loaded.get("content_type") or "",
                "http_status": loaded.get("http_status"),
                "member": loaded.get("member"),
                "record": loaded.get("record") or "",
                "archived_copy": bool(loaded.get("archived_copy")),
                "start": 0,
                "end": len(loaded.get("rows") or []),
            }
        ]
    stored: list[dict] = []
    for part in raw_parts:
        body = part.get("body") or b""
        media = part.get("content_type") or "text/csv"
        digest, uri = store_for(settings).put(body, media)
        ensure_raw_object(session, digest, uri, len(body), media)
        if capture is None:
            log_fetch(
                session,
                source_id=source_id,
                url=str(part.get("url") or ""),
                method="GET",
                fetch_mode="http",
                fetched_at=datetime.now(UTC),
                sha=digest,
                from_cache=not settings.live_http,
                http_status=int(part.get("http_status") or 200),
                byte_size=len(body),
            )
        stored.append({**part, "digest": digest})
    return stored


def _part_at(parts: list[dict], index: int) -> dict:
    for part in parts:
        if int(part["start"]) <= index < int(part["end"]):
            return part
    return parts[-1]


def _merge_loaded(loaded: list[dict]) -> dict:
    """One file is returned as it was. A later failure discards earlier rows."""
    if len(loaded) == 1:
        return loaded[0]
    failed = next((item for item in loaded if not item.get("ok")), None)
    if failed is not None:
        return failed
    rows: list[dict] = []
    parts: list[dict] = []
    for item in loaded:
        start = len(rows)
        rows.extend(item.get("rows") or [])
        parts.append(
            {
                "body": item.get("body") or b"",
                "url": item.get("url") or "",
                "content_type": item.get("content_type") or "",
                "http_status": item.get("http_status"),
                "member": item.get("member"),
                "record": item.get("record") or "",
                "archived_copy": bool(item.get("archived_copy")),
                "start": start,
                "end": len(rows),
            }
        )
    first = loaded[0]
    return {
        "ok": True,
        "rows": rows,
        "parts": parts,
        "reported": len(rows),
        "body": first.get("body") or b"",
        "url": first.get("url") or "",
        "content_type": first.get("content_type"),
        "http_status": first.get("http_status") or 200,
        "reason": None,
    }


def _load_live_entry(spec: dict, entry: dict, transport) -> dict:
    url = str(entry.get("url") or "")
    if not url:
        return {"ok": False, "rows": [], "reason": "missing_file_url", "reported": 0, "body": b"", "url": ""}
    response = _get(url, transport)
    media = _header_type(response.headers, response.body or b"")
    if response.status == 429:
        return {
            "ok": False,
            "rows": [],
            "reason": "rate_limited",
            "reported": 0,
            "body": response.body or b"",
            "url": url,
            "http_status": 429,
            "content_type": media,
            "retry_after": (response.headers or {}).get("Retry-After")
            or (response.headers or {}).get("retry-after"),
        }
    from regintel.fetch.http import access_block

    outcome = access_block(response.status, dict(response.headers or {}), response.body or b"")
    if outcome or response.status >= 400:
        return {
            "ok": False,
            "rows": [],
            "reason": "captcha" if outcome == "captcha" else "http_status",
            "reported": 0,
            "body": response.body or b"",
            "url": url,
            "http_status": response.status,
            "content_type": media,
        }
    parsed = table_from_bytes(response.body or b"", spec, content_type=media, file_entry=entry)
    parsed["body"] = response.body or b""
    parsed["url"] = url
    parsed["http_status"] = response.status
    parsed["record"] = str(entry.get("record") or "")
    parsed["archived_copy"] = bool(entry.get("archived_copy"))
    return parsed


def _get(url: str, transport) -> FetchResponse:
    if transport is not None:
        return transport(url)
    import httpx

    response = httpx.get(url, timeout=60.0, follow_redirects=True)
    return FetchResponse(response.status_code, dict(response.headers), response.content, str(response.url))


def _write_entities(
    session,
    spec,
    row,
    params,
    provenance_id,
    file_ids,
    *,
    first_row: bool,
    jurisdiction: str = "US",
    authority_id: UUID | None = None,
    mapping: dict | None = None,
) -> dict[str, UUID]:
    written: dict[str, UUID] = {}
    chosen = mapping if mapping is not None else (spec.get("mapping") or {})
    for entity in chosen.get("entities") or []:
        concept = entity.get("concept")
        origin = entity.get("from") or "row"
        if origin == "file":
            if not first_row:
                continue
            if concept in file_ids:
                continue
        elif entity.get("when") and not _resolve(str(entity["when"]), row, params):
            continue
        rules = _rules(entity, row, params)
        event_key = _event_natural_key(entity, row, params)
        if concept == "Event" and event_key:
            rules["attrs"] = {**rules["attrs"], "event_key": event_key}
        entity_id = _entity_for(
            session,
            entity,
            rules,
            params,
            row,
            provenance_id,
            jurisdiction=jurisdiction,
            authority_id=authority_id,
        )
        if entity_id is None:
            continue
        _write_concept(session, concept, entity, rules, entity_id, provenance_id)
        if origin == "file":
            file_ids[concept] = entity_id
        else:
            written[concept] = entity_id
    return written


def _write_concept(session, concept, entity, rules, entity_id, provenance_id) -> None:
    valid_from = rules.get("valid_from") or _DEFAULT_FROM
    attrs = rules["attrs"]
    if concept == "Party":
        name = rules.get("display_name") or rules.get("name") or ""
        if not name:
            return
        kind = rules.get("party_kind") or "organization"
        if kind not in _PARTY_KINDS:
            attrs = {**attrs, "source_party_kind": kind}
            kind = "unknown"
        write_party(
            session,
            entity_id=entity_id,
            party_kind=kind,
            display_name=name,
            normalized_name=normalize_name(name),
            provenance_id=provenance_id,
            valid_from=valid_from,
            attrs=attrs,
        )
        return
    if concept == "Authorization":
        subtype = entity.get("subtype") or rules.get("subtype") or "license"
        if subtype not in _AUTH_SUBTYPES:
            attrs = {**attrs, "source_subtype": subtype}
            subtype = "other"
        write_authorization(
            session,
            entity_id=entity_id,
            subtype=subtype,
            service=rules.get("service") or "",
            status=rules.get("status") or "granted",
            source_status=rules.get("source_status") or rules.get("status") or "granted",
            valid_from=valid_from,
            valid_to=rules.get("valid_to"),
            provenance_id=provenance_id,
            attrs=attrs,
        )
        return
    if concept == "Proceeding":
        title = rules.get("title") or ""
        if not title:
            return
        write_proceeding(
            session,
            entity_id=entity_id,
            title=title,
            provenance_id=provenance_id,
            valid_from=valid_from,
            opened_at=rules.get("opened_at"),
            status=rules.get("status"),
            attrs=attrs,
        )
        return
    if concept == "Filing":
        kind = rules.get("filing_kind") or "application"
        if kind not in _FILING_KINDS:
            attrs = {**attrs, "source_filing_kind": kind}
            kind = "other"
        write_filing(
            session,
            entity_id=entity_id,
            filing_kind=kind,
            provenance_id=provenance_id,
            valid_from=valid_from,
            received_at=rules.get("received_at"),
            disseminated_at=rules.get("disseminated_at"),
            status=rules.get("status"),
            attrs=attrs,
        )
        return
    if concept == "Event":
        occurred = rules.get("occurred_at") or valid_from
        write_event(
            session,
            entity_id=entity_id,
            event_kind=rules.get("event_kind") or "notice",
            occurred_at=occurred,
            provenance_id=provenance_id,
            description=rules.get("description"),
            attrs=attrs,
        )
        return
    if concept == "SpectrumAssignment":
        write_spectrum(
            session,
            entity_id=entity_id,
            provenance_id=provenance_id,
            valid_from=valid_from,
            freq_low_hz=rules.get("freq_low_hz"),
            freq_high_hz=rules.get("freq_high_hz"),
            attrs=attrs,
        )
        return
    if concept == "AuctionBid":
        write_auction_bid(
            session,
            entity_id=entity_id,
            provenance_id=provenance_id,
            valid_from=rules.get("valid_from") or valid_from,
            auction_id=str(rules.get("auction_id") or ""),
            stage=str(rules.get("stage") or ""),
            bidder_name=str(rules.get("bidder_name") or ""),
            amount=_amount_or_none(rules.get("amount")),
            currency=_blank(rules.get("currency")),
            round_name=_blank(rules.get("round")),
            band_or_lot=_blank(rules.get("band_or_lot")),
            redacted=_is_redacted(rules.get("redacted")),
            source_columns=_json_object(rules.get("source_columns")),
            attrs=attrs,
        )
        return
    if concept == "Asset":
        kind = rules.get("asset_kind") or "other"
        if kind not in _ASSET_KINDS:
            attrs = {**attrs, "source_asset_kind": kind}
            kind = "other"
        write_asset(
            session,
            entity_id=entity_id,
            asset_kind=kind,
            name=rules.get("name"),
            provenance_id=provenance_id,
            valid_from=valid_from,
            attrs=attrs,
        )


def _entity_for(
    session,
    entity,
    rules,
    params,
    row,
    provenance_id,
    *,
    jurisdiction: str = "US",
    authority_id: UUID | None = None,
) -> UUID | None:
    valid_from = rules.get("valid_from") or _DEFAULT_FROM
    event_key = _event_natural_key(entity, row, params)
    if str(entity.get("concept")) == "Event":
        reused = _reuse_event(session, provenance_id, rules, event_key)
        if reused is not None:
            _attach_event_key(session, reused, event_key, provenance_id, valid_from)
            return reused
    for item in entity.get("identifiers") or []:
        value = _identifier_value(item, row, params)
        scheme = item.get("scheme")
        if not value or not scheme:
            continue
        found = find_by_identifier(session, str(scheme), value)
        if found:
            return found
    created = ensure_entity(
        session, str(entity["concept"]), jurisdiction=jurisdiction or "US", authority_id=authority_id
    )
    for item in entity.get("identifiers") or []:
        value = _identifier_value(item, row, params)
        scheme = item.get("scheme")
        if value and scheme:
            add_identifier(session, created, str(scheme), value, provenance_id, valid_from)
    if not (entity.get("identifiers") or []):
        return created
    if any(_identifier_value(item, row, params) for item in entity.get("identifiers") or []):
        return created
    return None


def _event_natural_key(entity: dict, row: dict, params: dict) -> str:
    """source-agnostic key declared on the Event mapping, usually ``{auction}|kind``."""
    for item in entity.get("identifiers") or []:
        if str(item.get("scheme") or "") != "event.natural_key":
            continue
        return _identifier_value(item, row, params)
    return ""


def _reuse_event(session: Session, provenance_id: UUID, rules: dict, event_key: str) -> UUID | None:
    """The current event for this source, kind, and auction. Extra copies are merged.

    A load that does not skip the row used to call ensure_entity again, because
    an event had no identifier. The key is the spec's event.natural_key. Rows
    written before that key existed match on the auction id or the description.
    Relationships on a duplicate move onto the event that was recorded first.
    """
    from regintel.ingest.events import fold_event

    source = first(
        session,
        "SELECT source_id FROM evidence.provenance WHERE provenance_id = :id",
        id=provenance_id,
    )
    if source is None:
        return None
    attrs = rules.get("attrs") or {}
    auction = str(attrs.get("auction_id") or "") if isinstance(attrs, dict) else ""
    if not auction and "|" in event_key:
        auction = event_key.split("|", 1)[0]
    rows = all_(
        session,
        """
        SELECT e.entity_id
          FROM canonical.event_v e
          JOIN evidence.provenance p ON p.provenance_id = e.provenance_id
         WHERE e.superseded_at IS NULL
           AND p.source_id = :source
           AND e.event_kind = :kind
           AND (
                (:key <> '' AND e.attrs->>'event_key' = :key)
                OR (:key <> '' AND EXISTS (
                        SELECT 1 FROM canonical.identifier i
                         WHERE i.entity_id = e.entity_id
                           AND i.scheme = 'event.natural_key'
                           AND i.value = :key
                           AND i.superseded_at IS NULL
                   ))
                OR (:auction <> '' AND COALESCE(e.attrs->>'auction_id', '') = :auction)
                OR (:auction <> '' AND COALESCE(e.attrs->>'event_key', '') <> ''
                    AND split_part(e.attrs->>'event_key', '|', 1) = :auction)
                OR (:auction <> '' AND EXISTS (
                        SELECT 1 FROM canonical.identifier i
                         WHERE i.entity_id = e.entity_id
                           AND i.scheme = 'event.natural_key'
                           AND i.superseded_at IS NULL
                           AND split_part(i.value, '|', 1) = :auction
                   ))
                OR (
                    e.description IS NOT DISTINCT FROM :description
                    AND NOT EXISTS (
                        SELECT 1 FROM canonical.identifier i
                         WHERE i.entity_id = e.entity_id
                           AND i.scheme = 'event.natural_key'
                           AND i.superseded_at IS NULL
                           AND i.value <> :key
                    )
                )
           )
         ORDER BY e.recorded_at, e.entity_id
        """,
        source=source["source_id"],
        kind=rules.get("event_kind") or "notice",
        key=event_key,
        auction=auction,
        description=rules.get("description"),
    )
    if not rows:
        return None
    keep = rows[0]["entity_id"]
    for row in rows[1:]:
        extra = row["entity_id"]
        if extra == keep:
            continue
        fold_event(session, extra, keep)
    return keep


def _attach_event_key(session, entity_id: UUID, event_key: str, provenance_id: UUID, valid_from) -> None:
    if not event_key:
        return
    from regintel.ingest.canonical import add_identifier

    add_identifier(session, entity_id, "event.natural_key", event_key, provenance_id, valid_from)


def _identifier_value(item: dict, row: dict, params: dict) -> str:
    if item.get("column"):
        return _resolve(str(item["column"]), row, params)
    if item.get("param"):
        return str(params.get(str(item["param"]), "")).strip()
    if item.get("field"):
        return _resolve(str(item["field"]), row, params)
    if item.get("value"):
        return _resolve(str(item["value"]), row, params)
    return ""


def _rules(entity: dict, row: dict, params: dict) -> dict:
    known = {
        "Party": _PARTY_FIELDS,
        "Authorization": _AUTH_FIELDS,
        "Proceeding": _PROCEEDING_FIELDS,
        "Filing": _FILING_FIELDS,
        "Event": _EVENT_FIELDS,
        "SpectrumAssignment": _SPECTRUM_FIELDS,
        "Asset": _ASSET_FIELDS,
        "AuctionBid": _AUCTION_BID_FIELDS,
    }.get(entity.get("concept"), set())
    fields: dict = {}
    attrs: dict = {}
    for key, raw in (entity.get("rules") or {}).items():
        value = _resolve(str(raw), row, params)
        if key in _DATE_FIELDS:
            parsed = _as_datetime(value)
            if parsed is None:
                if value:
                    attrs[key] = value
                continue
            value = parsed
        elif key in _FLOAT_FIELDS:
            value = _as_float(value)
        if key in known:
            fields[key] = value
        elif value != "":
            attrs[key] = value
    fields["attrs"] = attrs
    return fields


def _write_relationships(
    session, spec, row, params, provenance_id, ids: dict[str, UUID], *, mapping: dict | None = None
) -> None:
    valid_from = _DEFAULT_FROM
    chosen = mapping if mapping is not None else (spec.get("mapping") or {})
    for link in chosen.get("relationships") or []:
        if link.get("when") and not _resolve(str(link["when"]), row, params):
            continue
        left = ids.get(str(link.get("from")))
        right = ids.get(str(link.get("to")))
        if left is None or right is None:
            continue
        link_relationship(
            session,
            rel_type=str(link["type"]),
            from_id=left,
            to_id=right,
            provenance_id=provenance_id,
            valid_from=valid_from,
        )


def _plan_attachments(session, spec, scope_key, row, record_id, natural_key) -> int:
    columns = ((spec.get("fetch") or {}).get("parse") or {}).get("attachment_columns") or []
    planned = 0
    for column in columns:
        url = str(row.get(column) or "").strip()
        if not url.startswith("http"):
            continue
        plan_item(
            session,
            scope_key=scope_key,
            url=url,
            filing_ref=natural_key,
            parent_record_id=record_id,
        )
        planned += 1
    return planned


def _record_run(
    session, settings, run_id, source_id, scope_key, loaded, walked, gaps, capped: bool = False
) -> None:
    mode = (
        settings.history_mode
        if settings.history_mode in {"sample", "full_history", "reachable_plus_gap_report"}
        else "sample"
    )
    checkpoint = ensure_checkpoint(
        session,
        run_id=run_id,
        source_id=source_id,
        scope_key=scope_key,
        mode=mode,
        sample_limit=loaded.get("reported"),
    )
    save_checkpoint(
        session,
        checkpoint,
        cursor={"url": loaded.get("url"), "reason": loaded.get("reason")},
        records_done=walked,
        status="capped" if capped else "completed",
        last_natural_key=None,
    )
    write_coverage(
        session,
        run_id=run_id,
        source_id=source_id,
        scope_key=scope_key,
        history_mode=mode,
        summary={
            "records_loaded": walked,
            "records_reported": loaded.get("reported") or 0,
            "attachments": {"total": 0, "downloaded": 0, "extracted": 0, "ocr": 0, "gaps": len(gaps)},
        },
        gaps=gaps,
    )
    exec_(
        session,
        """
        UPDATE workflow.workflow_run
           SET context = COALESCE(context, '{}'::jsonb) || CAST(:extra AS jsonb),
               updated_at = now()
         WHERE run_id = :id
        """,
        id=run_id,
        extra=json.dumps(
            {
                "source_reported": loaded.get("reported") or 0,
                "records_loaded": walked,
                "capped": capped,
            }
        ),
    )


def _cap(spec: dict, settings: Settings, limit: int | None) -> int | None:
    if limit is not None:
        return limit
    if settings.history_mode == "full_history":
        full = ((spec.get("fetch") or {}).get("limits") or {}).get("full")
        return int(full) if full is not None else None
    sample = ((spec.get("fetch") or {}).get("limits") or {}).get("sample")
    return int(sample) if sample is not None else None


def _archive(spec: dict) -> str:
    files = (spec.get("fetch") or {}).get("files") or []
    if not files:
        return "none"
    return str(files[0].get("archive") or "none")


def _zip_member(body: bytes, spec: dict, file_entry: dict | None = None) -> tuple[bytes, str]:
    files = (spec.get("fetch") or {}).get("files") or []
    pattern = str((file_entry or {}).get("member_pattern") or (files[0].get("member_pattern") if files else "") or "")
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        names = [name for name in archive.namelist() if not name.endswith("/")]
        if pattern:
            names = [name for name in names if re.search(pattern, name)]
        if not names:
            raise ValueError("no member matched")
        return archive.read(names[0]), names[0]


def _csv_rows(body: bytes, spec: dict) -> list[dict]:
    parse = (spec.get("fetch") or {}).get("parse") or {}
    text = body.decode(parse.get("encoding") or "utf-8-sig")
    delimiter = parse.get("delimiter") or ","
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    rows = []
    for raw in reader:
        rows.append({str(key): (value or "").strip() for key, value in raw.items() if key})
    return rows


_PARSER_NAME = re.compile(r"^[a-z][a-z0-9_]*$")
_EGRESS = {"box", "webfetch", "vm", "browser", "other"}


_FACT_TABLES = (
    "canonical.authorization_v",
    "canonical.party_v",
    "canonical.spectrum_assignment_v",
    "canonical.event_v",
    "canonical.proceeding_v",
    "canonical.filing_v",
    "canonical.auction_bid_v",
    "graph.relationship_v",
)


def _parser_version(spec: dict) -> int:
    raw = ((spec.get("fetch") or {}).get("parse") or {}).get("version") or 1
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        return 1


def _stored_parser_version(session: Session, source_id: UUID, record_type: str, natural_key: str) -> int:
    row = first(
        session,
        """
        SELECT COALESCE((locator->>'parser_version')::int, 0) AS version
          FROM raw.source_record
         WHERE source_id = :source AND record_type = :rtype AND natural_key = :key
         ORDER BY source_record_id DESC
         LIMIT 1
        """,
        source=source_id,
        rtype=record_type,
        key=natural_key,
    )
    return int(row["version"]) if row else 0


def _stamp_parser_version(session: Session, record_id: int, version: int) -> None:
    exec_(
        session,
        """
        UPDATE raw.source_record
           SET locator = COALESCE(locator, '{}'::jsonb) || CAST(:extra AS jsonb)
         WHERE source_record_id = :id
        """,
        id=record_id,
        extra=json.dumps({"parser_version": version}),
    )


def _retire_stale_parses(
    session: Session,
    source_id: UUID,
    record_type: str,
    version: int,
    keep: set[str],
    *,
    auction: str = "",
    urls: set[str] | None = None,
) -> None:
    """Supersede older facts from this file or auction whose keys the new parse omits.

    Another auction of the same source is left alone. The version on a record
    that this parse did not read is left as it was, so importing that record's
    own file still rewrites it.
    """
    file_urls = {url for url in (urls or set()) if url}
    rows = all_(
        session,
        """
        SELECT source_record_id, natural_key, locator,
               COALESCE((locator->>'parser_version')::int, 0) AS version
          FROM raw.source_record
         WHERE source_id = :source AND record_type = :rtype
        """,
        source=source_id,
        rtype=record_type,
    )
    for row in rows:
        if int(row["version"]) >= version or str(row["natural_key"]) in keep:
            continue
        if not _same_parse_scope(row, auction, file_urls):
            continue
        _supersede_record_facts(session, int(row["source_record_id"]))


def _same_parse_scope(row, auction: str, urls: set[str]) -> bool:
    """True when this stored row came from the file or auction now being parsed."""
    key = str(row.get("natural_key") or "")
    if auction and (key == auction or key.startswith(auction + ":")):
        return True
    locator = row.get("locator") or {}
    if isinstance(locator, str):
        locator = json.loads(locator)
    url = str((locator or {}).get("url") or "")
    return bool(url and url in urls)


def _empty_tabular_file(
    session,
    settings,
    source_id: UUID,
    scope_key: str,
    run_id: UUID,
    ingest_id: UUID,
    loaded: dict,
    params: dict,
    gaps: list[dict],
) -> dict | None:
    """A results file with no rows. A spectrum access licence attaches to the award.

    Any other PDF that the award parser does not read is unsupported_format.
    A notice that is supposed to contribute no rows, such as a bidding notice,
    stays a successful empty load.
    """
    body = loaded.get("body") or b""
    record = str(loaded.get("record") or "")
    text = _body_text(body) if body else ""
    licence = None
    if text:
        from regintel.connectors.parsers.ofcom_auction import spectrum_access_licence

        licence = spectrum_access_licence(text)
    if licence:
        attached = _attach_licence_pdf(
            session,
            settings,
            source_id,
            scope_key,
            run_id,
            body,
            str(loaded.get("url") or ""),
            str(params.get("auction") or ""),
            licence,
        )
        if attached:
            _record_run(session, settings, run_id, source_id, scope_key, loaded, 0, gaps)
            _finish_ingest(session, ingest_id, {"records": 0, "attached": 1})
            return {
                "ok": True,
                "records": 0,
                "created": 0,
                "skipped": 0,
                "reported": 0,
                "attached": 1,
                "document_version_id": attached,
                "url": loaded.get("url"),
                "content_type": loaded.get("content_type"),
                "gaps": gaps,
            }
        gaps.append(
            {
                "what": loaded.get("url") or "licence",
                "why": "unsupported_format",
                "host": _host(str(loaded.get("url") or "")),
            }
        )
        loaded = {**loaded, "reason": "unsupported_format"}
        _record_run(session, settings, run_id, source_id, scope_key, loaded, 0, gaps)
        _finish_ingest(session, ingest_id, {"records": 0, "reason": "unsupported_format"})
        return {
            "ok": False,
            "records": 0,
            "created": 0,
            "skipped": 0,
            "reported": 0,
            "reason": "unsupported_format",
            "url": loaded.get("url"),
            "content_type": loaded.get("content_type"),
            "gaps": gaps,
        }
    if body.startswith(b"%PDF") and record in {"", "licence_block"}:
        gaps.append(
            {
                "what": loaded.get("url") or "table",
                "why": "unsupported_format",
                "host": _host(str(loaded.get("url") or "")),
            }
        )
        loaded = {**loaded, "reason": "unsupported_format"}
        _record_run(session, settings, run_id, source_id, scope_key, loaded, 0, gaps)
        _finish_ingest(session, ingest_id, {"records": 0, "reason": "unsupported_format"})
        return {
            "ok": False,
            "records": 0,
            "created": 0,
            "skipped": 0,
            "reported": 0,
            "reason": "unsupported_format",
            "url": loaded.get("url"),
            "content_type": loaded.get("content_type"),
            "gaps": gaps,
        }
    return None


def _attach_licence_pdf(
    session,
    settings,
    source_id: UUID,
    scope_key: str,
    run_id: UUID,
    body: bytes,
    url: str,
    auction: str,
    licence: dict,
) -> str | None:
    """Store the licence PDF on the current award it documents. None if that award is absent."""
    if not body.startswith(b"%PDF") or not auction:
        return None
    rows = all_(
        session,
        """
        SELECT a.entity_id, p.display_name
          FROM canonical.authorization_v a
          JOIN graph.relationship_v holds
            ON holds.to_entity_id = a.entity_id
           AND holds.rel_type = 'holds'
           AND holds.superseded_at IS NULL
          JOIN canonical.party_v p
            ON p.entity_id = holds.from_entity_id
           AND p.superseded_at IS NULL
         WHERE a.superseded_at IS NULL
           AND a.attrs->>'auction_id' = :auction
        """,
        auction=auction,
    )
    wanted = str(licence.get("licensee") or "").casefold()
    matched = [row["entity_id"] for row in rows if str(row.get("display_name") or "").casefold() == wanted]
    if not matched:
        return None
    from tempfile import NamedTemporaryFile

    from regintel.extract.persist import store_pdf
    from regintel.fetch.store import store_for

    with NamedTemporaryFile(suffix=".pdf") as handle:
        handle.write(body)
        handle.flush()
        version_id = store_pdf(
            session,
            store_for(settings),
            source_id=source_id,
            path=Path(handle.name),
            source_url=url,
            title=f"Spectrum access licence {licence.get('licence_number') or ''}".strip(),
            doc_kind="licence",
            scope_key=scope_key,
            run_id=run_id,
            source_document_ref=url or str(licence.get("licence_number") or ""),
        )
    if version_id is None:
        return None
    for entity_id in matched:
        exec_(
            session,
            """
            UPDATE canonical.authorization_v
               SET attrs = attrs || CAST(:extra AS jsonb)
             WHERE entity_id = :entity AND superseded_at IS NULL
            """,
            entity=entity_id,
            extra=json.dumps(
                {
                    "source_document_version_id": str(version_id),
                    "source_document_url": url,
                    "licence_number": licence.get("licence_number") or "",
                }
            ),
        )
    _cite_licence_pdf(session, source_id, version_id, matched, licence)
    return str(version_id)


def _cite_licence_pdf(session, source_id: UUID, version_id: UUID, authorization_ids: list, licence: dict) -> None:
    """Point the award, its event, and its spectrum at a span in the licence PDF.

    The typed-up notice stays the primary source record. The span is supporting
    evidence so a reader can open the PDF at the grant.
    """
    quote = f"Licence {licence.get('licence_number') or ''} {licence.get('licensee') or ''}".strip()
    existing = first(
        session,
        """
        SELECT document_span_id FROM doc.document_span
         WHERE document_version_id = :version AND quote = :quote
         LIMIT 1
        """,
        version=version_id,
        quote=quote,
    )
    if existing:
        span_id = existing["document_span_id"]
        prior = first(
            session,
            """
            SELECT provenance_id FROM evidence.provenance
             WHERE document_span_id = :span
             ORDER BY ingested_at
             LIMIT 1
            """,
            span=span_id,
        )
        provenance_id = prior["provenance_id"] if prior else None
    else:
        span_id = uuid4()
        provenance_id = None
        exec_(
            session,
            """
            INSERT INTO doc.document_span (document_span_id, document_version_id, page, quote)
            VALUES (:id, :version, 1, :quote)
            """,
            id=span_id,
            version=version_id,
            quote=quote,
        )
    if provenance_id is None:
        provenance_id = insert_provenance(
            session,
            source_id=source_id,
            source_record_id=None,
            method="document_parse",
            source_identifier=str(licence.get("licence_number") or quote),
            document_span_id=span_id,
        )
    tables = {
        "canonical.authorization_v": """
            SELECT version_id FROM canonical.authorization_v
             WHERE entity_id = :entity AND superseded_at IS NULL
        """,
        "canonical.event_v": """
            SELECT e.version_id
              FROM graph.relationship_v rel
              JOIN canonical.event_v e
                ON e.entity_id = rel.from_entity_id AND e.superseded_at IS NULL
             WHERE rel.to_entity_id = :entity
               AND rel.rel_type = 'resulted_in'
               AND rel.superseded_at IS NULL
        """,
        "canonical.spectrum_assignment_v": """
            SELECT s.version_id
              FROM graph.relationship_v rel
              JOIN canonical.spectrum_assignment_v s
                ON s.entity_id = rel.to_entity_id AND s.superseded_at IS NULL
             WHERE rel.from_entity_id = :entity
               AND rel.rel_type = 'assigned_spectrum'
               AND rel.superseded_at IS NULL
        """,
    }
    for entity_id in authorization_ids:
        for table, sql in tables.items():
            for row in all_(session, sql, entity=entity_id):
                link_evidence(session, table, row["version_id"], provenance_id, role="supporting")


def _supersede_record_facts(session: Session, record_id: int) -> None:
    facts = all_(
        session,
        """
        SELECT fe.fact_table, fe.fact_version_id
          FROM evidence.fact_evidence fe
          JOIN evidence.provenance p ON p.provenance_id = fe.provenance_id
         WHERE p.source_record_id = :id
        """,
        id=record_id,
    )
    for fact in facts:
        table = str(fact["fact_table"])
        if table not in _FACT_TABLES:
            continue
        exec_(
            session,
            f"UPDATE {table} SET superseded_at = GREATEST(recorded_at, clock_timestamp()) WHERE version_id = :id AND superseded_at IS NULL",
            id=fact["fact_version_id"],
        )


def declared_price_currency(spec: dict) -> str | None:
    """The quoted price_currency on an Authorization rule, when the spec sets one."""
    mapping = spec.get("mapping") or {}
    entities = mapping.get("entities") if isinstance(mapping, dict) else None
    for entity in entities or []:
        if str(entity.get("concept")) != "Authorization":
            continue
        raw = str((entity.get("rules") or {}).get("price_currency") or "")
        if len(raw) >= 2 and raw[0] == "'" and raw[-1] == "'" and "{" not in raw:
            return raw[1:-1]
    return None


def fill_declared_price_currency(session: Session, spec: dict, source_id: UUID) -> int:
    """Set the spec's currency on this source's current authorizations that have none.

    A later import of the same file skips unchanged rows. This still fills the
    currency the spec now declares, without rewriting the other attributes.
    """
    currency = declared_price_currency(spec)
    if not currency:
        return 0
    result = exec_(
        session,
        """
        UPDATE canonical.authorization_v
           SET attrs = COALESCE(attrs, '{}'::jsonb)
                       || jsonb_build_object('price_currency', CAST(:currency AS text))
         WHERE superseded_at IS NULL
           AND COALESCE(attrs->>'price_currency', '') = ''
           AND provenance_id IN (
                SELECT provenance_id FROM evidence.provenance WHERE source_id = :source
           )
        """,
        currency=currency,
        source=source_id,
    )
    return int(result.rowcount or 0)


def backfill_declared_currency(session: Session, target: str, settings: Settings) -> dict:
    """Fill the spec's price_currency on rows that have none. No file is read."""
    from regintel.connectors.spec_loader import find_spec, load_specs
    from regintel.runtime.platform import ensure_scope, seed_platform

    spec = find_spec(target, load_specs(settings.specs_dir))
    platform = ensure_scope(session, seed_platform(session, load_specs(settings.specs_dir)), spec)
    source_id = platform.sources[spec["source"]["key"]]
    filled = fill_declared_price_currency(session, spec, source_id)
    return {
        "ok": True,
        "scope": spec["scope"]["key"],
        "source": spec["source"]["key"],
        "currency": declared_price_currency(spec),
        "currency_filled": filled,
    }


def _mapping_for(spec: dict, record_name: str) -> dict:
    """The spec mapping, or the block named for this file's record."""
    mapping = spec.get("mapping") or {}
    by_record = mapping.get("by_record") if isinstance(mapping, dict) else None
    if record_name and isinstance(by_record, dict):
        chosen = by_record.get(record_name)
        if isinstance(chosen, dict) and chosen.get("entities"):
            return chosen
    return mapping


def _apply_aliases(row: dict, spec: dict) -> dict:
    """Replace a column value when the spec's case lists that replacement.

    The engine does not know which source the names come from. The case does.
    """
    aliases = spec.get("aliases") or {}
    if not isinstance(aliases, dict) or not aliases:
        return row
    mapped = dict(row)
    for column, replacements in aliases.items():
        if not isinstance(replacements, dict):
            continue
        current = str(mapped.get(column) or "")
        if current in replacements:
            mapped[column] = str(replacements[current])
    return mapped


def _blank(value) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _amount_or_none(value) -> str | None:
    text = _blank(value)
    if text is None:
        return None
    cleaned = text.replace(",", "")
    if re.fullmatch(r"-?\d+(?:\.\d+)?", cleaned):
        return cleaned
    return None


def _is_redacted(value) -> bool:
    return str(value or "").strip().lower() in {"true", "1", "yes"}


def _json_object(value) -> dict:
    if isinstance(value, dict):
        return value
    text = str(value or "").strip()
    if text.startswith("{") or text.startswith("["):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return {"raw": text}
        if isinstance(parsed, dict):
            return parsed
        return {"values": parsed}
    if text:
        return {"raw": text}
    return {}


def _parser_name(spec: dict) -> str:
    return str(((spec.get("fetch") or {}).get("parse") or {}).get("parser") or "")


def _parser_rows(body: bytes, spec: dict, file_entry: dict | None = None) -> list[dict]:
    name = _parser_name(spec)
    if not _PARSER_NAME.fullmatch(name):
        raise ValueError(f"parser {name!r}")
    module = importlib.import_module(f"regintel.connectors.parsers.{name}")
    record = str(
        (file_entry or {}).get("record") or ((spec.get("records") or [{}])[0].get("name")) or "row"
    )
    params = {str(key): str(value) for key, value in (spec.get("_params") or {}).items()}
    granted = str(((spec.get("provenance") or {}).get("timestamps") or {}).get("legal_effective_at") or "")
    rows = module.parse(
        record,
        _body_text(body),
        {
            "auction_id": params.get("auction", ""),
            "granted_on": granted,
            "layout": str((file_entry or {}).get("layout") or ""),
            "tables": _pdf_table_markdown(body),
        },
    )
    flat: list[dict] = []
    for row in rows:
        flat.append(
            {
                str(key): "" if value is None else str(value)
                for key, value in row.items()
                if not isinstance(value, (dict, list))
            }
        )
    return flat


def _body_text(body: bytes) -> str:
    if body.startswith(b"%PDF"):
        import pymupdf

        doc = pymupdf.open(stream=body, filetype="pdf")
        try:
            return "\n".join(page.get_text() for page in doc)
        finally:
            doc.close()
    return body.decode("utf-8-sig")


def _pdf_table_markdown(body: bytes) -> str:
    """Tables from a PDF, as markdown, for a parser that already understands tables.

    A PDF with no table, or a reader that cannot find one, leaves this empty.
    The page text is still passed separately.
    """
    if not body.startswith(b"%PDF"):
        return ""
    try:
        import pymupdf
    except ImportError:
        return ""
    blocks: list[str] = []
    try:
        doc = pymupdf.open(stream=body, filetype="pdf")
    except Exception:
        return ""
    try:
        for page in doc:
            finder = page.find_tables()
            for table in getattr(finder, "tables", []) or []:
                lines: list[str] = []
                for raw in table.extract() or []:
                    cells = [_pdf_cell(cell) for cell in raw]
                    if any(cells):
                        lines.append("| " + " | ".join(cells) + " |")
                if lines:
                    blocks.append("\n".join(lines))
    except Exception:
        return ""
    finally:
        doc.close()
    return "\n\n".join(blocks)


def _pdf_cell(value) -> str:
    from regintel.connectors.parsers.ofcom_auction import repair_split_word

    text = "" if value is None else str(value)
    return repair_split_word(" ".join(text.replace("|", "/").split()))


def _challenge(body: bytes) -> bool:
    sample = body[:8000].decode("utf-8", "replace").lower()
    return "just a moment" in sample or "challenges.cloudflare.com" in sample or "cf-challenge" in sample


def _home_authority(session: Session, source_id: UUID) -> dict:
    row = first(
        session,
        """
        SELECT a.authority_id, a.jurisdiction_code
          FROM registry.source s
          JOIN registry.authority a ON a.authority_id = s.authority_id
         WHERE s.source_id = :source
        """,
        source=source_id,
    )
    if row is None:
        return {"authority_id": None, "jurisdiction_code": "US"}
    return dict(row)


def _observe(
    session: Session,
    source_id: UUID,
    egress: str,
    loaded: dict,
    *,
    obtained_via: str | None = None,
    sha: str | None = None,
) -> None:
    url = str(loaded.get("url") or "")
    outcome = _outcome_of(loaded)
    via = obtained_via or ("http" if outcome != "ok" else None)
    digest = sha or loaded.get("sha256")
    if not digest and loaded.get("body"):
        digest = hashlib.sha256(loaded["body"]).hexdigest()
    network = egress if egress in _EGRESS else "other"
    existing = first(
        session,
        """
        SELECT access_observation_id
          FROM registry.access_observation
         WHERE source_id = :source AND url = :url AND outcome = :outcome AND egress = :egress
           AND obtained_via IS NOT DISTINCT FROM :via
           AND content_sha256 IS NOT DISTINCT FROM :sha
         LIMIT 1
        """,
        source=source_id,
        url=url,
        outcome=outcome,
        egress=network,
        via=via,
        sha=digest,
    )
    if existing:
        return
    if outcome == "ok" and via == "browser_download":
        note = "ok via browser"
    elif outcome == "captcha":
        note = "Cloudflare challenge"
    elif outcome == "ok":
        note = "ok"
    else:
        note = f"HTTP {loaded.get('http_status')}"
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
        host=_host(url),
        url=url,
        egress=network,
        status=loaded.get("http_status"),
        outcome=outcome,
        note=note,
        via=via,
        sha=digest,
    )


def _host(url: str) -> str:
    return urlparse(url).hostname or ""


def _looks_like_html(body: bytes) -> bool:
    head = body.lstrip()[:32].lower()
    return head.startswith(b"<!doctype") or head.startswith(b"<html") or head.startswith(b"<head")


def _resolve(token: str, row: dict, params: dict) -> str:
    text = token.strip()
    if len(text) >= 2 and text[0] == "'" and text[-1] == "'":
        return text[1:-1]
    if "{" in text:
        return _fill(text, row, params)
    if text in row:
        return str(row[text]).strip()
    if text in params:
        return str(params[text]).strip()
    return text


def _fill(template: str, row: dict, params: dict) -> str:
    def repl(match: re.Match[str]) -> str:
        name = match.group(1)
        if name in row and str(row[name]).strip():
            return str(row[name]).strip()
        if name in params:
            return str(params[name]).strip()
        return ""

    return _TOKEN.sub(repl, template).strip()


def _as_datetime(value: str):
    if not value:
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        try:
            parsed = datetime.strptime(text[:10], "%Y-%m-%d")
        except ValueError:
            return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


def _as_float(value: str):
    if value is None or str(value).strip() == "":
        return None
    try:
        return float(str(value).replace(",", ""))
    except ValueError:
        return None


def _params_on(spec: dict) -> dict[str, str]:
    return {str(key): str(value) for key, value in (spec.get("_params") or {}).items()}


def _header_type(headers, body: bytes = b"") -> str:
    for key, value in (headers or {}).items():
        if str(key).lower() == "content-type":
            return str(value)
    if body.startswith(b"%PDF"):
        return "application/pdf"
    if body[:2] == b"PK":
        return "application/zip"
    if body and (_looks_like_html(body) or _challenge(body)):
        return "text/html"
    return ""


def _outcome_of(loaded: dict) -> str:
    if loaded.get("ok"):
        return "ok"
    reason = str(loaded.get("reason") or "")
    if reason == "captcha":
        return "captcha"
    if reason == "rate_limited":
        return "rate_limited"
    return "http_block"


def _supersede_gaps(session, source_id: UUID, scope_key: str, url: str, sha: str, obtained_via: str) -> None:
    """Mark an earlier captcha or HTTP gap for this URL as superseded by the file."""
    rows = all_(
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
    for row in rows:
        gaps = row["gaps"]
        if isinstance(gaps, str):
            gaps = json.loads(gaps)
        if not isinstance(gaps, list):
            continue
        changed = False
        for gap in gaps:
            if not isinstance(gap, dict) or gap.get("superseded_at"):
                continue
            target = str(gap.get("what") or gap.get("url") or "")
            why = str(gap.get("why") or gap.get("reason") or "")
            if target == url and why in {"captcha", "http_status", "http_block"}:
                gap["superseded_at"] = stamp
                gap["superseded_by"] = sha
                gap["obtained_via"] = obtained_via
                changed = True
        if changed:
            exec_(
                session,
                """
                UPDATE quality.coverage_report
                   SET gaps = CAST(:gaps AS jsonb)
                 WHERE coverage_report_id = :id
                """,
                id=row["coverage_report_id"],
                gaps=json.dumps(gaps),
            )


def _record_probe_observation(spec: dict, settings: Settings, loaded: dict, session: Session | None) -> None:
    def write(db: Session) -> None:
        from regintel.connectors.spec_loader import load_specs
        from regintel.runtime.platform import ensure_scope, seed_platform

        platform = ensure_scope(db, seed_platform(db, load_specs(settings.specs_dir)), spec)
        source_id = platform.sources[spec["source"]["key"]]
        _observe(db, source_id, settings.egress, loaded, obtained_via="http")

    if session is not None:
        write(session)
        return
    from regintel.db import session_scope, settings_engine

    with session_scope(settings_engine(settings)) as db:
        write(db)


def probe_table(spec: dict, settings: Settings, *, live: bool, session: Session | None = None) -> dict:
    """One sample of a tabular spec: fixture rows, or one GET of the declared file.

    A live GET writes registry.access_observation for that egress, including a
    challenge or an HTTP block.
    """
    bound = substitute(spec, _params_on(spec))
    if live:
        loaded = _load_live(bound, None)
        _record_probe_observation(bound, settings, loaded, session)
    else:
        loaded = _load_fixture(spec, settings)
    fields: list[str] = []
    if loaded.get("rows"):
        fields = sorted(loaded["rows"][0].keys())
    return {
        "ok": bool(loaded.get("ok")),
        "live": live,
        "source": spec["source"]["key"],
        "scope": spec["scope"]["key"],
        "reported_total": loaded.get("reported"),
        "field_names": fields,
        "reason": loaded.get("reason"),
        "url": loaded.get("url"),
        "http_status": loaded.get("http_status"),
        "content_type": loaded.get("content_type"),
        "retry_after": loaded.get("retry_after"),
    }
