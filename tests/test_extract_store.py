"""Stored office files and locator backfill write the rows qa cites."""

from __future__ import annotations

import hashlib
import io
import zipfile
from pathlib import Path

import pymupdf
from sqlalchemy import text

from regintel.config import load_settings
from regintel.connectors.spec_loader import load_specs
from regintel.extract.persist import store_pdf
from regintel.extract.service import backfill_locators
from regintel.fetch.http import FetchResponse
from regintel.fetch.store import store_for
from regintel.runtime.platform import seed_platform
from regintel.runtime.worker import Worker
from regintel.workflow.engine import create_request, create_run, enqueue_step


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


def test_worker_stores_txt_with_a_locator(db, monkeypatch):
    monkeypatch.setenv("FCC_API_DATA_GOV_KEY", "test-key-not-demo")
    settings = load_settings()
    platform = seed_platform(db, load_specs(settings.specs_dir))
    request_id = create_request(
        db,
        target_ref="fcc.ecfs/ecfs.docket.23-320",
        idempotency_key="extract-txt",
        history_mode="full_history",
        requested_by="test",
    )
    run_id = create_run(
        db,
        request_id=request_id,
        source_id=platform.sources["fcc.ecfs"],
        scope_key="ecfs.docket.23-320",
        idempotency_key="extract-txt-run",
    )
    url = "https://www.fcc.gov/ecfs/document/100/1.txt"
    enqueue_step(
        db,
        run_id=run_id,
        step_name="document:txt",
        queue="browser",
        idempotency_key=f"{run_id}:document:txt",
        priority=50,
        payload={"url": url, "scope_key": "ecfs.docket.23-320", "host": "www.fcc.gov", "min_interval_ms": 0},
    )

    def forbidden(target: str) -> FetchResponse:
        return FetchResponse(403, {}, b"denied", target)

    def browser(target: str):
        return 200, b"A plain text filing.\n", None

    worker = Worker(settings, document_get=forbidden, browser=browser, ocr=lambda path: None)
    worker.run_until_idle(db, limit=5)
    row = db.execute(
        text(
            """
            SELECT t.markdown, t.extractor, l.page, l.loc_ordinal
              FROM doc.document_text t
              JOIN doc.document_text_chunk c ON c.document_text_id = t.document_text_id
              JOIN doc.document_text_chunk_loc l ON l.chunk_id = c.chunk_id
             WHERE t.role = 'active'
            """
        )
    ).mappings().one()
    assert "plain text filing" in row["markdown"]
    assert row["extractor"] == "office"
    assert row["loc_ordinal"] == 1
    assert row["page"] == 1
    ledger = db.execute(
        text(
            """
            SELECT source_url, status, method, raw_sha256
              FROM workflow.harvest_item
            """
        )
    ).mappings().one()
    assert ledger["source_url"] == url
    assert ledger["status"] == "stored"
    assert ledger["method"] == "browser"
    assert ledger["raw_sha256"] == hashlib.sha256(b"A plain text filing.\n").hexdigest()


def test_backfill_restores_a_missing_locator(db, tmp_path: Path):
    settings = load_settings()
    platform = seed_platform(db, load_specs(settings.specs_dir))
    document = pymupdf.open()
    document.new_page()
    path = tmp_path / "page.pdf"
    document.save(path)
    document.close()
    version_id = store_pdf(
        db,
        store_for(settings),
        source_id=platform.sources["fcc.ecfs"],
        path=path,
        source_url="https://docs.fcc.gov/public/attachments/page.pdf",
        title="page",
        scope_key="ecfs.docket.23-320",
    )
    assert version_id is not None
    db.execute(text("DELETE FROM doc.document_text_chunk_loc"))
    db.flush()
    preview = backfill_locators(db, scope="fcc.ecfs", dry_run=True)
    assert preview["written"] >= 1
    assert db.execute(text("SELECT count(*) FROM doc.document_text_chunk_loc")).scalar_one() == 0
    written = backfill_locators(db, scope="fcc.ecfs")
    assert written["written"] >= 1
    again = backfill_locators(db, scope="fcc.ecfs")
    assert again["written"] == 0
    loc = db.execute(
        text("SELECT page, x1, y1 FROM doc.document_text_chunk_loc")
    ).mappings().one()
    assert loc["page"] == 1
    assert float(loc["x1"]) > 0
    assert float(loc["y1"]) > 0
