"""Walk planned harvest_item rows through the access ladder."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy.orm import Session

from regintel.config import Settings
from regintel.connectors.document_fetch import harvest_one
from regintel.fetch.ledger import bind_download, pending_items
from regintel.ingest.documents import save_downloaded_body
from regintel.workflow.engine import audit


def run_harvest(
    session: Session,
    settings: Settings,
    scope_key: str,
    *,
    source_id: UUID,
    get,
    browser,
    dry_run: bool = False,
    limit: int | None = None,
) -> dict:
    items = pending_items(session, scope_key, limit=limit)
    if dry_run:
        audit(session, "regintel", "harvest.run", scope_key, {"dry_run": True, "planned": len(items)})
        return {"ok": True, "dry_run": True, "scope": scope_key, "planned": len(items)}
    stored = 0
    gaps = 0
    for item in items:
        url = item["source_url"]
        harvested = harvest_one(url, get, browser)
        method = "browser" if any(
            str(note.get("mode")) == "browser" and 200 <= int(note.get("status") or 0) < 300
            for note in harvested.notes
        ) else "get"
        body = harvested.body or b""
        if harvested.action != "store" or not body:
            bind_download(
                session,
                scope_key=scope_key,
                url=url,
                status="gap",
                method=method,
                gap_reason=harvested.reason or harvested.action,
                filing_ref=item.get("filing_ref"),
                parent_record_id=item.get("parent_record_id"),
            )
            gaps += 1
            continue
        result = save_downloaded_body(
            session,
            settings,
            source_id=source_id,
            scope_key=scope_key,
            url=url,
            body=body,
            parent_record_id=item.get("parent_record_id"),
            filing_ref=item.get("filing_ref"),
            method=method,
        )
        if result.get("ok"):
            stored += 1
        else:
            gaps += 1
    audit(session, "regintel", "harvest.run", scope_key, {"stored": stored, "gaps": gaps})
    return {"ok": True, "scope": scope_key, "stored": stored, "gaps": gaps, "planned": len(items)}
