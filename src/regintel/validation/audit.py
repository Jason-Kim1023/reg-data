"""Compare a stored attachment with the filing it was linked to at download time.

The ledger already decided which URL a file belongs to. This check only
reports whether the text agrees with that filing. It never reassigns a file
by content, and it never deletes one.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict

from sqlalchemy.orm import Session

from regintel.db import all_, first
from regintel.workflow.engine import audit

_FILING_TOKEN = re.compile(r"\b(?:filing|submission)\s+([A-Za-z0-9][A-Za-z0-9-]{1,40})\b", re.I)
_DATE = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")


def score_attachment(
    *,
    text: str,
    title: str | None = None,
    filing_ref: str | None = None,
    filename: str | None = None,
    filer_names: list[str] | None = None,
    filed_on: str | None = None,
) -> dict:
    """Return ok, weak, or suspicious, plus the evidence that decided it."""
    head = (text or "")[:500]
    tail = (text or "")[-500:]
    body = "\n".join(part for part in (head, tail) if part).lower()
    blob = "\n".join(part for part in ((title or "").lower(), body) if part)
    evidence: list[str] = []
    ref = (filing_ref or "").strip().lower()
    if ref and ref in body:
        evidence.append("filing_ref")
    for name in filer_names or []:
        token = name.strip().lower()
        if len(token) >= 4 and token in blob:
            evidence.append("filer")
            break
    stem = _stem(filename)
    if stem and stem in blob:
        evidence.append("filename")
    if filed_on and filed_on[:10] in blob:
        evidence.append("date")
    mentioned = {match.group(1).lower() for match in _FILING_TOKEN.finditer(body)}
    foreign = sorted(token for token in mentioned if token != ref)
    if foreign and ref not in body:
        return {
            "verdict": "suspicious",
            "evidence": evidence + [f"other_filing:{token}" for token in foreign],
        }
    if filed_on and not evidence:
        dates = set(_DATE.findall(blob))
        own = filed_on[:10]
        if dates and own not in dates:
            return {"verdict": "suspicious", "evidence": [f"other_date:{sorted(dates)[0]}"]}
    if evidence:
        return {"verdict": "ok", "evidence": evidence}
    if len((text or "").strip()) < 40:
        return {"verdict": "weak", "evidence": ["short_text"]}
    return {"verdict": "weak", "evidence": ["no_metadata_overlap"]}


def _stem(filename: str | None) -> str:
    if not filename:
        return ""
    base = filename.rsplit("/", 1)[-1].rsplit(".", 1)[0].lower()
    cleaned = re.sub(r"[^a-z0-9]+", " ", base).strip()
    return cleaned if len(cleaned) >= 4 else ""


def _names_for(session: Session, filing_ref: str | None) -> tuple[list[str], str | None]:
    if not filing_ref:
        return [], None
    row = first(
        session,
        """
        SELECT e.filer_names_raw, f.submitted_at
          FROM canonical.ext_fcc_ecfs_filing_v e
          JOIN canonical.filing_v f ON f.version_id = e.version_id
         WHERE e.id_submission = :ref AND f.superseded_at IS NULL
         ORDER BY f.recorded_at DESC
         LIMIT 1
        """,
        ref=filing_ref,
    )
    if not row:
        return [], None
    names = row["filer_names_raw"] or []
    if isinstance(names, str):
        names = json.loads(names)
    submitted = row["submitted_at"]
    filed_on = submitted.date().isoformat() if hasattr(submitted, "date") else None
    return [str(name) for name in names], filed_on


def audit_attachments(session: Session, scope_key: str, *, dry_run: bool = False) -> dict:
    """Score every stored file in the scope. Identical bytes are one group, not a failure."""
    rows = all_(
        session,
        """
        SELECT h.source_url, h.filing_ref, h.expected_filename, h.raw_sha256,
               h.document_version_id, d.title, t.markdown
          FROM workflow.harvest_item h
          LEFT JOIN doc.document_version v ON v.document_version_id = h.document_version_id
          LEFT JOIN doc.document d ON d.document_id = v.document_id
          LEFT JOIN doc.document_text t
            ON t.document_version_id = v.document_version_id
           AND t.role = 'active' AND t.superseded_at IS NULL
         WHERE h.scope_key = :scope AND h.status = 'stored'
         ORDER BY h.source_url
        """,
        scope=scope_key,
    )
    items = []
    groups: dict[str, list[str]] = defaultdict(list)
    for row in rows:
        names, filed_on = _names_for(session, row["filing_ref"])
        scored = score_attachment(
            text=row["markdown"] or "",
            title=row["title"],
            filing_ref=row["filing_ref"],
            filename=row["expected_filename"],
            filer_names=names,
            filed_on=filed_on,
        )
        sha = row["raw_sha256"]
        if sha:
            groups[sha].append(row["source_url"])
        items.append(
            {
                "url": row["source_url"],
                "filing_ref": row["filing_ref"],
                "sha256": sha,
                "document_version_id": str(row["document_version_id"]) if row["document_version_id"] else None,
                "verdict": scored["verdict"],
                "evidence": scored["evidence"],
            }
        )
    identical = [
        {"sha256": sha, "urls": urls, "count": len(urls)}
        for sha, urls in sorted(groups.items())
        if len(urls) > 1
    ]
    counts = {verdict: sum(1 for item in items if item["verdict"] == verdict) for verdict in ("ok", "weak", "suspicious")}
    payload = {
        "ok": counts["suspicious"] == 0,
        "scope": scope_key,
        "dry_run": dry_run,
        "counts": counts,
        "identical_groups": identical,
        "items": items,
    }
    if not dry_run:
        audit(session, "regintel", "audit.attachments", scope_key, payload)
    return payload


def apply_moves(session: Session, report: dict, *, dry_run: bool = False) -> dict:
    """Quarantine suspicious files. A second run does nothing. Rows are never deleted."""
    moves = []
    for item in report.get("items") or []:
        if item.get("verdict") != "suspicious" or not item.get("document_version_id"):
            continue
        version_id = str(item["document_version_id"])
        already = first(
            session,
            """
            SELECT audit_id FROM audit.event
             WHERE action = 'attachment.quarantine' AND subject = :subject
             LIMIT 1
            """,
            subject=version_id,
        )
        if already:
            continue
        moves.append(
            {
                "document_version_id": version_id,
                "url": item.get("url"),
                "reason": ",".join(item.get("evidence") or ["suspicious"]),
            }
        )
    if dry_run:
        return {"ok": True, "dry_run": True, "quarantined": 0, "would_quarantine": len(moves), "moves": moves}
    for move in moves:
        audit(
            session,
            "regintel",
            "attachment.quarantine",
            move["document_version_id"],
            {"url": move["url"], "reason": move["reason"], "action": "quarantine"},
        )
    return {"ok": True, "dry_run": False, "quarantined": len(moves), "moves": moves}


def latest_audit(session: Session, scope_key: str) -> dict | None:
    row = first(
        session,
        """
        SELECT detail FROM audit.event
         WHERE action = 'audit.attachments' AND subject = :scope
         ORDER BY occurred_at DESC
         LIMIT 1
        """,
        scope=scope_key,
    )
    if not row:
        return None
    detail = row["detail"]
    if isinstance(detail, str):
        detail = json.loads(detail)
    return detail


def quarantine_count(session: Session) -> int:
    row = first(
        session,
        "SELECT count(*) AS n FROM audit.event WHERE action = 'attachment.quarantine'",
    )
    return int(row["n"]) if row else 0
