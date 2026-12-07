"""Walk planned harvest_item rows through the access ladder."""

from __future__ import annotations

import tempfile
from pathlib import Path
from uuid import UUID

from sqlalchemy.orm import Session

from regintel.config import Settings
from regintel.connectors.document_fetch import harvest_one
from regintel.extract.office import suffix_for
from regintel.fetch.ledger import bind_download, pending_items
from regintel.ingest.documents import ingest_document_file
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
            )
            gaps += 1
            continue
        suffix = ".pdf" if body.startswith(b"%PDF") else suffix_for(url, body)
        handle = tempfile.NamedTemporaryFile(prefix="regintel-", suffix=suffix, delete=False)
        path = Path(handle.name)
        handle.close()
        path.write_bytes(body)
        try:
            result = ingest_document_file(
                session,
                settings,
                item_id=str(item["harvest_item_id"]),
                path=path,
                source_id=source_id,
                method=method,
            )
        finally:
            path.unlink(missing_ok=True)
        if result.get("ok"):
            stored += 1
        else:
            gaps += 1
    audit(session, "regintel", "harvest.run", scope_key, {"stored": stored, "gaps": gaps})
    return {"ok": True, "scope": scope_key, "stored": stored, "gaps": gaps, "planned": len(items)}
