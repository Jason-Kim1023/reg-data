"""Fixes from the live FCC run. Offline; live network stays opt-in."""

from __future__ import annotations

import io
import json
import zipfile
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import text

from regintel.config import load_settings, repo_root
from regintel.connectors.ecfs_paging import (
    ECFS_OFFSET_CAP,
    date_window_param,
    decode_ecfs_response,
    is_parameter_error,
    offset_within_cap,
    offsets_for_total,
    split_windows,
)
from regintel.connectors.icfs_page import parse_icfs_page
from regintel.connectors.parties import classify_party
from regintel.connectors.spec_loader import find_spec
from regintel.extract.persist import classify_bytes, store_pdf, strip_nuls
from regintel.fetch.http import FetchResponse
from regintel.fetch.store import ObjectStore
from regintel.ingest.canonical import (
    as_ts,
    ensure_entity,
    insert_provenance,
    write_authorization,
    write_party,
)
from regintel.resolution.entities import resolve_parties
from regintel.runtime.onboard import onboard_target
from regintel.runtime.pipelines import uls_items
from regintel.runtime.platform import seed_platform
from regintel.workflow.engine import create_request, create_run, ensure_checkpoint, run_batched

ROOT = repo_root()


def test_golden_rows_do_not_leak_into_live_item_build():
    settings = replace(load_settings(), live_http=True)
    items = uls_items(settings, find_spec("uls.microwave"))
    assert all("900000001" not in item["key"] and item.get("usi") != "900000001" for item in items)
    fixture = uls_items(load_settings(), find_spec("uls.microwave"))
    assert any(item.get("usi") == "900000001" for item in fixture)


def test_date_anomaly_clamps_and_logs(db):
    platform = seed_platform(db)
    prov = insert_provenance(
        db,
        source_id=platform.sources["fcc.uls"],
        source_record_id=None,
        method="human",
        source_identifier="usi:anomaly",
    )
    entity = ensure_entity(db, "Authorization", authority_id=platform.authority_id)
    granted = datetime(2001, 1, 9, tzinfo=UTC)
    cancelled = datetime(2001, 1, 3, tzinfo=UTC)
    write_authorization(
        db,
        entity_id=entity,
        subtype="license",
        service="microwave",
        status="cancelled",
        source_status="C",
        valid_from=granted,
        valid_to=cancelled,
        provenance_id=prov,
        extension={
            "uls_usi": 42,
            "radio_service_code": "CF",
            "grant_date": granted.date(),
            "cancellation_date": cancelled.date(),
        },
    )
    row = (
        db.execute(
            text("SELECT valid_from, valid_to, attrs FROM canonical.authorization_v WHERE entity_id = :id"),
            {"id": entity},
        )
        .mappings()
        .one()
    )
    assert row["valid_to"] == granted
    attrs = row["attrs"]
    assert attrs["date_anomaly"] is True
    assert "2001-01-03" in attrs["date_anomaly_source_valid_to"]
    logged = db.execute(
        text("SELECT count(*) FROM audit.event WHERE action = 'data_quality.date_anomaly'")
    ).scalar_one()
    assert logged == 1


def test_backfill_chunks_commit(db, engine):
    platform = seed_platform(db)
    request_id = create_request(
        db,
        target_ref="fcc.uls/uls.microwave",
        idempotency_key="chunk-request",
        history_mode="sample",
        requested_by="test",
    )
    run_id = create_run(
        db,
        request_id=request_id,
        source_id=platform.sources["fcc.uls"],
        scope_key="uls.microwave",
        idempotency_key="chunk-run",
    )
    checkpoint = ensure_checkpoint(
        db,
        run_id=run_id,
        source_id=platform.sources["fcc.uls"],
        scope_key="uls.microwave",
        mode="sample",
        sample_limit=None,
    )
    seen: dict[str, int] = {}

    def writer(item: str) -> None:
        if item == "c":
            with engine.connect() as conn:
                seen["committed"] = conn.execute(
                    text("SELECT count(*) FROM audit.event WHERE action = 'chunk.test'")
                ).scalar_one()
        db.execute(
            text(
                "INSERT INTO audit.event (actor, action, subject, detail) VALUES ('t','chunk.test', :s, '{}')"
            ),
            {"s": item},
        )

    run_batched(db, checkpoint, ["a", "b", "c", "d"], writer, commit_every=2)
    assert seen["committed"] == 2


def test_recorded_approval_unblocks_full_history_and_resume(db):
    settings = replace(load_settings(), history_mode="full_history", live_http=False)
    first = onboard_target(
        db, "uls.microwave", settings=settings, confirm_sample_backfill=False, stop_after=1
    )
    assert first.status == "waiting_approval"
    step = db.execute(
        text("SELECT step_id FROM workflow.workflow_step WHERE step_name = 'gate:backfill_start'")
    ).scalar_one()
    # Re-entering before a decision must not crash on a finished job claim.
    again = onboard_target(db, "uls.microwave", settings=settings, stop_after=1)
    assert again.status == "waiting_approval"
    db.execute(
        text(
            """
            INSERT INTO workflow.gate_decision (step_id, decision, decided_by, comment)
            VALUES (:step, 'approve', 'Jason', 'start full history after review')
            """
        ),
        {"step": step},
    )
    db.commit()
    resumed = onboard_target(db, "uls.microwave", settings=settings, stop_after=1)
    assert resumed.status == "paused"
    assert db.execute(text("SELECT count(*) FROM raw.source_record")).scalar_one() >= 1


def test_prior_audit_approval_starts_full_history(db):
    settings = replace(load_settings(), history_mode="full_history", live_http=False)
    platform = seed_platform(db)
    db.execute(
        text(
            """
            INSERT INTO audit.event (actor, action, subject, detail)
            VALUES ('human:Jason', 'gate.approve', 'backfill_start:uls.microwave',
                    CAST(:detail AS jsonb))
            """
        ),
        {
            "detail": json.dumps(
                {
                    "approver": "Jason",
                    "reason": "approved full history",
                    "approved_at": "2026-12-05T22:00:00Z",
                }
            )
        },
    )
    result = onboard_target(db, "uls.microwave", settings=settings, platform=platform, stop_after=1)
    assert result.status == "paused"


def test_uls_history_location_antenna_frequency_are_ingested(db):
    onboard_target(db, "uls.microwave", settings=load_settings(), confirm_sample_backfill=True)
    assert db.execute(text("SELECT count(*) FROM canonical.event_v")).scalar_one() > 0
    assert (
        db.execute(
            text("SELECT count(*) FROM canonical.asset_v WHERE asset_kind = 'radio_station'")
        ).scalar_one()
        > 0
    )
    assert db.execute(text("SELECT count(*) FROM canonical.spectrum_assignment_v")).scalar_one() > 0
    assert (
        db.execute(text("SELECT count(*) FROM extracted.extracted_record WHERE entity = 'AN'")).scalar_one()
        > 0
    )
    assert (
        db.execute(text("SELECT count(*) FROM raw.source_record WHERE record_type = 'PA'")).scalar_one() > 0
    )


def test_express_individual_is_pii_person(db):
    onboard_target(db, "ecfs.docket.23-320", settings=load_settings(), confirm_sample_backfill=True)
    row = (
        db.execute(
            text(
                """
            SELECT party_kind, is_pii FROM canonical.party_v
             WHERE display_name = 'Jane Q. Public' AND superseded_at IS NULL
            """
            )
        )
        .mappings()
        .one()
    )
    assert row["party_kind"] == "person" and row["is_pii"] is True
    express = (
        db.execute(
            text(
                """
            SELECT f.is_mass_duplicate, e.express_comment
              FROM canonical.filing_v f
              JOIN canonical.ext_fcc_ecfs_filing_v e ON e.version_id = f.version_id
             WHERE e.id_submission = 'express-jane-1'
            """
            )
        )
        .mappings()
        .one()
    )
    assert express["is_mass_duplicate"] is True and express["express_comment"] is True
    assert classify_party("Space Exploration Holdings, LLC") == ("organization", False)


def test_unsupported_exhibit_and_nul(db):
    platform = seed_platform(db)
    path = Path("/tmp/regintel-not-a-pdf.mdb")
    path.write_bytes(b"\x00\x01\x00\x00Standard Jet DB\x00")
    assert classify_bytes(path.read_bytes()) == "mdb"
    assert strip_nuls("a\x00b") == "ab"
    version = store_pdf(
        db,
        ObjectStore("file:///tmp/regintel-objects"),
        source_id=platform.sources["fcc.icfs"],
        path=path,
        source_url="https://api-prod.fcc.gov/icfs-attachment/exp/api/v1/abc",
        scope_key="icfs.sat",
    )
    assert version is None
    gaps = db.execute(text("SELECT gaps FROM quality.coverage_report")).scalar_one()
    blob = gaps if isinstance(gaps, list) else json.loads(gaps)
    assert blob[0]["what"].startswith("unsupported exhibit")


def test_holdings_name_without_frn_is_queued_not_merged(db):
    platform = seed_platform(db)
    prov = insert_provenance(
        db,
        source_id=platform.sources["fcc.icfs"],
        source_record_id=None,
        method="human",
        source_identifier="holdings",
    )
    icfs = ensure_entity(db, "Party", authority_id=platform.authority_id)
    ecfs = ensure_entity(db, "Party", authority_id=platform.authority_id)
    when = as_ts(datetime(2026, 1, 1, tzinfo=UTC))
    write_party(
        db,
        entity_id=icfs,
        party_kind="organization",
        display_name="Space Exploration Holdings, LLC",
        normalized_name="space exploration holdings",
        provenance_id=prov,
        valid_from=when,
        address={"city": "Hawthorne", "region": "CA"},
    )
    from regintel.ingest.canonical import add_identifier

    add_identifier(db, icfs, "fcc.frn", "0025985060", prov, when)
    write_party(
        db,
        entity_id=ecfs,
        party_kind="organization",
        display_name="Space Exploration Holdings, LLC",
        normalized_name="space exploration holdings",
        provenance_id=prov,
        valid_from=when,
        address={"city": "Hawthorne", "region": "CA"},
    )
    resolve_parties(db)
    decision = (
        db.execute(
            text(
                """
            SELECT decision, features FROM resolution.assertion
             WHERE superseded_at IS NULL
               AND ((entity_a = :a AND entity_b = :b) OR (entity_a = :b AND entity_b = :a))
            """
            ),
            {"a": icfs, "b": ecfs},
        )
        .mappings()
        .one()
    )
    assert decision["decision"] == "unresolved"
    features = decision["features"]
    assert features["frn_exact"] == 0.0
    assert features["name_sim"] == 1.0
    assert features["address_sim"] > 0
    same = db.execute(
        text("SELECT count(*) FROM resolution.assertion WHERE decision = 'same_as'")
    ).scalar_one()
    assert same == 0


def test_ecfs_cap_windows_and_bad_body():
    assert offset_within_cap(9900, 100) is True
    assert offset_within_cap(9990, 25) is False
    assert offsets_for_total(250, limit=100) == [0, 100, 200]
    assert offsets_for_total(ECFS_OFFSET_CAP + 500)[-1] + 100 <= ECFS_OFFSET_CAP
    html = b"<html>Parameters incorrectly formatted for this request</html>"
    assert is_parameter_error(html)
    with pytest.raises(Exception) as caught:
        decode_ecfs_response(200, {"total": "0"}, html)
    assert getattr(caught.value, "parameter_error", False) is True
    start = datetime(2024, 1, 1, tzinfo=UTC)
    end = start + timedelta(days=400)

    def total_of(t0, t1) -> int:
        return 15_000 if (t1 - t0) > timedelta(days=200) else 100

    windows = split_windows(start, end, total_of)
    assert windows
    assert all(total <= 10_000 or (b - a) <= timedelta(seconds=1) for a, b, total in windows)
    param = date_window_param(start, end)
    assert param.startswith("[gte]2024-01-01T00:00:00.000Z[lt]")
    assert param.endswith(".000Z")
    assert "T00:00:00[lt]" not in param
    assert "[lte]" not in param


def test_live_uls_ecfs_icfs_use_transport_not_golden(db, monkeypatch):
    monkeypatch.setenv("FCC_API_DATA_GOV_KEY", "test-key-not-demo")
    hd = (ROOT / "samples/uls/l_mw_fri/HD.dat").read_bytes().splitlines()[0] + b"\n"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("HD.dat", hd)
    zip_bytes = buf.getvalue()
    filing = {
        "id_submission": "live-1",
        "express_comment": 0,
        "submissiontype": {"short": "COMMENT"},
        "date_disseminated": "2024-02-01T00:00:00Z",
        "date_received": "2024-02-01T00:00:00Z",
        "filers": [{"name": "Example Civic Group"}],
        "proceedings": [{"name": "23-320", "id_proceeding": 1, "description": "Open Internet"}],
        "documents": [],
    }
    body = json.dumps({"filing": [filing]}).encode()
    ecfs_calls = {"n": 0}

    def transport(url: str) -> FetchResponse:
        if "data.fcc.gov" in url and url.endswith(".zip"):
            return FetchResponse(200, {}, zip_bytes, url)
        if "publicapi.fcc.gov" in url:
            ecfs_calls["n"] += 1
            if ecfs_calls["n"] == 1:
                return FetchResponse(429, {"total": "1"}, b"", url)
            return FetchResponse(200, {"total": "1", "content-type": "application/json"}, body, url)
        if "ibfs_home" in url:
            html = "Recent SAT-STA-20260101-00001 Applicant: Space Exploration Holdings, LLC"
            return FetchResponse(200, {"content-type": "text/html"}, html.encode(), url)
        if "ibfs_application_summary" in url:
            html = (
                "SAT-STA-20260101-00001\n"
                "Applicant: Space Exploration Holdings, LLC\n"
                "https://fccprod.servicenowservices.com/icfs?id=ibfs_frn_summary&number=0025985060\n"
            )
            return FetchResponse(200, {"content-type": "text/html"}, html.encode(), url)
        raise AssertionError(url)

    settings = replace(
        load_settings(), live_http=True, history_mode="sample", allow_demo_key=True, ecfs_min_interval_s=0
    )
    uls = onboard_target(
        db, "uls.microwave", settings=settings, confirm_sample_backfill=True, transport=transport
    )
    assert uls.status == "completed"
    assert (
        db.execute(text("SELECT count(*) FROM canonical.identifier WHERE value = '900000001'")).scalar_one()
        == 0
    )
    assert db.execute(text("SELECT count(*) FROM raw.fetch WHERE url LIKE '%l_mw_fri.zip'")).scalar_one() == 1
    # Fresh idempotency keys: ECFS and ICFS are different scopes.
    ecfs = onboard_target(
        db, "ecfs.docket.23-320", settings=settings, confirm_sample_backfill=True, transport=transport
    )
    assert ecfs.status == "completed"
    assert ecfs.detail.get("live") is True
    parsed = parse_icfs_page(
        "SAT-STA-20260101-00001\nApplicant: Space Exploration Holdings, LLC",
        "https://fccprod.servicenowservices.com/icfs?id=ibfs_application_summary&number=SAT-STA-20260101-00001",
    )
    assert parsed["file_number"] == "SAT-STA-20260101-00001"
    assert parsed["applicant_name"] == "Space Exploration Holdings, LLC"
    icfs = onboard_target(
        db, "icfs.sat", settings=settings, confirm_sample_backfill=True, transport=transport
    )
    assert icfs.status == "completed"
    assert icfs.detail.get("live") is True
    assert "SAT-STA-20260101-00001" in icfs.detail["applications"]


@pytest.mark.live
def test_live_network_opt_in():
    import os

    if os.environ.get("REGINTEL_LIVE_HTTP") != "1":
        pytest.skip("live FCC fetch is opt-in via REGINTEL_LIVE_HTTP=1")
