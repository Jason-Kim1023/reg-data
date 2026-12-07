"""`regintel extract` operations. Each one is idempotent and writes an audit event."""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import UUID

from sqlalchemy.orm import Session

from regintel.config import Settings
from regintel.db import all_, exec_, first, make_engine, session_scope
from regintel.extract.locators import default_locator_for_chunk
from regintel.extract.ocr import ocr_pdf
from regintel.extract.office import extract_office
from regintel.extract.pdf import PageText, extract_pdf
from regintel.extract.persist import supersede_text
from regintel.fetch.store import store_for
from regintel.workflow.engine import audit


def backfill_locators(session: Session, *, scope: str | None = None, dry_run: bool = False) -> dict:
    """Insert loc_ordinal=1 for active chunks that have no locator row."""
    rows = all_(
        session,
        """
        SELECT c.chunk_id, c.page_start, p.width_pt, p.height_pt
          FROM doc.document_text_chunk c
          JOIN doc.document_text t ON t.document_text_id = c.document_text_id
           AND t.role = 'active' AND t.superseded_at IS NULL
          JOIN doc.document_version v ON v.document_version_id = c.document_version_id
          JOIN doc.document d ON d.document_id = v.document_id
          JOIN registry.source s ON s.source_id = d.source_id
          LEFT JOIN doc.document_page p
            ON p.document_version_id = c.document_version_id AND p.page = c.page_start
         WHERE NOT EXISTS (
                 SELECT 1 FROM doc.document_text_chunk_loc l WHERE l.chunk_id = c.chunk_id
               )
           AND (CAST(:scope AS text) IS NULL OR s.source_key = :scope)
        """,
        scope=scope,
    )
    written = 0
    for row in rows:
        width = float(row["width_pt"] or 0)
        height = float(row["height_pt"] or 0)
        page = PageText(
            page=int(row["page_start"] or 1),
            text="",
            char_count=0,
            x0=0,
            y0=0,
            x1=width,
            y1=height,
        )
        loc_page, x0, y0, x1, y1 = default_locator_for_chunk(page.page, [page])
        if dry_run:
            written += 1
            continue
        exec_(
            session,
            """
            INSERT INTO doc.document_text_chunk_loc (chunk_id, loc_ordinal, page, x0, y0, x1, y1)
            VALUES (:chunk, 1, :page, :x0, :y0, :x1, :y1)
            ON CONFLICT (chunk_id, loc_ordinal) DO NOTHING
            """,
            chunk=row["chunk_id"],
            page=loc_page,
            x0=x0,
            y0=y0,
            x1=x1,
            y1=y1,
        )
        written += 1
    audit(
        session,
        "regintel",
        "extract.backfill_locators",
        scope or "all",
        {"written": written, "dry_run": dry_run},
    )
    return {"written": written, "dry_run": dry_run, "scope": scope}


def _version_file(session: Session, document_id: str) -> tuple[dict, Path] | None:
    row = first(
        session,
        """
        SELECT v.document_version_id, v.media_type, o.storage_uri, v.source_url
          FROM doc.document_version v
          JOIN raw.raw_object o ON o.sha256 = v.raw_sha256
         WHERE v.document_id = :doc
         ORDER BY v.retrieved_at DESC
         LIMIT 1
        """,
        doc=document_id,
    )
    if row is None:
        return None
    uri = str(row["storage_uri"])
    if not uri.startswith("file://"):
        return None
    path = Path(uri[len("file://") :])
    if not path.is_file():
        return None
    return dict(row), path


def extract_document(session: Session, settings: Settings, document_id: str, *, dry_run: bool = False) -> dict:
    found = _version_file(session, document_id)
    if found is None:
        return {"ok": False, "reason": "document_not_stored", "document_id": document_id}
    row, path = found
    media = str(row["media_type"] or "")
    if media == "application/pdf" or path.read_bytes()[:5] == b"%PDF":
        extracted = extract_pdf(path)
        method = "native"
        extractor = "pymupdf"
    else:
        extracted = extract_office(path)
        method = "native"
        extractor = "office"
    if extracted is None or not extracted.markdown.strip():
        return {"ok": False, "reason": "no_text", "document_id": document_id}
    if dry_run:
        audit(session, "regintel", "extract.run", document_id, {"dry_run": True, "chars": extracted.char_count})
        return {"ok": True, "dry_run": True, "chars": extracted.char_count, "document_id": document_id}
    supersede_text(session, row["document_version_id"], extracted, method=method, extractor=extractor)
    audit(session, "regintel", "extract.run", document_id, {"chars": extracted.char_count, "extractor": extractor})
    del settings
    return {"ok": True, "document_id": document_id, "chars": extracted.char_count, "extractor": extractor}


def parse_shard(value: str | None) -> tuple[int, int] | None:
    """`i/n` selects documents whose id hashes to residue i. None is every document."""
    if value is None or value == "":
        return None
    if "/" not in value:
        raise ValueError("shard must be i/n")
    left, right = value.split("/", 1)
    index, count = int(left), int(right)
    if count < 1 or index < 0 or index >= count:
        raise ValueError("shard must be i/n with 0 <= i < n")
    return index, count


def _ocr_filters(*, only_low_text: bool) -> str:
    text_filter = "COALESCE(t.char_count, 0) <= :max_chars" if only_low_text else "COALESCE(t.char_count, 0) = 0"
    return f"""
        FROM doc.document_version v
        JOIN doc.document d ON d.document_id = v.document_id
        JOIN registry.source s ON s.source_id = d.source_id
        JOIN raw.raw_object o ON o.sha256 = v.raw_sha256
        JOIN doc.document_text t ON t.document_version_id = v.document_version_id
         AND t.role = 'active' AND t.superseded_at IS NULL
       WHERE (
              CAST(:scope AS text) IS NULL
           OR s.source_key = :scope
           OR EXISTS (
                SELECT 1 FROM registry.integration i
                 WHERE i.source_id = s.source_id AND i.scope_key = :scope
           )
           OR EXISTS (
                SELECT 1 FROM workflow.harvest_item h
                 WHERE h.document_version_id = v.document_version_id
                   AND h.scope_key = :scope
           )
         )
         AND COALESCE(v.media_type, 'application/pdf') = 'application/pdf'
         AND {text_filter}
         AND t.method <> 'ocr'
         AND NOT (v.document_version_id = ANY(CAST(:seen AS uuid[])))
         AND (
              CAST(:shard_n AS int) IS NULL
           OR mod(mod(hashtext(v.document_version_id::text), :shard_n) + :shard_n, :shard_n) = :shard_i
         )
    """


def _shard_params(shard: tuple[int, int] | None) -> tuple[int | None, int | None]:
    if shard is None:
        return None, None
    return shard[0], shard[1]


def ocr_documents(
    session: Session,
    settings: Settings,
    *,
    scope: str | None = None,
    dry_run: bool = False,
    only_low_text: bool = False,
    max_chars: int = 80,
    per_minute: int = 0,
    limit: int | None = None,
    pause=None,
    shard: tuple[int, int] | None = None,
    workers: int = 1,
) -> dict:
    """OCR active PDF text that is empty, or nearly empty when only_low_text is set.

    Each stored document is committed, so a crash resumes at the next row.
    A row whose active method is already ocr is skipped. Each claim is a new
    query with FOR UPDATE SKIP LOCKED, so another worker can run beside this
    one and a later pass sees documents that became low-text after the start.
    ``shard`` is (index, count). ``workers`` runs that many shards together.
    Scope matches source_key, integration.scope_key, or harvest_item.scope_key.
    """
    if workers < 1:
        raise ValueError("workers must be at least 1")
    if workers > 1:
        if shard is not None:
            raise ValueError("pass workers or one shard, not both")
        def _one(index: int) -> dict:
            with session_scope(make_engine(settings.database_url)) as child:
                return ocr_documents(
                    child,
                    settings,
                    scope=scope,
                    dry_run=dry_run,
                    only_low_text=only_low_text,
                    max_chars=max_chars,
                    per_minute=per_minute,
                    limit=limit,
                    pause=pause,
                    shard=(index, workers),
                    workers=1,
                )

        with ThreadPoolExecutor(max_workers=workers) as pool:
            parts = list(pool.map(_one, range(workers)))
        return {
            "ocr": sum(int(part["ocr"]) for part in parts),
            "skipped": sum(int(part["skipped"]) for part in parts),
            "dry_run": dry_run,
            "scope": scope,
            "only_low_text": only_low_text,
            "limit": limit,
            "workers": workers,
            "shard": None,
        }
    filters = _ocr_filters(only_low_text=only_low_text)
    shard_i, shard_n = _shard_params(shard)
    params = {
        "scope": scope,
        "max_chars": max_chars,
        "seen": [],
        "shard_i": shard_i,
        "shard_n": shard_n,
    }
    if dry_run:
        rows = all_(
            session,
            f"SELECT v.document_version_id, o.storage_uri {filters} ORDER BY v.document_version_id",
            **params,
        )
        if limit is not None:
            rows = rows[:limit]
        done = sum(1 for row in rows if str(row["storage_uri"]).startswith("file://"))
        return {
            "ocr": done,
            "skipped": len(rows) - done,
            "dry_run": True,
            "scope": scope,
            "only_low_text": only_low_text,
            "limit": limit,
            "workers": 1,
            "shard": None if shard is None else f"{shard[0]}/{shard[1]}",
        }
    done = 0
    skipped = 0
    seen: list[UUID] = []
    gap = 60.0 / per_minute if per_minute and per_minute > 0 else 0.0
    attempted = 0
    while limit is None or attempted < limit:
        row = first(
            session,
            f"""
            SELECT v.document_version_id, o.storage_uri
            {filters}
            ORDER BY v.document_version_id
            LIMIT 1
            FOR UPDATE OF t SKIP LOCKED
            """,
            scope=scope,
            max_chars=max_chars,
            seen=seen,
            shard_i=shard_i,
            shard_n=shard_n,
        )
        if row is None:
            break
        version_id = row["document_version_id"]
        if version_id in seen:
            session.rollback()
            break
        seen.append(version_id)
        attempted += 1
        uri = str(row["storage_uri"])
        if not uri.startswith("file://"):
            skipped += 1
            session.rollback()
            continue
        path = Path(uri[len("file://") :])
        if attempted > 1 and gap > 0:
            if pause is not None:
                pause(gap)
            else:
                time.sleep(gap)
        extracted = ocr_pdf(path)
        if extracted is None or extracted.native_char_count <= 0:
            skipped += 1
            session.rollback()
            continue
        supersede_text(session, version_id, extracted, method="ocr", extractor="tesseract")
        session.commit()
        done += 1
    audit(
        session,
        "regintel",
        "extract.ocr",
        scope or "all",
        {
            "ocr": done,
            "skipped": skipped,
            "dry_run": False,
            "only_low_text": only_low_text,
            "max_chars": max_chars,
            "per_minute": per_minute,
            "limit": limit,
            "shard": None if shard is None else f"{shard[0]}/{shard[1]}",
            "workers": 1,
        },
    )
    return {
        "ocr": done,
        "skipped": skipped,
        "dry_run": False,
        "scope": scope,
        "only_low_text": only_low_text,
        "limit": limit,
        "workers": 1,
        "shard": None if shard is None else f"{shard[0]}/{shard[1]}",
    }


def store_office_bytes(
    session: Session,
    settings: Settings,
    *,
    source_id: UUID,
    path: Path,
    source_url: str,
    title: str,
    scope_key: str,
    run_id: UUID | None,
    source_document_ref: str,
):
    """Store a non-PDF and its text. Returns (version_id, method) or (None, reason)."""
    from regintel.extract.persist import store_extracted

    extracted = extract_office(path)
    if extracted is None:
        return None, "no_extractor"
    if not extracted.markdown.strip():
        return None, "no_text"
    version_id = store_extracted(
        session,
        store_for(settings),
        source_id=source_id,
        path=path,
        extracted=extracted,
        source_url=source_url,
        title=title,
        doc_kind="attachment",
        scope_key=scope_key,
        run_id=run_id,
        source_document_ref=source_document_ref,
    )
    if version_id is None:
        return None, "not_stored"
    return version_id, "native"
