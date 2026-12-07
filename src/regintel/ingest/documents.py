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


def save_downloaded_body(
    session: Session,
    settings: Settings,
    *,
    source_id: UUID,
    scope_key: str,
    url: str,
    body: bytes,
    parent_record_id: int | None = None,
    filing_ref: str | None = None,
    title: str | None = None,
    doc_kind: str = "attachment",
    method: str = "get",
    run_id: UUID | None = None,
) -> dict:
    """Store bytes once and bind the harvest row to this URL and parent record.

    Worker downloads, harvest run, and the portal crawler all call this. A second
    save of the same URL reuses the document version.
    """
    if not body:
        bind_download(
            session,
            scope_key=scope_key,
            url=url,
            status="gap",
            method=method,
            gap_reason="empty_body",
            filing_ref=filing_ref,
            parent_record_id=parent_record_id,
        )
        return {"ok": False, "reason": "empty_body", "url": url}
    suffix = ".pdf" if body.startswith(b"%PDF") else suffix_for(url, body)
    path = Path(tempfile_name(suffix))
    path.write_bytes(body)
    try:
        store = store_for(settings)
        label = title or filing_ref or path.name
        if body.startswith(b"%PDF"):
            version_id = store_pdf(
                session,
                store,
                source_id=source_id,
                path=path,
                source_url=url,
                title=label,
                doc_kind=doc_kind,
                scope_key=scope_key,
                run_id=run_id,
                source_document_ref=url,
            )
        else:
            extracted = extract_office(path)
            if extracted is None:
                bind_download(
                    session,
                    scope_key=scope_key,
                    url=url,
                    status="gap",
                    method=method,
                    gap_reason="no_extractor",
                    filing_ref=filing_ref,
                    parent_record_id=parent_record_id,
                )
                return {"ok": False, "reason": "no_extractor", "url": url}
            version_id = store_extracted(
                session,
                store,
                source_id=source_id,
                path=path,
                extracted=extracted,
                source_url=url,
                title=label,
                doc_kind=doc_kind,
                scope_key=scope_key,
                run_id=run_id,
                source_document_ref=url,
            )
    finally:
        path.unlink(missing_ok=True)
    if version_id is None:
        bind_download(
            session,
            scope_key=scope_key,
            url=url,
            status="gap",
            method=method,
            gap_reason="not_stored",
            filing_ref=filing_ref,
            parent_record_id=parent_record_id,
        )
        return {"ok": False, "reason": "not_stored", "url": url}
    digest = sha256_bytes(body)
    bind_download(
        session,
        scope_key=scope_key,
        url=url,
        status="stored",
        method=method,
        sha256=digest,
        document_version_id=version_id,
        filing_ref=filing_ref,
        parent_record_id=parent_record_id,
    )
    return {
        "ok": True,
        "url": url,
        "sha256": digest,
        "document_version_id": version_id,
        "parent_record_id": parent_record_id,
    }


def tempfile_name(suffix: str) -> str:
    import tempfile

    handle = tempfile.NamedTemporaryFile(prefix="regintel-", suffix=suffix, delete=False)
    name = handle.name
    handle.close()
    return name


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
                parent_record_id=item.get("parent_record_id"),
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
            parent_record_id=item.get("parent_record_id"),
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
        parent_record_id=item.get("parent_record_id"),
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
