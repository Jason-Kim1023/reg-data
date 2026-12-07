"""Tesseract word boxes map into the same PDF-point space store_pdf uses."""

from __future__ import annotations

from types import SimpleNamespace

from regintel.extract.locators import (
    OcrPage,
    PageRect,
    assemble_words,
    default_locator_for_chunk,
    image_box_to_pdf,
    locator_for_chunk,
    nonpaged_locator,
)


def test_image_box_to_pdf_letter_200dpi():
    # 8.5x11 in at 200 dpi is 1700x2200 px; page.rect is 612x792 pt.
    rect = PageRect(0, 0, 612, 792)
    # A word covering the full page:
    x0, y0, x1, y1 = image_box_to_pdf(0, 0, 1700, 2200, rect, 1700, 2200)
    assert (x0, y0, x1, y1) == (0, 0, 612, 792)
    # 200 px from the left = 1 inch = 72 pt
    x0, y0, x1, y1 = image_box_to_pdf(200, 0, 100, 50, rect, 1700, 2200)
    assert abs(x0 - 72) < 1e-6
    assert abs(x1 - 72 - 36) < 1e-6  # 100 px = 0.5 in = 36 pt
    assert abs(y1 - 18) < 1e-6  # 50 px = 0.25 in = 18 pt


def test_image_box_to_pdf_nonzero_origin():
    rect = PageRect(10, 20, 622, 812)
    x0, y0, x1, y1 = image_box_to_pdf(0, 0, 1700, 2200, rect, 1700, 2200)
    assert (x0, y0, x1, y1) == (10, 20, 622, 812)


def test_assemble_and_chunk_union():
    rect = PageRect(0, 0, 612, 792)
    raw = [
        {
            "block": "1",
            "par": "1",
            "line": "1",
            "left": 0,
            "top": 0,
            "width": 100,
            "height": 20,
            "conf": 90,
            "text": "Hello",
        },
        {
            "block": "1",
            "par": "1",
            "line": "1",
            "left": 110,
            "top": 0,
            "width": 100,
            "height": 20,
            "conf": 90,
            "text": "world",
        },
        {
            "block": "1",
            "par": "1",
            "line": "2",
            "left": 0,
            "top": 40,
            "width": 200,
            "height": 20,
            "conf": 80,
            "text": "Footer",
        },
    ]
    text, words, conf = assemble_words(raw, rect, 612, 792)
    assert text == "Hello world\nFooter"
    assert abs(conf - 0.8666) < 1e-3 or abs(conf - (260 / 3 / 100)) < 1e-6
    page = OcrPage(1, text, words, rect, conf)
    # Chunk covering just the first line should not include Footer.
    loc = locator_for_chunk("Hello world", page)
    assert loc[0] == 1
    assert loc[1] == words[0].x0
    assert loc[2] == words[0].y0
    assert loc[3] == words[1].x1
    assert loc[4] == max(words[0].y1, words[1].y1)
    assert loc[4] < words[2].y0  # tight to the first line


def test_locator_falls_back_to_page_rect_when_no_words():
    rect = PageRect(0, 0, 612, 792)
    page = OcrPage(3, "", [], rect, None)
    assert locator_for_chunk("anything", page) == (3, 0, 0, 612, 792)


def test_nonpaged_and_default_locator():
    assert nonpaged_locator(1) == (1, 0.0, 0.0, 0.0, 0.0)
    pages = [SimpleNamespace(page=1, x0=0, y0=0, x1=0, y1=0)]
    assert default_locator_for_chunk(1, pages) == (1, 0.0, 0.0, 0.0, 0.0)
    pages = [SimpleNamespace(page=2, x0=0, y0=0, x1=612, y1=792)]
    assert default_locator_for_chunk(2, pages) == (2, 0.0, 0.0, 612.0, 792.0)
