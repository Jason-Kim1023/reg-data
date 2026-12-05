"""Native PDF text to Markdown with page locators. OCR is available but unused on these fixtures."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

import pymupdf


@dataclass
class PageText:
    page: int
    text: str
    char_count: int
    x0: float
    y0: float
    x1: float
    y1: float


@dataclass
class ChunkDraft:
    ordinal: int
    page_start: int
    page_end: int
    char_start: int
    char_end: int
    markdown: str
    locators: list[tuple[int, float, float, float, float]] = field(default_factory=list)


@dataclass
class Extraction:
    markdown: str
    markdown_sha256: str
    char_count: int
    native_char_count: int
    page_count: int
    pages: list[PageText]
    chunks: list[ChunkDraft]
    quality_score: float
    method: str = "native"


def _page_texts(path: str) -> list[PageText]:
    doc = pymupdf.open(path)
    pages: list[PageText] = []
    try:
        for index, page in enumerate(doc, start=1):
            raw = page.get_text("text")
            stripped = raw.strip()
            rect = page.rect
            pages.append(
                PageText(
                    page=index,
                    text=stripped,
                    char_count=len(stripped),
                    x0=float(rect.x0),
                    y0=float(rect.y0),
                    x1=float(rect.x1),
                    y1=float(rect.y1),
                )
            )
    finally:
        doc.close()
    return pages


@lru_cache(maxsize=16)
def cached_pages(path: str, mtime_ns: int) -> tuple[PageText, ...]:
    del mtime_ns  # part of the cache key so a replaced file is re-read
    return tuple(_page_texts(path))


def extract_pdf(path: Path, *, target_chars: int = 2000, overlap: int = 200) -> Extraction:
    stat = path.stat()
    pages = list(cached_pages(str(path.resolve()), stat.st_mtime_ns))
    pieces = [p.text for p in pages]
    markdown = "\n\n".join(pieces)
    digest = hashlib.sha256(markdown.encode("utf-8")).hexdigest()
    native = sum(p.char_count for p in pages)
    chunks: list[ChunkDraft] = []
    cursor = 0
    ordinal = 0
    for page, piece in zip(pages, pieces, strict=True):
        # Locate this page inside the joined markdown.
        start = markdown.find(piece, cursor)
        if start < 0:
            start = cursor
        parts = _split(piece, target_chars, overlap) if piece else [""]
        local = 0
        for part in parts:
            ordinal += 1
            part_start = start + local
            chunks.append(
                ChunkDraft(
                    ordinal=ordinal,
                    page_start=page.page,
                    page_end=page.page,
                    char_start=part_start,
                    char_end=part_start + len(part),
                    markdown=part if part else " ",
                    locators=[(page.page, page.x0, page.y0, page.x1, page.y1)],
                )
            )
            local += max(len(part) - overlap, 1) if len(parts) > 1 else len(part)
        cursor = start + len(piece)
    quality = 0.95 if native > 0 else 0.1
    return Extraction(
        markdown=markdown,
        markdown_sha256=digest,
        char_count=len(markdown),
        native_char_count=native,
        page_count=len(pages),
        pages=pages,
        chunks=chunks,
        quality_score=quality,
    )


def _split(text: str, target: int, overlap: int) -> list[str]:
    if len(text) <= target:
        return [text]
    parts: list[str] = []
    i = 0
    while i < len(text):
        parts.append(text[i : i + target])
        if i + target >= len(text):
            break
        i += target - overlap
    return parts
