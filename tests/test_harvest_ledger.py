"""The ledger binds a URL to the bytes saved for that URL."""

from __future__ import annotations

import pymupdf
from sqlalchemy import text

from regintel.config import load_settings
from regintel.connectors.spec_loader import load_specs
from regintel.fetch.harvest import run_harvest
from regintel.fetch.http import FetchResponse
from regintel.fetch.ledger import plan_scope
from regintel.runtime.platform import seed_platform


def _pdf(label: str) -> bytes:
    document = pymupdf.open()
    page = document.new_page()
    page.insert_text((72, 72), label)
    payload = document.tobytes()
    document.close()
    return payload


def test_same_bytes_under_two_urls_stay_two_rows(db):
    settings = load_settings()
    platform = seed_platform(db, load_specs(settings.specs_dir))
    body = _pdf("Same exhibit filed twice")
    urls = [
        "https://www.fcc.gov/ecfs/document/111/1",
        "https://www.fcc.gov/ecfs/document/222/1",
    ]
    plan_scope(db, "ecfs.docket.23-320", urls)

    def get(url: str) -> FetchResponse:
        return FetchResponse(200, {"content-type": "application/pdf"}, body, url)

    def browser(url: str):
        raise AssertionError(f"browser was called for {url}")

    preview = run_harvest(
        db,
        settings,
        "ecfs.docket.23-320",
        source_id=platform.sources["fcc.ecfs"],
        get=get,
        browser=browser,
        dry_run=True,
    )
    assert preview["planned"] == 2
    assert db.execute(text("SELECT count(*) FROM workflow.harvest_item WHERE status = 'stored'")).scalar_one() == 0
    result = run_harvest(
        db,
        settings,
        "ecfs.docket.23-320",
        source_id=platform.sources["fcc.ecfs"],
        get=get,
        browser=browser,
    )
    assert result["stored"] == 2
    rows = db.execute(
        text(
            """
            SELECT source_url, filing_ref, raw_sha256, status, method
              FROM workflow.harvest_item
             ORDER BY source_url
            """
        )
    ).mappings().all()
    assert [row["source_url"] for row in rows] == urls
    assert {row["filing_ref"] for row in rows} == {"111", "222"}
    assert rows[0]["raw_sha256"] == rows[1]["raw_sha256"]
    assert all(row["status"] == "stored" and row["method"] == "get" for row in rows)
    again = run_harvest(
        db,
        settings,
        "ecfs.docket.23-320",
        source_id=platform.sources["fcc.ecfs"],
        get=get,
        browser=browser,
    )
    assert again["planned"] == 0
    assert db.execute(text("SELECT count(*) FROM workflow.harvest_item")).scalar_one() == 2
