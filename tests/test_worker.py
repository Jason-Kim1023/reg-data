"""Queue leases, shared host pace, the access ladder, and gate parking."""

from __future__ import annotations

import json
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pymupdf
from sqlalchemy import text
from sqlalchemy.orm import Session

from regintel.config import load_settings
from regintel.connectors.document_fetch import harvest_one
from regintel.connectors.spec_loader import load_specs
from regintel.db import scalar
from regintel.fetch.http import FetchResponse
from regintel.runtime.platform import seed_platform
from regintel.runtime.worker import Worker, enqueue_onboard, status_report
from regintel.workflow.engine import create_request, create_run, enqueue_step
from regintel.workflow.queue import (
    claim_next,
    reclaim_expired,
    release_host_slot,
    reserve_host_slot,
    retry_job,
)


def _pdf(text: str | None) -> bytes:
    document = pymupdf.open()
    page = document.new_page()
    if text:
        page.insert_text((72, 72), text)
    payload = document.tobytes()
    document.close()
    return payload


def _filing(submission_id: str, url: str) -> dict:
    return {
        "id_submission": submission_id,
        "express_comment": 0,
        "submissiontype": {"short": "COMMENT"},
        "date_disseminated": "2024-02-01T00:00:00.000Z",
        "date_received": "2024-02-01T00:00:00.000Z",
        "filers": [{"name": "Example Civic Group"}],
        "proceedings": [{"name": "23-320", "id_proceeding": 1, "description": "Open Internet"}],
        "documents": [{"filename": "comment.pdf", "src": url}],
    }


def _settings(**overrides):
    base = dict(
        live_http=True,
        history_mode="full_history",
        allow_demo_key=False,
        ecfs_min_interval_s=0,
        worker_retry_s=0,
        browser_mode="headed",
        egress="box",
    )
    base.update(overrides)
    return replace(load_settings(), **base)


def _api(url: str) -> FetchResponse:
    body = json.dumps(
        {
            "filing": [
                _filing("100", "https://www.fcc.gov/ecfs/document/100/1"),
                _filing("200", "https://www.fcc.gov/ecfs/document/200/1"),
            ]
        }
    ).encode()
    return FetchResponse(200, {"total": "2", "content-type": "application/json"}, body, url)


class _CrashOnce(Worker):
    """Commit the document, then die the way a killed process would."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.crashed = False

    def handle_document(self, session, job):
        outcome = super().handle_document(session, job)
        session.commit()
        if not self.crashed:
            self.crashed = True
            raise RuntimeError("killed")
        return outcome


def test_claim_lease_reclaim_and_dead_letter(db):
    settings = _settings(live_http=False, allow_demo_key=True, history_mode="sample")
    queued = enqueue_onboard(db, "ecfs.docket.23-320", settings=settings, filing_cap=1, document_cap=0)
    first = claim_next(db, "worker-a", 30)
    assert first is not None
    assert first["step_name"] == "onboard"
    db.execute(
        text(
            """
            UPDATE workflow.job
               SET lease_expires_at = clock_timestamp() - interval '1 minute'
             WHERE job_id = :id
            """
        ),
        {"id": first["job_id"]},
    )
    db.commit()
    assert reclaim_expired(db) == 1
    second = claim_next(db, "worker-b", 30)
    assert second is not None
    assert int(second["job_id"]) == int(first["job_id"])
    assert int(second["attempts"]) == 2
    db.execute(text("UPDATE workflow.job SET max_attempts = 2 WHERE job_id = :id"), {"id": second["job_id"]})
    assert retry_job(db, int(second["job_id"]), "gave up", 0) == "dead"
    status = db.execute(text("SELECT status FROM workflow.job WHERE job_id = :id"), {"id": second["job_id"]}).scalar_one()
    assert status == "dead"
    assert queued["status"] == "queued"


def test_host_slot_is_shared_across_sessions(db, engine):
    assert reserve_host_slot(db, "publicapi.fcc.gov", 60_000) is None
    db.commit()
    other = Session(engine)
    try:
        waited = reserve_host_slot(other, "publicapi.fcc.gov", 60_000)
        assert waited is not None
        assert waited > datetime.now(UTC) + timedelta(seconds=30)
    finally:
        other.close()


def test_429_pushes_the_host_slot_out_for_every_worker(db, engine):
    assert reserve_host_slot(db, "publicapi.fcc.gov", 7_200) is None
    release_host_slot(db, "publicapi.fcc.gov", 7_200, retry_after_s=30)
    db.commit()
    other = Session(engine)
    try:
        waited = reserve_host_slot(other, "publicapi.fcc.gov", 7_200)
        assert waited is not None
        assert datetime.now(UTC) + timedelta(seconds=20) < waited < datetime.now(UTC) + timedelta(seconds=45)
    finally:
        other.close()


def test_ladder_stores_after_scripted_403_and_parks_on_browser_403():
    pdf = _pdf("A filed comment about docket 23-320.")

    def forbidden(url: str) -> FetchResponse:
        return FetchResponse(403, {}, b"access denied", url)

    def browser_ok(url: str):
        return 200, pdf, None

    stored = harvest_one("https://www.fcc.gov/ecfs/document/100/1", forbidden, browser_ok)
    assert stored.action == "store"
    assert stored.body is not None and stored.body.startswith(b"%PDF")
    assert [note["mode"] for note in stored.notes] == ["get", "browser"]

    def browser_blocked(url: str):
        return 403, b"access denied", None

    blocked = harvest_one("https://www.fcc.gov/ecfs/document/100/1", forbidden, browser_blocked)
    assert blocked.action == "gap"


def test_worker_fans_out_pages_resumes_and_does_not_duplicate(db, monkeypatch):
    monkeypatch.setenv("FCC_API_DATA_GOV_KEY", "test-key-not-demo")
    pdf = _pdf("A filed comment about docket 23-320.")
    settings = _settings()

    def browser(url: str):
        return 200, pdf, None

    def forbidden(url: str) -> FetchResponse:
        return FetchResponse(403, {}, b"access denied", url)

    enqueue_onboard(db, "ecfs.docket.23-320", settings=settings, filing_cap=2, document_cap=2)
    worker = _CrashOnce(
        settings,
        worker_id="worker-test",
        transport=_api,
        document_get=forbidden,
        browser=browser,
        ocr=lambda path: None,
    )
    assert worker.crashed is False
    processed = worker.run_until_idle(db, limit=40)
    assert processed > 0
    assert worker.crashed is True
    assert worker.run_until_idle(db, limit=5) == 0

    filings = int(
        scalar(
            db,
            """
            SELECT count(*) FROM raw.source_record
             WHERE record_type = 'filing' AND natural_key LIKE 'ecfs:%'
            """,
        )
    )
    distinct = int(
        scalar(
            db,
            """
            SELECT count(DISTINCT natural_key) FROM raw.source_record
             WHERE record_type = 'filing' AND natural_key LIKE 'ecfs:%'
            """,
        )
    )
    assert filings == 2
    assert distinct == 2
    versions = int(scalar(db, "SELECT count(*) FROM doc.document_version"))
    texts = int(
        scalar(db, "SELECT count(*) FROM doc.document_text WHERE role = 'active'")
    )
    assert versions == 2
    assert texts == 2
    completion = db.execute(
        text("SELECT records_loaded, attachments, parked FROM workflow.completion")
    ).mappings().one()
    attachments = completion["attachments"]
    if isinstance(attachments, str):
        attachments = json.loads(attachments)
    assert int(completion["records_loaded"]) == 2
    assert attachments["downloaded"] == 2
    assert attachments["extracted"] == 2
    assert attachments["gaps"] == 0
    modes = {
        row[0]
        for row in db.execute(text("SELECT note FROM registry.access_observation")).all()
    }
    assert "network=box; mode=get; client=automated; spoof=no" in modes
    assert "network=box; mode=headed; client=automated; spoof=no" in modes
    report = status_report(db)
    assert report["completions"]
    assert report["queue"].get("ready", 0) == 0
    checkpoint = db.execute(
        text("SELECT status, cursor FROM workflow.backfill_checkpoint")
    ).mappings().one()
    assert checkpoint["status"] == "capped"
    cursor = checkpoint["cursor"]
    if isinstance(cursor, str):
        cursor = json.loads(cursor)
    assert cursor.get("capped") is True


def test_gates_park_without_stopping_the_sibling(db, monkeypatch):
    monkeypatch.setenv("FCC_API_DATA_GOV_KEY", "test-key-not-demo")
    settings = _settings()
    specs = load_specs(settings.specs_dir)
    platform = seed_platform(db, specs)
    request_id = create_request(
        db,
        target_ref="fcc.ecfs/ecfs.docket.23-320",
        idempotency_key="worker-gates",
        history_mode="full_history",
        requested_by="test",
    )
    run_id = create_run(
        db,
        request_id=request_id,
        source_id=platform.sources["fcc.ecfs"],
        scope_key="ecfs.docket.23-320",
        idempotency_key="worker-gates-run",
    )
    good = "https://www.fcc.gov/ecfs/document/100/1"
    empty = "https://www.fcc.gov/ecfs/document/300/1"
    enqueue_step(
        db,
        run_id=run_id,
        step_name="document:good",
        queue="browser",
        idempotency_key=f"{run_id}:document:good",
        priority=50,
        payload={"url": good, "scope_key": "ecfs.docket.23-320", "host": "www.fcc.gov", "min_interval_ms": 0},
    )
    enqueue_step(
        db,
        run_id=run_id,
        step_name="document:empty",
        queue="browser",
        idempotency_key=f"{run_id}:document:empty",
        priority=50,
        payload={"url": empty, "scope_key": "ecfs.docket.23-320", "host": "www.fcc.gov", "min_interval_ms": 0},
    )
    enqueue_step(
        db,
        run_id=run_id,
        step_name="gate:schema_change",
        queue="onboard",
        idempotency_key=f"{run_id}:schema",
        priority=40,
        payload={"change_size": "large"},
    )
    text_pdf = _pdf("Readable filing text.")
    blank = _pdf(None)

    def forbidden(url: str) -> FetchResponse:
        return FetchResponse(403, {}, b"access denied", url)

    def browser(url: str):
        if url == empty:
            return 200, blank, None
        return 200, text_pdf, None

    worker = Worker(settings, transport=_api, document_get=forbidden, browser=browser, ocr=lambda path: None)
    worker.run_until_idle(db, limit=10)
    rows = {
        row["step_name"]: row["status"]
        for row in db.execute(
            text("SELECT step_name, status FROM workflow.workflow_step WHERE run_id = :run"),
            {"run": run_id},
        ).mappings()
    }
    assert rows["document:good"] == "succeeded"
    assert rows["document:empty"] == "waiting_approval"
    assert rows["gate:schema_change"] == "waiting_approval"
    jobs = {
        row["step_name"]: row["job_status"]
        for row in db.execute(
            text(
                """
                SELECT s.step_name, j.status AS job_status
                  FROM workflow.workflow_step s
                  JOIN workflow.job j ON j.step_id = s.step_id
                 WHERE s.run_id = :run
                """
            ),
            {"run": run_id},
        ).mappings()
    }
    assert jobs["document:good"] == "succeeded"
    assert jobs["document:empty"] == "waiting"
    assert jobs["gate:schema_change"] == "waiting"


def test_vm_browser_403_is_a_gap_and_one_allowlist_gate(db, monkeypatch):
    monkeypatch.setenv("FCC_API_DATA_GOV_KEY", "test-key-not-demo")
    settings = _settings(egress="vm")
    specs = load_specs(settings.specs_dir)
    platform = seed_platform(db, specs)
    request_id = create_request(
        db,
        target_ref="fcc.ecfs/ecfs.docket.23-320",
        idempotency_key="worker-vm-403",
        history_mode="full_history",
        requested_by="test",
    )
    run_id = create_run(
        db,
        request_id=request_id,
        source_id=platform.sources["fcc.ecfs"],
        scope_key="ecfs.docket.23-320",
        idempotency_key="worker-vm-403-run",
    )
    url = "https://www.fcc.gov/ecfs/document/100/1"
    enqueue_step(
        db,
        run_id=run_id,
        step_name="document:blocked",
        queue="browser",
        idempotency_key=f"{run_id}:document:blocked",
        priority=50,
        payload={"url": url, "scope_key": "ecfs.docket.23-320", "host": "www.fcc.gov", "min_interval_ms": 0},
    )

    def forbidden(target: str) -> FetchResponse:
        return FetchResponse(403, {}, b"access denied", target)

    def browser(target: str):
        return 403, b"access denied", None

    worker = Worker(settings, document_get=forbidden, browser=browser, ocr=lambda path: None)
    worker.run_until_idle(db, limit=10)
    rows = {
        row["step_name"]: row["status"]
        for row in db.execute(
            text("SELECT step_name, status FROM workflow.workflow_step WHERE run_id = :run"),
            {"run": run_id},
        ).mappings()
    }
    assert rows["document:blocked"] == "succeeded"
    assert rows["gate:fcc_access_request"] == "waiting_approval"
    note = db.execute(
        text("SELECT egress, note FROM registry.access_observation WHERE url = :url AND egress = 'vm'"),
        {"url": url},
    ).mappings().all()
    assert any(row["note"] == "network=vm; mode=headed; client=automated; spoof=no" for row in note)


def test_ecfs_interval_holds_across_probes_pages_and_a_429(db, monkeypatch):
    monkeypatch.setenv("FCC_API_DATA_GOV_KEY", "test-key-not-demo")
    interval = 0.3
    stamps: list[float] = []
    page_tries = {"n": 0}

    def transport(url: str) -> FetchResponse:
        stamps.append(time.monotonic())
        limit = url.split("limit=", 1)[-1].split("&", 1)[0]
        if limit == "1":
            return FetchResponse(
                200,
                {"total": "2", "content-type": "application/json"},
                b'{"filing":[]}',
                url,
            )
        page_tries["n"] += 1
        if page_tries["n"] == 1:
            return FetchResponse(429, {"retry-after": "0.05"}, b"", url)
        body = json.dumps(
            {
                "filing": [
                    _filing("100", "https://www.fcc.gov/ecfs/document/100/1"),
                    _filing("200", "https://www.fcc.gov/ecfs/document/200/1"),
                ]
            }
        ).encode()
        return FetchResponse(200, {"total": "2", "content-type": "application/json"}, body, url)

    settings = _settings(ecfs_min_interval_s=interval)
    enqueue_onboard(db, "ecfs.docket.23-320", settings=settings, filing_cap=2, document_cap=0)
    worker = Worker(settings, transport=transport, ocr=lambda path: None)
    worker.run_until_idle(db, limit=20)
    assert page_tries["n"] == 2
    assert len(stamps) >= 3
    gaps = [later - earlier for earlier, later in zip(stamps, stamps[1:])]
    assert min(gaps) >= interval - 0.05


def test_browser_403_streak_gaps_the_remaining_documents(db, monkeypatch):
    monkeypatch.setenv("FCC_API_DATA_GOV_KEY", "test-key-not-demo")
    settings = _settings(browser_403_streak=2)
    specs = load_specs(settings.specs_dir)
    platform = seed_platform(db, specs)
    request_id = create_request(
        db,
        target_ref="fcc.ecfs/ecfs.docket.23-320",
        idempotency_key="worker-cool",
        history_mode="full_history",
        requested_by="test",
    )
    run_id = create_run(
        db,
        request_id=request_id,
        source_id=platform.sources["fcc.ecfs"],
        scope_key="ecfs.docket.23-320",
        idempotency_key="worker-cool-run",
    )
    calls = {"get": 0, "browser": 0}
    for index in range(3):
        url = f"https://www.fcc.gov/ecfs/document/{index}/1"
        enqueue_step(
            db,
            run_id=run_id,
            step_name=f"document:{index}",
            queue="browser",
            idempotency_key=f"{run_id}:document:{index}",
            priority=50,
            payload={"url": url, "scope_key": "ecfs.docket.23-320", "host": "www.fcc.gov", "min_interval_ms": 0},
        )

    def forbidden(url: str) -> FetchResponse:
        calls["get"] += 1
        return FetchResponse(403, {}, b"access denied", url)

    def browser(url: str):
        calls["browser"] += 1
        return 403, b"access denied", None

    worker = Worker(settings, document_get=forbidden, browser=browser, ocr=lambda path: None)
    worker.run_until_idle(db, limit=10)
    assert calls == {"get": 2, "browser": 2}
    payloads = db.execute(
        text(
            """
            SELECT j.payload
              FROM workflow.job j
              JOIN workflow.workflow_step s ON s.step_id = j.step_id
             WHERE s.run_id = :run AND s.step_name LIKE 'document:%'
            """
        ),
        {"run": run_id},
    ).scalars().all()
    reasons = []
    for payload in payloads:
        body = json.loads(payload) if isinstance(payload, str) else payload
        assert body["outcome"] == "gap"
        reasons.append(body["reason"])
    assert sum("times in a row" in reason for reason in reasons) == 1
    notes = [
        row[0]
        for row in db.execute(text("SELECT note FROM registry.access_observation")).all()
    ]
    assert sum("mode=cooldown" in note for note in notes) == 1
