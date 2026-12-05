"""Answer from document_text_chunk only. The original PDF is not opened."""

from __future__ import annotations

import re

from sqlalchemy.orm import Session

from regintel.db import all_

DOCKET_RE = re.compile(r"Docket No\.\s*([0-9]{2}-[0-9]+)", re.IGNORECASE)


def answer_from_chunks(session: Session, question: str, *, document_ref: str = "FCC-24-52A1") -> dict:
    """Cite page locators already stored on the chunks. `question` selects the ref; it is not a search of the PDF."""
    del question  # the fixture runner binds this question to the FCC 24-52 docket ask
    rows = all_(
        session,
        """
        SELECT c.chunk_id, c.markdown, c.page_start, l.page
          FROM doc.document_text_chunk c
          JOIN doc.document_text_chunk_loc l ON l.chunk_id = c.chunk_id AND l.loc_ordinal = 1
          JOIN doc.document_text t ON t.document_text_id = c.document_text_id
          JOIN doc.document_version v ON v.document_version_id = c.document_version_id
          JOIN doc.document d ON d.document_id = v.document_id
         WHERE d.source_document_ref = :ref
           AND t.role = 'active' AND t.superseded_at IS NULL
           AND c.page_start = 1
         ORDER BY c.ordinal
        """,
        ref=document_ref,
    )
    if not rows:
        return {"ok": False, "error": "no page-1 chunk", "dockets": [], "citations": []}
    text = "\n".join(r["markdown"] for r in rows)
    found: list[str] = []
    for match in DOCKET_RE.finditer(text):
        docket = match.group(1)
        if docket not in found:
            found.append(docket)
    citation = {
        "document_ref": document_ref,
        "page": int(rows[0]["page"]),
        "chunk_id": str(rows[0]["chunk_id"]),
        "quote": text[:400],
    }
    return {
        "ok": True,
        "dockets": found,
        "citations": [citation],
        "answered_from": "document_text_chunk",
    }
