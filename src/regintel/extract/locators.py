"""Page locators for document_text_chunk_loc.

store_pdf records one locator per chunk in PyMuPDF page space: origin at the
top-left of page.rect, units in PDF points (1/72 in). Native PDF chunks use
the union of the word boxes that make up that passage. A page with no words
falls back to the page rectangle.

This module also:

* converts Tesseract TSV word boxes (pixel space of a rasterized page) into
  that same PDF-point convention, then unions the words that make up a chunk
  so OCR/hybrid chunks get a tight box around their text span;
* supplies a whole-document locator for non-paginated files (docx/rtf/txt),
  which have no geometric box. The schema requires page/x0/y0/x1/y1 and
  `regintel qa` joins on loc_ordinal = 1 and cites l.page, so we store
  page = 1 (or the chunk's page_start) with a degenerate 0-area box.
"""

from __future__ import annotations

import csv
import io
import os
import struct
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

DEFAULT_OCR_DPI = 200

# Virtual locator for files with no page geometry. qa.py needs loc_ordinal=1
# and uses l.page as the citation page number.
NONPAGED_BOX = (0.0, 0.0, 0.0, 0.0)


@dataclass(frozen=True)
class PageRect:
    x0: float
    y0: float
    x1: float
    y1: float

    @property
    def width(self) -> float:
        return self.x1 - self.x0

    @property
    def height(self) -> float:
        return self.y1 - self.y0

    def as_locator(self, page: int) -> tuple[int, float, float, float, float]:
        return (page, self.x0, self.y0, self.x1, self.y1)


@dataclass
class WordBox:
    text: str
    x0: float
    y0: float
    x1: float
    y1: float
    start: int  # char offset in page_text
    end: int


@dataclass
class OcrPage:
    page: int  # 1-based
    text: str
    words: list[WordBox]
    rect: PageRect
    mean_conf: float | None


def nonpaged_locator(page: int = 1) -> tuple[int, float, float, float, float]:
    """Whole-document locator for docx/rtf/txt (no geometric page box)."""
    x0, y0, x1, y1 = NONPAGED_BOX
    return (int(page or 1), x0, y0, x1, y1)


def default_locator_for_chunk(page_start: int, pages: list) -> tuple[int, float, float, float, float]:
    """Prefer a real page rect from Extraction.pages; else a non-paged locator.

    `pages` is a sequence of objects with .page/.x0/.y0/.x1/.y1 (PageText).
    A zero-area page box is treated as missing geometry.
    """
    page = int(page_start or 1)
    for p in pages or []:
        if getattr(p, "page", None) == page:
            x0, y0, x1, y1 = float(p.x0), float(p.y0), float(p.x1), float(p.y1)
            if x1 > x0 or y1 > y0:
                return (page, x0, y0, x1, y1)
            break
    return nonpaged_locator(page)


def png_size(path: Path) -> tuple[int, int]:
    with path.open("rb") as f:
        sig = f.read(8)
        if sig != b"\x89PNG\r\n\x1a\n":
            raise ValueError(f"not a PNG: {path}")
        length, typ = struct.unpack(">I4s", f.read(8))
        if typ != b"IHDR" or length < 8:
            raise ValueError(f"no IHDR in {path}")
        w, h = struct.unpack(">II", f.read(8))
        return int(w), int(h)


def image_box_to_pdf(
    left: float,
    top: float,
    width: float,
    height: float,
    rect: PageRect,
    img_w: int,
    img_h: int,
) -> tuple[float, float, float, float]:
    """Map a top-left pixel box onto PyMuPDF page.rect (PDF points, top-left origin)."""
    if img_w <= 0 or img_h <= 0:
        raise ValueError("image size must be positive")
    sx = rect.width / img_w
    sy = rect.height / img_h
    x0 = rect.x0 + left * sx
    y0 = rect.y0 + top * sy
    x1 = rect.x0 + (left + width) * sx
    y1 = rect.y0 + (top + height) * sy
    return (x0, y0, x1, y1)


def parse_tesseract_tsv(tsv: str) -> list[dict]:
    """Word rows (level 5) from `tesseract ... tsv` stdout."""
    rows = list(csv.reader(io.StringIO(tsv), delimiter="\t", quoting=csv.QUOTE_NONE))
    if not rows:
        return []
    # Tesseract TSV: level, page_num, block_num, par_num, line_num, word_num,
    # left, top, width, height, conf, text
    out = []
    for row in rows[1:]:
        if len(row) < 12:
            continue
        if row[0] != "5":
            continue
        text = row[11].strip()
        if not text:
            continue
        try:
            left, top, width, height = (float(row[6]), float(row[7]), float(row[8]), float(row[9]))
        except ValueError:
            continue
        conf = None
        try:
            c = float(row[10])
            if c >= 0:
                conf = c
        except ValueError:
            pass
        out.append(
            {
                "block": row[2],
                "par": row[3],
                "line": row[4],
                "left": left,
                "top": top,
                "width": width,
                "height": height,
                "conf": conf,
                "text": text,
            }
        )
    return out


def assemble_words(
    raw_words: list[dict], rect: PageRect, img_w: int, img_h: int
) -> tuple[str, list[WordBox], float | None]:
    """Rebuild page text the same way ocr_db.py does, with PDF-point boxes and offsets."""
    lines: dict[tuple, list[dict]] = {}
    confs: list[float] = []
    for w in raw_words:
        lines.setdefault((w["block"], w["par"], w["line"]), []).append(w)
        if w["conf"] is not None:
            confs.append(w["conf"])
    parts: list[str] = []
    boxes: list[WordBox] = []
    cursor = 0
    first_line = True
    for key in lines:
        if not first_line:
            parts.append("\n")
            cursor += 1
        first_line = False
        first_word = True
        for w in lines[key]:
            if not first_word:
                parts.append(" ")
                cursor += 1
            first_word = False
            x0, y0, x1, y1 = image_box_to_pdf(
                w["left"],
                w["top"],
                w["width"],
                w["height"],
                rect,
                img_w,
                img_h,
            )
            start = cursor
            parts.append(w["text"])
            cursor += len(w["text"])
            boxes.append(WordBox(w["text"], x0, y0, x1, y1, start, cursor))
    text = "".join(parts)
    mean = (sum(confs) / len(confs) / 100.0) if confs else None
    return text, boxes, mean


def locator_for_chunk(
    chunk_text: str,
    page: OcrPage,
    *,
    fallback: PageRect | None = None,
) -> tuple[int, float, float, float, float]:
    """Union of Tesseract word boxes whose spans overlap this chunk's text on the page.

    Falls back to the union of every word on the page, then to the full page rect
    (the store_pdf convention), if the stored markdown cannot be aligned.
    """
    rect = fallback or page.rect
    pg = page.page
    text = chunk_text or ""
    idx = -1
    length = 0
    if text:
        idx = page.text.find(text)
        length = len(text)
        if idx < 0:
            probe = text.strip()
            if probe:
                idx = page.text.find(probe)
                length = len(probe)
        if idx < 0 and len(text.strip()) >= 40:
            probe = text.strip()[:80]
            idx = page.text.find(probe)
            if idx >= 0:
                # If the chunk is a prefix of the remainder, take the full chunk length.
                rest = page.text[idx:]
                if rest.startswith(text):
                    length = len(text)
                else:
                    length = len(probe)
    selected: list[WordBox]
    if idx >= 0 and page.words:
        c0, c1 = idx, idx + length
        selected = [w for w in page.words if w.end > c0 and w.start < c1]
    else:
        selected = list(page.words)
    if not selected:
        return rect.as_locator(pg)
    return (
        pg,
        min(w.x0 for w in selected),
        min(w.y0 for w in selected),
        max(w.x1 for w in selected),
        max(w.y1 for w in selected),
    )


def pdf_page_rect(path: Path, page: int):
    """1-based page rect from PyMuPDF, the same convention store_pdf uses."""
    import pymupdf

    doc = pymupdf.open(str(path))
    try:
        if page < 1 or page > doc.page_count:
            raise IndexError(f"page {page} out of range for {path}")
        r = doc[page - 1].rect
        return PageRect(float(r.x0), float(r.y0), float(r.x1), float(r.y1))
    finally:
        doc.close()


def run_tesseract_page(
    pdf_path: Path,
    page: int,
    *,
    dpi: int = DEFAULT_OCR_DPI,
    rect: PageRect | None = None,
) -> OcrPage:
    """Rasterize one PDF page (pdftoppm, same as ocr_db.py) and OCR it with Tesseract TSV."""
    if rect is None:
        rect = pdf_page_rect(pdf_path, page)
    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        subprocess.run(
            ["pdftoppm", "-r", str(dpi), "-f", str(page), "-l", str(page), "-png", str(pdf_path), str(td_path / "p")],
            capture_output=True,
            check=False,
        )
        imgs = sorted(td_path.glob("p*.png"))
        if not imgs:
            return OcrPage(page, "", [], rect, None)
        img = imgs[0]
        img_w, img_h = png_size(img)
        env = {**os.environ, "OMP_THREAD_LIMIT": "1"}
        proc = subprocess.run(
            ["tesseract", str(img), "-", "-l", "eng", "--psm", "3", "tsv"],
            capture_output=True,
            text=True,
            env=env,
        )
        raw = parse_tesseract_tsv(proc.stdout)
        text, words, conf = assemble_words(raw, rect, img_w, img_h)
        return OcrPage(page, text, words, rect, conf)
