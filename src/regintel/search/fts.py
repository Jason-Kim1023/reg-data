"""Postgres full-text search over doc.document_text_chunk.tsv.

Embeddings are deferred. A hit cites the page and the box already stored
on the chunk.
"""

from __future__ import annotations

from sqlalchemy.orm import Session

from regintel.db import all_
from regintel.workflow.engine import audit


def search_chunks(session: Session, query: str, *, scope: str | None = None, limit: int = 10) -> dict:
    text = (query or "").strip()
    if not text:
        return {"ok": False, "reason": "empty_query", "query": query, "hits": []}
    rows = all_(
        session,
        """
        SELECT c.chunk_id, c.markdown, c.page_start,
               l.page, l.x0, l.y0, l.x1, l.y1,
               d.source_document_ref, d.title,
               ts_rank(c.tsv, plainto_tsquery('simple', :q)) AS rank
          FROM doc.document_text_chunk c
          JOIN doc.document_text t ON t.document_text_id = c.document_text_id
          JOIN doc.document_version v ON v.document_version_id = c.document_version_id
          JOIN doc.document d ON d.document_id = v.document_id
          LEFT JOIN doc.document_text_chunk_loc l
            ON l.chunk_id = c.chunk_id AND l.loc_ordinal = 1
         WHERE t.role = 'active' AND t.superseded_at IS NULL
           AND c.tsv @@ plainto_tsquery('simple', :q)
           AND (
                CAST(:scope AS text) IS NULL
                OR EXISTS (
                    SELECT 1 FROM workflow.harvest_item h
                     WHERE h.document_version_id = c.document_version_id
                       AND h.scope_key = :scope
                )
           )
         ORDER BY rank DESC, c.ordinal
         LIMIT :limit
        """,
        q=text,
        scope=scope,
        limit=limit,
    )
    hits = []
    for row in rows:
        quote = (row["markdown"] or "")[:400]
        hits.append(
            {
                "document_ref": row["source_document_ref"],
                "title": row["title"],
                "page": int(row["page"] or row["page_start"] or 1),
                "chunk_id": str(row["chunk_id"]),
                "quote": quote,
                "box": None
                if row["x0"] is None
                else {
                    "x0": float(row["x0"]),
                    "y0": float(row["y0"]),
                    "x1": float(row["x1"]),
                    "y1": float(row["y1"]),
                },
            }
        )
    payload = {"ok": bool(hits), "query": text, "scope": scope, "hits": hits, "answered_from": "document_text_chunk"}
    if not hits:
        payload["reason"] = "no_hits"
    audit(session, "regintel", "search.chunks", scope or "all", {"query": text, "hits": len(hits)})
    return payload
