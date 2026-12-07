"""workflow.harvest_item: the URL is bound to the bytes when they are saved."""

from __future__ import annotations

import hashlib
import json
from urllib.parse import urlparse
from uuid import UUID

from sqlalchemy.orm import Session

from regintel.db import all_, exec_, first
from regintel.workflow.engine import audit


def filing_ref_from_url(url: str, pattern: str | None = None) -> str | None:
    """Pull a filing reference out of a URL.

    A spec passes `pattern` with a `ref` group. Without a pattern, the ECFS
    document path is the default so existing ledger rows keep their ref.
    """
    if pattern:
        import re

        matched = re.search(pattern, url)
        if not matched:
            return None
        groups = matched.groupdict()
        if "ref" in groups:
            return groups["ref"]
        return matched.group(1) if matched.groups() else None
    parts = [part for part in urlparse(url).path.split("/") if part]
    if len(parts) >= 3 and parts[0] == "ecfs" and parts[1] == "document":
        return parts[2]
    return None


def plan_item(
    session: Session,
    *,
    scope_key: str,
    url: str,
    filing_ref: str | None = None,
    filename: str | None = None,
    parent_record_id: int | None = None,
) -> str:
    """Remember a URL that should be downloaded. Does not touch a row already stored."""
    ref = filing_ref or filing_ref_from_url(url)
    exec_(
        session,
        """
        INSERT INTO workflow.harvest_item (
            scope_key, source_url, filing_ref, expected_filename, status, parent_record_id
        ) VALUES (
            :scope, :url, :ref, :filename, 'planned', :parent
        )
        ON CONFLICT (scope_key, source_url) DO NOTHING
        """,
        scope=scope_key,
        url=url,
        ref=ref,
        filename=filename,
        parent=parent_record_id,
    )
    return "planned"


def bind_download(
    session: Session,
    *,
    scope_key: str,
    url: str,
    status: str,
    method: str | None = None,
    sha256: str | None = None,
    document_version_id: UUID | None = None,
    gap_reason: str | None = None,
    filing_ref: str | None = None,
    parent_record_id: int | None = None,
    url_pattern: str | None = None,
) -> None:
    """Record the outcome of downloading this URL. The URL is the key, not the bytes."""
    if status not in {"planned", "stored", "gap"}:
        raise ValueError(f"bad harvest status {status}")
    if status == "stored" and not sha256:
        raise ValueError("a stored harvest item needs the sha256 of the bytes just saved")
    ref = filing_ref or filing_ref_from_url(url, url_pattern)
    exec_(
        session,
        """
        INSERT INTO workflow.harvest_item (
            scope_key, source_url, filing_ref, status, method, raw_sha256,
            document_version_id, gap_reason, parent_record_id, observed_at
        ) VALUES (
            :scope, :url, :ref, :status, :method, :sha, :version, :reason, :parent, now()
        )
        ON CONFLICT (scope_key, source_url) DO UPDATE
           SET status = EXCLUDED.status,
               method = EXCLUDED.method,
               raw_sha256 = COALESCE(EXCLUDED.raw_sha256, workflow.harvest_item.raw_sha256),
               document_version_id = COALESCE(EXCLUDED.document_version_id, workflow.harvest_item.document_version_id),
               gap_reason = EXCLUDED.gap_reason,
               filing_ref = COALESCE(workflow.harvest_item.filing_ref, EXCLUDED.filing_ref),
               parent_record_id = COALESCE(workflow.harvest_item.parent_record_id, EXCLUDED.parent_record_id),
               observed_at = now()
        """,
        scope=scope_key,
        url=url,
        ref=ref,
        status=status,
        method=method,
        sha=sha256,
        version=document_version_id,
        reason=gap_reason,
        parent=parent_record_id,
    )


def plan_scope(session: Session, scope_key: str, urls: list[str] | None = None) -> dict:
    """Plan explicit URLs plus any attachment URLs already stored on a checkpoint cursor."""
    found: list[str] = list(urls or [])
    rows = all_(
        session,
        """
        SELECT cursor FROM workflow.backfill_checkpoint
         WHERE scope_key = :scope
        """,
        scope=scope_key,
    )
    for row in rows:
        cursor = row["cursor"]
        if isinstance(cursor, str):
            cursor = json.loads(cursor)
        for url in (cursor or {}).get("attachment_urls") or []:
            if url not in found:
                found.append(url)
    for url in found:
        plan_item(session, scope_key=scope_key, url=url)
    audit(session, "regintel", "harvest.plan", scope_key, {"urls": len(found)})
    return {"scope": scope_key, "planned": len(found)}


def pending_items(session: Session, scope_key: str, *, limit: int | None = None) -> list[dict]:
    sql = """
        SELECT harvest_item_id, source_url, filing_ref, status
          FROM workflow.harvest_item
         WHERE scope_key = :scope AND status = 'planned'
         ORDER BY created_at
    """
    if limit is not None:
        sql += " LIMIT :limit"
    return [dict(row) for row in all_(session, sql, scope=scope_key, limit=limit)]


def item_by_id(session: Session, item_id: str) -> dict | None:
    row = first(
        session,
        """
        SELECT harvest_item_id, scope_key, source_url, filing_ref, status, raw_sha256
          FROM workflow.harvest_item
         WHERE harvest_item_id = :id
        """,
        id=item_id,
    )
    return dict(row) if row else None


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
