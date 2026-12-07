"""Store one file against a harvest_item. The item already knows the URL."""

from __future__ import annotations

from pathlib import Path
from uuid import UUID

from sqlalchemy.orm import Session

from regintel.config import Settings
from regintel.extract.office import extract_office, suffix_for
from regintel.extract.persist import store_extracted, store_pdf
from regintel.fetch.ledger import bind_download, item_by_id, sha256_bytes
from regintel.fetch.store import store_for
from regintel.workflow.engine import audit


def ingest_document_file(
    session: Session,
    settings: Settings,
    *,
    item_id: str,
    path: Path,
    source_id: UUID,
    dry_run: bool = False,
    method: str = "get",
) -> dict:
    """Link this file to the ledger row. The row's URL is the filing link."""
    item = item_by_id(session, item_id)
    if item is None:
        return {"ok": False, "reason": "harvest_item_not_found", "item_id": item_id}
    data = path.read_bytes()
    if dry_run:
        audit(
            session,
            "regintel",
            "ingest.document",
            item["source_url"],
            {"dry_run": True, "item_id": item_id, "bytes": len(data)},
        )
        return {"ok": True, "dry_run": True, "item_id": item_id, "url": item["source_url"], "bytes": len(data)}
    store = store_for(settings)
    if data.startswith(b"%PDF"):
        version_id = store_pdf(
            session,
            store,
            source_id=source_id,
            path=path,
            source_url=item["source_url"],
            title=item.get("filing_ref") or path.name,
            doc_kind="attachment",
            scope_key=item["scope_key"],
            source_document_ref=item["source_url"],
        )
    else:
        suffix = suffix_for(item["source_url"], data)
        office_path = path if path.suffix.lower() == suffix else path.with_suffix(suffix)
        if office_path != path:
            office_path.write_bytes(data)
        extracted = extract_office(office_path)
        if extracted is None:
            bind_download(
                session,
                scope_key=item["scope_key"],
                url=item["source_url"],
                status="gap",
                gap_reason="no_extractor",
                filing_ref=item.get("filing_ref"),
            )
            return {"ok": False, "reason": "no_extractor", "url": item["source_url"]}
        version_id = store_extracted(
            session,
            store,
            source_id=source_id,
            path=office_path,
            extracted=extracted,
            source_url=item["source_url"],
            title=item.get("filing_ref") or path.name,
            scope_key=item["scope_key"],
            source_document_ref=item["source_url"],
        )
    if version_id is None:
        bind_download(
            session,
            scope_key=item["scope_key"],
            url=item["source_url"],
            status="gap",
            gap_reason="not_stored",
            filing_ref=item.get("filing_ref"),
        )
        return {"ok": False, "reason": "not_stored", "url": item["source_url"]}
    bind_download(
        session,
        scope_key=item["scope_key"],
        url=item["source_url"],
        status="stored",
        method=method,
        sha256=sha256_bytes(data),
        document_version_id=version_id,
        filing_ref=item.get("filing_ref"),
    )
    audit(
        session,
        "regintel",
        "ingest.document",
        item["source_url"],
        {"item_id": item_id, "sha256": sha256_bytes(data), "version_id": str(version_id)},
    )
    return {
        "ok": True,
        "item_id": item_id,
        "url": item["source_url"],
        "sha256": sha256_bytes(data),
        "document_version_id": str(version_id),
    }
