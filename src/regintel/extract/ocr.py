"""OCR a PDF with Tesseract word boxes, in the same point space as native text.

Missing `pdftoppm` or `tesseract` returns None. The caller records that as
"OCR not run", not as a failed download. ocrmypdf is not required.
"""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path

from regintel.extract.locators import OcrPage, locator_for_chunk, run_tesseract_page
from regintel.extract.pdf import ChunkDraft, Extraction, PageText, _split


def tools_available() -> bool:
    return shutil.which("pdftoppm") is not None and shutil.which("tesseract") is not None


def extraction_from_ocr_pages(pages: list[OcrPage], *, target_chars: int = 2000, overlap: int = 200) -> Extraction:
    """Build an Extraction whose chunks carry tight word-box locators."""
    page_texts: list[PageText] = []
    pieces: list[str] = []
    for page in pages:
        text = page.text or ""
        pieces.append(text)
        page_texts.append(
            PageText(
                page=page.page,
                text=text,
                char_count=len(text.strip()),
                x0=page.rect.x0,
                y0=page.rect.y0,
                x1=page.rect.x1,
                y1=page.rect.y1,
            )
        )
    markdown = "\n\n".join(pieces)
    digest = hashlib.sha256(markdown.encode("utf-8")).hexdigest()
    chunks: list[ChunkDraft] = []
    ordinal = 0
    cursor = 0
    confs = [p.mean_conf for p in pages if p.mean_conf is not None]
    for page, piece in zip(pages, pieces, strict=True):
        start = markdown.find(piece, cursor) if piece else cursor
        if start < 0:
            start = cursor
        parts = _split(piece, target_chars, overlap) if piece else [""]
        local = 0
        for part in parts:
            ordinal += 1
            loc = locator_for_chunk(part, page)
            part_start = start + local
            chunks.append(
                ChunkDraft(
                    ordinal=ordinal,
                    page_start=page.page,
                    page_end=page.page,
                    char_start=part_start,
                    char_end=part_start + len(part),
                    markdown=part if part else " ",
                    locators=[loc],
                )
            )
            local += max(len(part) - overlap, 1) if len(parts) > 1 else len(part)
        cursor = start + len(piece)
    native = sum(p.char_count for p in page_texts)
    quality = (sum(confs) / len(confs)) if confs else (0.7 if native else 0.1)
    quality = max(0.0, min(1.0, quality))
    return Extraction(
        markdown=markdown,
        markdown_sha256=digest,
        char_count=len(markdown),
        native_char_count=native,
        page_count=len(pages),
        pages=page_texts,
        chunks=chunks,
        quality_score=quality,
        method="ocr",
    )


def ocr_pdf(path: Path) -> Extraction | None:
    """Rasterize every page and OCR it. None when the tools are absent or the text is empty."""
    if not tools_available():
        return None
    import pymupdf

    doc = pymupdf.open(str(path))
    try:
        count = doc.page_count
    finally:
        doc.close()
    pages = [run_tesseract_page(path, page) for page in range(1, count + 1)]
    if not any((page.text or "").strip() for page in pages):
        return None
    return extraction_from_ocr_pages(pages)
