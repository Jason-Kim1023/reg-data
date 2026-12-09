"""Coverage counts filings in one scope, not every row of the source."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import text

from regintel.config import load_settings
from regintel.connectors.spec_loader import load_specs
from regintel.ingest.canonical import (
    add_identifier,
    ensure_entity,
    ensure_raw_object,
    insert_provenance,
    insert_source_record_ex,
    link_relationship,
    sha256_text,
)
from regintel.runtime.ingest_shared import _ingest_run
from regintel.runtime.platform import seed_platform
from regintel.validation.report import coverage_by_source
from regintel.workflow.engine import create_request, create_run, ensure_checkpoint, save_checkpoint


def _run(db, source_id, scope: str):
    return create_run(
        db,
        request_id=create_request(
            db,
            target_ref=f"fcc.ecfs/{scope}",
            idempotency_key=f"cov-{scope}",
            history_mode="full_history",
            requested_by="test",
        ),
        source_id=source_id,
        scope_key=scope,
        idempotency_key=f"cov-run-{scope}",
    )


def test_coverage_counts_each_docket_and_keeps_the_reported_total(db):
    settings = load_settings()
    platform = seed_platform(db, load_specs(settings.specs_dir))
    source_id = platform.sources["fcc.ecfs"]
    wide = "ecfs.docket.23-320"
    narrow = "ecfs.docket.26-302"
    wide_run = _run(db, source_id, wide)
    narrow_run = _run(db, source_id, narrow)
    db.execute(
        text("UPDATE workflow.workflow_run SET context = CAST(:ctx AS jsonb) WHERE run_id = :run"),
        {"ctx": '{"source_reported": 10}', "run": wide_run},
    )
    ingest_id = _ingest_run(db, platform.versions[wide], wide_run)
    when = datetime(2020, 1, 1, tzinfo=UTC)
    record_ids = []
    for index in range(3):
        digest = sha256_text(f"row-{index}")
        ensure_raw_object(db, digest, f"memory://{digest}", 4, "application/json")
        record_id, _created = insert_source_record_ex(
            db,
            source_id=source_id,
            ingest_run_id=ingest_id,
            raw_sha=digest,
            locator={"n": index},
            record_type="filing",
            natural_key=f"ecfs:cov-{index}",
            raw=str(index),
        )
        record_ids.append(record_id)
    wide_proceeding = _proceeding(db, platform, source_id, record_ids[0], "23-320", when)
    narrow_proceeding = _proceeding(db, platform, source_id, record_ids[2], "26-302", when)
    _file_in(db, platform, source_id, record_ids[0], wide_proceeding, when)
    _file_in(db, platform, source_id, record_ids[1], wide_proceeding, when)
    _file_in(db, platform, source_id, record_ids[2], narrow_proceeding, when)
    checkpoint = ensure_checkpoint(
        db, run_id=narrow_run, source_id=source_id, scope_key=narrow, mode="full_history", sample_limit=None
    )
    save_checkpoint(
        db,
        checkpoint,
        cursor={"windows": [{"total": 4}]},
        records_done=0,
        status="completed",
        last_natural_key=None,
    )

    listed = {row["scope"]: row for row in coverage_by_source(db)["sources"]}
    assert listed[wide]["records_loaded"] == 2
    assert listed[wide]["records_reported"] == 10
    assert listed[narrow]["records_loaded"] == 1
    assert listed[narrow]["records_reported"] == 4


def test_coverage_reports_the_source_total_not_the_latest_run(db):
    settings = load_settings()
    platform = seed_platform(db, load_specs(settings.specs_dir))
    source_id = platform.sources["fcc.ecfs"]
    scope = "ecfs.docket.99-001"
    older = create_run(
        db,
        request_id=create_request(
            db,
            target_ref=f"fcc.ecfs/{scope}",
            idempotency_key="cov-source-total-req",
            history_mode="full_history",
            requested_by="test",
        ),
        source_id=source_id,
        scope_key=scope,
        idempotency_key="cov-source-total-old",
    )
    db.execute(
        text(
            """
            UPDATE workflow.workflow_run
               SET started_at = '2020-01-01', context = CAST(:ctx AS jsonb)
             WHERE run_id = :run
            """
        ),
        {"ctx": '{"source_reported": 10}', "run": older},
    )
    ingest_id = _ingest_run(db, platform.versions["ecfs.docket.23-320"], older)
    for index in range(3):
        digest = sha256_text(f"source-total-{index}")
        ensure_raw_object(db, digest, f"memory://{digest}", 4, "application/json")
        insert_source_record_ex(
            db,
            source_id=source_id,
            ingest_run_id=ingest_id,
            raw_sha=digest,
            locator={"n": index},
            record_type="filing",
            natural_key=f"ecfs:source-total-{index}",
            raw=str(index),
        )
    db.execute(
        text("UPDATE workflow.workflow_run SET status = 'completed', state = 'COMPLETED' WHERE run_id = :run"),
        {"run": older},
    )
    newer = create_run(
        db,
        request_id=create_request(
            db,
            target_ref=f"fcc.ecfs/{scope}-later",
            idempotency_key="cov-source-total-req-later",
            history_mode="full_history",
            requested_by="test",
        ),
        source_id=source_id,
        scope_key=scope,
        idempotency_key="cov-source-total-new",
    )
    db.execute(
        text(
            """
            UPDATE workflow.workflow_run
               SET started_at = '2021-01-01', context = CAST(:ctx AS jsonb)
             WHERE run_id = :run
            """
        ),
        {"ctx": '{"source_reported": 1}', "run": newer},
    )
    checkpoint = ensure_checkpoint(
        db, run_id=newer, source_id=source_id, scope_key=scope, mode="full_history", sample_limit=None
    )
    save_checkpoint(db, checkpoint, cursor={}, records_done=1, status="completed", last_natural_key=None)

    listed = {row["scope"]: row for row in coverage_by_source(db)["sources"]}
    assert listed[scope]["records_loaded"] == 3
    assert listed[scope]["records_reported"] == 10


def _proceeding(db, platform, source_id, record_id, docket: str, when):
    prov = insert_provenance(
        db,
        source_id=source_id,
        source_record_id=record_id,
        method="template_rest",
        source_identifier=f"docket:{docket}",
        integration_version_id=platform.versions["ecfs.docket.23-320"],
    )
    entity = ensure_entity(db, "Proceeding", authority_id=platform.authority_id)
    add_identifier(db, entity, "fcc.docket", docket, prov, when)
    return entity


def _file_in(db, platform, source_id, record_id, proceeding, when):
    prov = insert_provenance(
        db,
        source_id=source_id,
        source_record_id=record_id,
        method="template_rest",
        source_identifier=f"filing:{record_id}",
        integration_version_id=platform.versions["ecfs.docket.23-320"],
    )
    filing = ensure_entity(db, "Filing", authority_id=platform.authority_id)
    link_relationship(
        db,
        rel_type="filed_in",
        from_id=filing,
        to_id=proceeding,
        provenance_id=prov,
        valid_from=when,
    )
