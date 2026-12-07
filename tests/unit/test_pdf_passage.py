"""Native PDF chunks cite the words in the passage, not the whole page."""

from __future__ import annotations

from pathlib import Path

import pymupdf

from regintel.extract.pdf import extract_pdf


def test_native_pdf_locator_is_tighter_than_the_page(tmp_path: Path):
    document = pymupdf.open()
    page = document.new_page(width=612, height=792)
    page.insert_text((72, 72), "The xylophone waiver is only this sentence.")
    path = tmp_path / "passage.pdf"
    document.save(path)
    document.close()
    extracted = extract_pdf(path)
    assert extracted.chunks
    page_no, x0, y0, x1, y1 = extracted.chunks[0].locators[0]
    assert page_no == 1
    assert x1 > x0 and y1 > y0
    assert (x1 - x0) * (y1 - y0) < 612 * 792
    assert x0 >= 0 and y0 >= 0
