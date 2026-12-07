"""Office text and OCR chunk assembly. No database and no Tesseract binary."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

from regintel.extract.locators import OcrPage, PageRect, WordBox
from regintel.extract.ocr import extraction_from_ocr_pages, ocr_pdf
from regintel.extract.office import (
    docx_to_text,
    extract_office,
    extraction_from_text,
    rtf_to_text,
    suffix_for,
)


def _docx(text: str) -> bytes:
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("word/document.xml", document)
    return buf.getvalue()


def test_docx_rtf_and_txt_carry_a_locator(tmp_path: Path):
    docx = tmp_path / "note.docx"
    docx.write_bytes(_docx("Hello filing"))
    extracted = extract_office(docx)
    assert extracted is not None
    assert "Hello filing" in extracted.markdown
    assert extracted.chunks[0].locators == [(1, 0.0, 0.0, 0.0, 0.0)]

    rtf = tmp_path / "note.rtf"
    rtf.write_bytes(br"{\rtf1\ansi Hello \b filing\b0\par Second}")
    assert "Hello" in rtf_to_text(rtf.read_bytes())
    assert "Second" in extract_office(rtf).markdown

    txt = tmp_path / "note.txt"
    txt.write_text("plain attachment\n", encoding="utf-8")
    assert extract_office(txt).native_char_count > 0
    assert suffix_for("https://www.fcc.gov/ecfs/document/1/1.txt", b"plain") == ".txt"
    assert suffix_for("https://example.test/file.bin", b"\x00\x01\x02\xff") == ".bin"
    assert suffix_for("https://example.test/scan.pdf", b"%PDF-1.7\n") == ".pdf"
    assert suffix_for("https://example.test/scan.pdf", b"PK\x03\x04not-a-docx") == ".zip"
    assert suffix_for("https://example.test/scan.pdf", b"\xd0\xcf\x11\xe0Standard Jet DB") == ".mdb"
    blob = tmp_path / "nope.bin"
    blob.write_bytes(b"\x00\x01\x02\xff")
    assert extract_office(blob) is None


def test_docx_bytes_round_trip():
    assert docx_to_text(_docx("Space station narrative")) == "Space station narrative"


def test_ocr_pages_use_word_boxes():
    rect = PageRect(0, 0, 612, 792)
    words = [WordBox("Hello", 10, 20, 40, 30, 0, 5)]
    page = OcrPage(2, "Hello", words, rect, 0.9)
    extracted = extraction_from_ocr_pages([page])
    assert extracted.method == "ocr"
    assert extracted.chunks[0].locators == [(2, 10, 20, 40, 30)]
    assert extraction_from_text("one").chunks[0].locators[0][0] == 1


def test_ocr_pdf_skips_when_tools_are_missing(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("regintel.extract.ocr.tools_available", lambda: False)
    target = tmp_path / "empty.pdf"
    target.write_bytes(b"%PDF")
    assert ocr_pdf(target) is None
