"""Bulk OCR selects low text by scope, commits each document, and keeps page boxes."""

from __future__ import annotations

import pymupdf
import pytest
from sqlalchemy import text

from regintel.config import load_settings
from regintel.extract.locators import OcrPage, PageRect, WordBox
from regintel.extract.ocr import extraction_from_ocr_pages
from regintel.extract.persist import store_pdf
from regintel.extract.service import ocr_documents
from regintel.fetch.store import store_for
from regintel.runtime.platform import seed_platform


def _pdf(path, word: str) -> None:
    document = pymupdf.open()
    page = document.new_page()
    page.insert_text((72, 72), word)
    document.save(path)
    document.close()


def _ocr_page() -> object:
    rect = PageRect(0, 0, 612, 792)
    page = OcrPage(4, "Hello from the scan", [WordBox("Hello", 10, 20, 40, 30, 0, 5)], rect, 0.8)
    return extraction_from_ocr_pages([page])


def test_low_text_ocr_is_scoped_resumable_and_keeps_the_page(db, tmp_path, monkeypatch):
    platform = seed_platform(db)
    settings = load_settings()
    store = store_for(settings)
    versions = {}
    for name, word in (("a.pdf", "Hi"), ("b.pdf", "Yo")):
        path = tmp_path / name
        _pdf(path, word)
        versions[name] = store_pdf(
            db,
            store,
            source_id=platform.sources["fcc.icfs"],
            path=path,
            source_url=f"https://example.test/{name}",
            title=name,
            doc_kind="exhibit",
            scope_key="icfs.sat",
        )
        assert versions[name] is not None

    untouched = ocr_documents(db, settings, scope="icfs.sat", per_minute=0)
    assert untouched["ocr"] == 0
    missed = ocr_documents(db, settings, scope="not-a-scope", only_low_text=True, per_minute=0)
    assert missed["ocr"] == 0

    state = {"fail": True, "calls": 0}
    pauses: list[float] = []

    def fake_ocr(path):
        del path
        state["calls"] += 1
        if state["fail"] and state["calls"] == 2:
            raise RuntimeError("stopped")
        return _ocr_page()

    monkeypatch.setattr("regintel.extract.service.ocr_pdf", fake_ocr)
    with pytest.raises(RuntimeError, match="stopped"):
        ocr_documents(
            db,
            settings,
            scope="icfs.sat",
            only_low_text=True,
            per_minute=60,
            pause=pauses.append,
        )
    db.rollback()
    assert pauses == [1.0]
    stored = db.execute(
        text(
            """
            SELECT t.document_version_id, t.method, l.page
              FROM doc.document_text t
              JOIN doc.document_text_chunk c ON c.document_text_id = t.document_text_id
              JOIN doc.document_text_chunk_loc l ON l.chunk_id = c.chunk_id
             WHERE t.role = 'active' AND t.superseded_at IS NULL AND t.method = 'ocr'
            """
        )
    ).all()
    assert len(stored) == 1
    assert stored[0].page == 4
    assert stored[0].document_version_id in set(versions.values())

    state["fail"] = False
    again = ocr_documents(db, settings, scope="icfs.sat", only_low_text=True, per_minute=0)
    assert again["ocr"] == 1
    third = ocr_documents(db, settings, scope="icfs.sat", only_low_text=True, per_minute=0)
    assert third["ocr"] == 0

    path = tmp_path / "c.pdf"
    _pdf(path, "Later")
    extra = store_pdf(
        db,
        store,
        source_id=platform.sources["fcc.icfs"],
        path=path,
        source_url="https://example.test/c.pdf",
        title="c.pdf",
        doc_kind="exhibit",
        scope_key="icfs.sat",
    )
    assert extra is not None
    later = ocr_documents(db, settings, scope="icfs.sat", only_low_text=True, per_minute=0)
    assert later["ocr"] == 1


def test_shards_partition_low_text_documents(db, tmp_path, monkeypatch):
    platform = seed_platform(db)
    settings = load_settings()
    store = store_for(settings)
    for name in ("a.pdf", "b.pdf"):
        path = tmp_path / name
        _pdf(path, "Hi")
        stored = store_pdf(
            db,
            store,
            source_id=platform.sources["fcc.icfs"],
            path=path,
            source_url=f"https://example.test/{name}",
            title=name,
            doc_kind="exhibit",
            scope_key="icfs.sat",
        )
        assert stored is not None
    counted = [
        ocr_documents(
            db, settings, scope="icfs.sat", only_low_text=True, per_minute=0, dry_run=True, shard=(index, 3)
        )["ocr"]
        for index in range(3)
    ]
    assert sum(counted) == 2
    monkeypatch.setattr("regintel.extract.service.ocr_pdf", lambda path: _ocr_page())
    done = [
        ocr_documents(
            db, settings, scope="icfs.sat", only_low_text=True, per_minute=0, shard=(index, 3)
        )["ocr"]
        for index in range(3)
    ]
    assert sum(done) == 2
    assert ocr_documents(db, settings, scope="icfs.sat", only_low_text=True, per_minute=0)["ocr"] == 0


def test_workers_claim_disjoint_documents(db, tmp_path, monkeypatch):
    platform = seed_platform(db)
    settings = load_settings()
    store = store_for(settings)
    for name in ("a.pdf", "b.pdf"):
        path = tmp_path / name
        _pdf(path, "Hi")
        stored = store_pdf(
            db,
            store,
            source_id=platform.sources["fcc.icfs"],
            path=path,
            source_url=f"https://example.test/{name}",
            title=name,
            doc_kind="exhibit",
            scope_key="icfs.sat",
        )
        assert stored is not None
    db.commit()
    monkeypatch.setattr("regintel.extract.service.ocr_pdf", lambda path: _ocr_page())
    result = ocr_documents(db, settings, scope="icfs.sat", only_low_text=True, per_minute=0, workers=2)
    assert result["ocr"] == 2
    assert result["workers"] == 2
