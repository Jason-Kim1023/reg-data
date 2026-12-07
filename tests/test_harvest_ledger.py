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


def test_plan_scope_and_harvest_keep_the_checkpoint_parent(db):
    from regintel.fetch.ledger import pending_items, plan_item
    from regintel.ingest.canonical import ensure_raw_object, insert_source_record_ex, sha256_text
    from regintel.runtime.ingest_shared import _ingest_run
    from regintel.workflow.engine import create_request, create_run, ensure_checkpoint, save_checkpoint

    settings = load_settings()
    platform = seed_platform(db, load_specs(settings.specs_dir))
    source_id = platform.sources["fcc.ecfs"]
    scope = "ecfs.docket.23-320"
    run_id = create_run(
        db,
        request_id=create_request(
            db,
            target_ref=f"fcc.ecfs/{scope}",
            idempotency_key=f"parent-test:{scope}",
            history_mode="full_history",
            requested_by="test",
        ),
        source_id=source_id,
        scope_key=scope,
        idempotency_key=f"parent-run:{scope}",
    )
    ingest_id = _ingest_run(db, platform.versions[scope], run_id)
    raw = sha256_text("filing")
    ensure_raw_object(db, raw, f"memory://{raw}", 6, "application/json")
    record_id, _created = insert_source_record_ex(
        db,
        source_id=source_id,
        ingest_run_id=ingest_id,
        raw_sha=raw,
        locator={"id_submission": "333"},
        record_type="filing",
        natural_key="ecfs:333",
        raw="333",
    )
    issued = "https://docs.fcc.gov/public/attachments/DA-26-1A1.pdf"
    filer = "https://www.fcc.gov/ecfs/document/333/1"
    checkpoint = ensure_checkpoint(
        db, run_id=run_id, source_id=source_id, scope_key=scope, mode="full_history", sample_limit=None
    )
    save_checkpoint(
        db,
        checkpoint,
        cursor={"attachment_urls": [issued, filer], "attachment_parents": {issued: record_id, filer: record_id}},
        records_done=1,
        status="completed",
        last_natural_key="ecfs:333",
    )
    plan_item(db, scope_key=scope, url=issued)
    planned = db.execute(
        text("SELECT parent_record_id, status FROM workflow.harvest_item WHERE source_url = :url"),
        {"url": issued},
    ).mappings().one()
    assert planned["parent_record_id"] is None
    assert planned["status"] == "planned"
    plan_scope(db, scope)
    pending = {row["source_url"]: row["parent_record_id"] for row in pending_items(db, scope)}
    assert pending[issued] == record_id
    assert pending[filer] == record_id
    kept = db.execute(
        text("SELECT status FROM workflow.harvest_item WHERE source_url = :url"),
        {"url": issued},
    ).scalar_one()
    assert kept == "planned"

    def get(url: str) -> FetchResponse:
        return FetchResponse(200, {"content-type": "application/pdf"}, _pdf("issued"), url)

    def browser(url: str):
        raise AssertionError(url)

    result = run_harvest(db, settings, scope, source_id=source_id, get=get, browser=browser)
    assert result["stored"] == 2
    parents = db.execute(
        text("SELECT source_url, parent_record_id FROM workflow.harvest_item ORDER BY source_url")
    ).mappings().all()
    assert {row["source_url"]: row["parent_record_id"] for row in parents} == {issued: record_id, filer: record_id}
