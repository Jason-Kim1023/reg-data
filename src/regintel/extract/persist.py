"""Write a PDF into raw storage, doc.document*, and page-level chunk locators."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy.orm import Session

from regintel.db import exec_, first
from regintel.extract.locators import default_locator_for_chunk
from regintel.extract.office import media_type_for
from regintel.extract.pdf import Extraction, extract_pdf
from regintel.fetch.store import ObjectStore
from regintel.ingest.canonical import ensure_raw_object


def classify_bytes(data: bytes) -> str:
    """Magic-byte type. Access .mdb files are not PDFs and must not be opened as one."""
    if data.startswith(b"%PDF"):
        return "pdf"
    if b"Standard Jet" in data[:256] or data.startswith(b"\x00\x01\x00\x00"):
        return "mdb"
    return "unknown"


def strip_nuls(text: str) -> str:
    """PostgreSQL text columns reject NUL."""
    return text.replace("\x00", "")


def _gap(session, source_id, scope_key, run_id, filename, kind, url) -> None:
    exec_(
        session,
        """
        INSERT INTO quality.coverage_report (
            run_id, source_id, scope_key, history_mode, reachable_summary, gaps
        ) VALUES (
            :run, :source, :scope, 'sample', CAST(:summary AS jsonb), CAST(:gaps AS jsonb)
        )
        """,
        run=run_id,
        source=source_id,
        scope=scope_key,
        summary=json.dumps({"skipped": filename}),
        gaps=json.dumps(
            [
                {
                    "what": f"unsupported exhibit {filename}",
                    "why": f"content type {kind} is not a PDF; not extracted",
                    "host": url,
                }
            ]
        ),
    )


def canonical_document_ref(filename: str) -> tuple[str, bool]:
    """`*_Rcd.pdf` is a rendition of the same order, not a second document."""
    stem = filename[:-4] if filename.lower().endswith(".pdf") else filename
    if stem.endswith("_Rcd"):
        return stem[: -len("_Rcd")], True
    return stem, False


def _persist_version(
    session: Session,
    store: ObjectStore,
    *,
    data: bytes,
    media_type: str,
    source_id: UUID,
    source_url: str,
    title: str | None,
    doc_kind: str,
    retrieved_at: datetime | None,
    source_document_ref: str | None,
    filename: str,
    extracted: Extraction,
    extractor: str | None = None,
) -> UUID:
    sha, uri = store.put(data, media_type)
    ensure_raw_object(session, sha, uri, len(data), media_type)
    if source_document_ref:
        ref, rendition = source_document_ref, False
    else:
        ref, rendition = canonical_document_ref(filename)
    label = title or ref
    if rendition:
        label = f"{label} (Rcd rendition)"
    existing = first(
        session,
        "SELECT document_id FROM doc.document WHERE source_id = :source AND source_document_ref = :ref",
        source=source_id,
        ref=ref,
    )
    if existing:
        document_id = existing["document_id"]
    else:
        document_id = uuid4()
        exec_(
            session,
            """
            INSERT INTO doc.document (document_id, source_id, source_document_ref, title, doc_kind)
            VALUES (:id, :source, :ref, :title, :kind)
            """,
            id=document_id,
            source=source_id,
            ref=ref,
            title=label,
            kind=doc_kind,
        )
    already = first(
        session,
        """
        SELECT document_version_id FROM doc.document_version
         WHERE document_id = :doc AND raw_sha256 = :sha
        """,
        doc=document_id,
        sha=sha,
    )
    if already:
        return already["document_version_id"]
    version_id = uuid4()
    extracted.markdown = strip_nuls(extracted.markdown)
    for chunk in extracted.chunks:
        chunk.markdown = strip_nuls(chunk.markdown) or " "
    exec_(
        session,
        """
        INSERT INTO doc.document_version (
            document_version_id, document_id, raw_sha256, source_url, media_type,
            page_count, text_sha256, retrieved_at
        ) VALUES (
            :id, :doc, :sha, :url, :media, :pages, :text_sha, :retrieved
        )
        """,
        id=version_id,
        doc=document_id,
        sha=sha,
        url=source_url,
        media=media_type,
        pages=extracted.page_count,
        text_sha=extracted.markdown_sha256,
        retrieved=retrieved_at or datetime.now(UTC),
    )
    if extractor is None:
        extractor = "pymupdf" if media_type == "application/pdf" else "office"
    _write_text(
        session,
        version_id,
        extracted,
        method=extracted.method or "native",
        extractor=extractor,
    )
    return version_id


def store_pdf(
    session: Session,
    store: ObjectStore,
    *,
    source_id: UUID,
    path: Path,
    source_url: str,
    title: str | None = None,
    doc_kind: str = "order",
    retrieved_at: datetime | None = None,
    scope_key: str = "documents",
    run_id: UUID | None = None,
    source_document_ref: str | None = None,
) -> UUID | None:
    data = path.read_bytes()
    kind = classify_bytes(data)
    if kind != "pdf":
        _gap(session, source_id, scope_key, run_id, path.name, kind, source_url)
        return None
    extracted = extract_pdf(path)
    return _persist_version(
        session,
        store,
        data=data,
        media_type="application/pdf",
        source_id=source_id,
        source_url=source_url,
        title=title,
        doc_kind=doc_kind,
        retrieved_at=retrieved_at,
        source_document_ref=source_document_ref,
        filename=path.name,
        extracted=extracted,
    )


def store_extracted(
    session: Session,
    store: ObjectStore,
    *,
    source_id: UUID,
    path: Path,
    extracted: Extraction,
    source_url: str,
    title: str | None = None,
    doc_kind: str = "attachment",
    retrieved_at: datetime | None = None,
    scope_key: str = "documents",
    run_id: UUID | None = None,
    source_document_ref: str | None = None,
    media_type: str = "application/octet-stream",
) -> UUID | None:
    """Store bytes that are already extracted (docx, rtf, txt)."""
    del scope_key, run_id
    data = path.read_bytes()
    if media_type == "application/octet-stream":
        media_type = media_type_for(path.suffix)
    return _persist_version(
        session,
        store,
        data=data,
        media_type=media_type,
        source_id=source_id,
        source_url=source_url,
        title=title,
        doc_kind=doc_kind,
        retrieved_at=retrieved_at,
        source_document_ref=source_document_ref,
        filename=path.name,
        extracted=extracted,
    )


def supersede_text(
    session: Session,
    version_id: UUID,
    extracted: Extraction,
    *,
    method: str,
    extractor: str,
) -> None:
    """Retire the active markdown and store a new extraction. One active row remains."""
    exec_(
        session,
        """
        UPDATE doc.document_text
           SET role = 'retired', superseded_at = now()
         WHERE document_version_id = :version AND role = 'active' AND superseded_at IS NULL
        """,
        version=version_id,
    )
    _write_text(session, version_id, extracted, method=method, extractor=extractor)


def _write_text(
    session: Session,
    version_id: UUID,
    extracted: Extraction,
    *,
    method: str = "native",
    extractor: str = "pymupdf",
) -> None:
    for page in extracted.pages:
        exec_(
            session,
            """
            INSERT INTO doc.document_page (
                document_version_id, page, width_pt, height_pt, native_char_count,
                text_coverage, is_scanned, ocr_needed, method_used, native_quality
            ) VALUES (
                :version, :page, :x1, :y1, :chars, :coverage, :scanned, false, :method, :quality
            )
            ON CONFLICT (document_version_id, page) DO UPDATE
               SET method_used = EXCLUDED.method_used,
                   is_scanned = EXCLUDED.is_scanned,
                   native_char_count = EXCLUDED.native_char_count
            """,
            version=version_id,
            page=page.page,
            x1=page.x1,
            y1=page.y1,
            chars=page.char_count,
            coverage=1.0 if page.char_count else 0.0,
            scanned=method == "ocr",
            method=method if method in {"native", "ocr", "vision"} else "native",
            quality=extracted.quality_score,
        )
    text_id = uuid4()
    exec_(
        session,
        """
        INSERT INTO doc.document_text (
            document_text_id, document_version_id, extractor, extractor_version, method, role,
            markdown, markdown_sha256, quality_score, language, page_count, char_count, validation_status
        ) VALUES (
            :id, :version, :extractor, :extractor_version, :method, 'active',
            :markdown, :sha, :quality, 'en', :pages, :chars, 'validated'
        )
        """,
        id=text_id,
        version=version_id,
        extractor=extractor,
        extractor_version=method,
        method=method if method in {"native", "ocr", "vision", "hybrid"} else "native",
        markdown=extracted.markdown,
        sha=extracted.markdown_sha256,
        quality=extracted.quality_score,
        pages=extracted.page_count,
        chars=extracted.char_count,
    )
    for chunk in extracted.chunks:
        chunk_id = uuid4()
        exec_(
            session,
            """
            INSERT INTO doc.document_text_chunk (
                chunk_id, document_text_id, document_version_id, ordinal, page_start, page_end,
                heading_path, char_start, char_end, markdown
            ) VALUES (
                :id, :text, :version, :ordinal, :p0, :p1, :headings, :c0, :c1, :markdown
            )
            """,
            id=chunk_id,
            text=text_id,
            version=version_id,
            ordinal=chunk.ordinal,
            p0=chunk.page_start,
            p1=chunk.page_end,
            headings=["Page " + str(chunk.page_start)],
            c0=chunk.char_start,
            c1=chunk.char_end,
            markdown=chunk.markdown,
        )
        locs = list(chunk.locators)
        if not locs:
            # Non-PDF / OCR callers that omitted locators still need a loc_ordinal=1
            # row so `regintel qa` can cite the chunk.
            locs = [default_locator_for_chunk(chunk.page_start, extracted.pages)]
        for loc_ordinal, (page, x0, y0, x1, y1) in enumerate(locs, start=1):
            exec_(
                session,
                """
                INSERT INTO doc.document_text_chunk_loc (chunk_id, loc_ordinal, page, x0, y0, x1, y1)
                VALUES (:chunk, :ord, :page, :x0, :y0, :x1, :y1)
                """,
                chunk=chunk_id,
                ord=loc_ordinal,
                page=page,
                x0=x0,
                y0=y0,
                x1=x1,
                y1=y1,
            )
