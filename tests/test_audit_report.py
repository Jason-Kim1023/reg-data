"""Audit, coverage, and the completion report write Postgres rows and do not delete files."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pymupdf
from sqlalchemy import text

from regintel.config import load_settings
from regintel.connectors.spec_loader import load_specs
from regintel.extract.persist import store_pdf
from regintel.fetch.ledger import bind_download, plan_item, sha256_bytes
from regintel.fetch.store import store_for
from regintel.runtime.platform import seed_platform
from regintel.validation.audit import apply_moves, audit_attachments
from regintel.validation.report import coverage_for_run, report_run
from regintel.workflow.engine import create_request, create_run


def _pdf(label: str) -> bytes:
    document = pymupdf.open()
    page = document.new_page()
    page.insert_text((72, 72), label)
    payload = document.tobytes()
    document.close()
    return payload


def _store(db, settings, source_id, url: str, body: bytes, filing_ref: str) -> None:
    path_bytes = body
    handle = tempfile.NamedTemporaryFile(prefix="regintel-audit-", suffix=".pdf", delete=False)
    path = Path(handle.name)
    handle.close()
    path.write_bytes(path_bytes)
    try:
        version_id = store_pdf(
            db,
            store_for(settings),
            source_id=source_id,
            path=path,
            source_url=url,
            title=filing_ref,
            doc_kind="attachment",
            scope_key="ecfs.docket.99-1",
            source_document_ref=url,
        )
    finally:
        path.unlink(missing_ok=True)
    assert version_id is not None
    plan_item(db, scope_key="ecfs.docket.99-1", url=url, filing_ref=filing_ref, filename=f"{filing_ref}.pdf")
    bind_download(
        db,
        scope_key="ecfs.docket.99-1",
        url=url,
        status="stored",
        method="get",
        sha256=sha256_bytes(body),
        document_version_id=version_id,
        filing_ref=filing_ref,
    )


def test_audit_groups_identical_bytes_and_quarantine_does_not_delete(db):
    settings = load_settings()
    platform = seed_platform(db, load_specs(settings.specs_dir))
    source = platform.sources["fcc.ecfs"]
    ok = _pdf("Comment of SpaceX on filing 111 about the docket.")
    bad = _pdf("Exhibit for filing 999 by Globex, with enough text to score the page.")
    weak = _pdf("Dear Commission, I agree with the proposal as it was written.")
    _store(db, settings, source, "https://www.fcc.gov/ecfs/document/111/1", ok, "111")
    _store(db, settings, source, "https://www.fcc.gov/ecfs/document/111/2", ok, "111")
    _store(db, settings, source, "https://www.fcc.gov/ecfs/document/222/1", bad, "111")
    _store(db, settings, source, "https://www.fcc.gov/ecfs/document/333/1", weak, "333")

    preview = audit_attachments(db, "ecfs.docket.99-1", dry_run=True)
    assert preview["counts"]["suspicious"] == 1
    assert db.execute(text("SELECT count(*) FROM audit.event WHERE action = 'audit.attachments'")).scalar_one() == 0
    report = audit_attachments(db, "ecfs.docket.99-1")
    assert report["counts"]["ok"] == 2
    assert report["counts"]["weak"] == 1
    assert report["counts"]["suspicious"] == 1
    assert report["identical_groups"][0]["count"] == 2
    versions = db.execute(text("SELECT count(*) FROM doc.document_version")).scalar_one()
    objects = db.execute(text("SELECT count(*) FROM raw.raw_object")).scalar_one()
    dry = apply_moves(db, report, dry_run=True)
    assert dry["would_quarantine"] == 1
    assert db.execute(text("SELECT count(*) FROM audit.event WHERE action = 'attachment.quarantine'")).scalar_one() == 0
    moved = apply_moves(db, report)
    assert moved["quarantined"] == 1
    again = apply_moves(db, report)
    assert again["quarantined"] == 0
    assert db.execute(text("SELECT count(*) FROM doc.document_version")).scalar_one() == versions
    assert db.execute(text("SELECT count(*) FROM raw.raw_object")).scalar_one() == objects
    assert db.execute(text("SELECT count(*) FROM audit.event WHERE action = 'attachment.quarantine'")).scalar_one() == 1


def test_coverage_and_report_write_one_completion(db):
    settings = load_settings()
    platform = seed_platform(db, load_specs(settings.specs_dir))
    source = platform.sources["fcc.ecfs"]
    body = _pdf("Comment of SpaceX on filing 111 about the docket.")
    _store(db, settings, source, "https://www.fcc.gov/ecfs/document/111/1", body, "111")
    request_id = create_request(
        db,
        target_ref="fcc.ecfs/ecfs.docket.99-1",
        idempotency_key="audit-report",
        history_mode="full_history",
        requested_by="test",
    )
    run_id = create_run(
        db,
        request_id=request_id,
        source_id=source,
        scope_key="ecfs.docket.99-1",
        idempotency_key="audit-report-run",
    )
    db.execute(
        text(
            """
            UPDATE workflow.workflow_run
               SET context = CAST(:ctx AS jsonb)
             WHERE run_id = :run
            """
        ),
        {"ctx": '{"source_reported": 1, "records_loaded": 1}', "run": run_id},
    )
    db.execute(
        text(
            """
            INSERT INTO workflow.backfill_checkpoint (
                run_id, source_id, scope_key, mode, records_done, status
            ) VALUES (:run, :source, 'ecfs.docket.99-1', 'full_history', 1, 'completed')
            """
        ),
        {"run": run_id, "source": source},
    )
    preview = coverage_for_run(db, str(run_id), dry_run=True)
    assert preview["summary"]["attachments"]["downloaded"] == 1
    assert db.execute(text("SELECT count(*) FROM quality.coverage_report")).scalar_one() == 0
    written = coverage_for_run(db, str(run_id))
    assert written["summary"]["attachments"]["extracted"] == 1
    coverage_for_run(db, str(run_id))
    assert db.execute(text("SELECT count(*) FROM quality.coverage_report")).scalar_one() == 1
    done = report_run(db, str(run_id))
    assert done["ok"] is True
    assert done["items"]["records"]["pass"] is True
    assert done["items"]["completion_report"]["pass"] is True
    report_run(db, str(run_id))
    assert db.execute(text("SELECT count(*) FROM workflow.completion")).scalar_one() == 1
    stored = db.execute(text("SELECT attachments FROM workflow.completion")).scalar_one()
    if isinstance(stored, str):
        stored = json.loads(stored)
    assert stored["definition_of_done"]["records"]["pass"] is True
    assert done["items"]["suspicious_attachments"]["pass"] is True
    assert done["items"]["locators"]["pass"] is True
    from regintel.validation.report import coverage_by_source

    listed = coverage_by_source(db)
    match = [row for row in listed["sources"] if row["scope"] == "ecfs.docket.99-1"]
    assert match and match[0]["records_loaded"] == 1
    assert match[0]["attachments"]["downloaded"] == 1
