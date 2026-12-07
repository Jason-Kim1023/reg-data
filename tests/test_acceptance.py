"""Phase 4 acceptance tests. Offline fixtures only; live HTTP is not used."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import UTC, datetime

import pytest
from sqlalchemy.exc import IntegrityError

from regintel.config import load_settings, repo_root
from regintel.connectors.ecfs import (
    PHASE3_NONEXPRESS_TOTAL,
    FilterEchoError,
    build_filings_request,
    filter_echo,
    reconcile_docket_aggregations,
    require_filter_echo,
)
from regintel.connectors.spec_loader import find_spec, load_specs
from regintel.connectors.templates.bulk_file import (
    PHASE3_CP_PHYSICAL_LINES,
    PHASE3_CP_RECORDS,
    parse_counts_file,
    parse_member,
    read_text,
)
from regintel.db import all_, one, scalar
from regintel.fetch.guard import (
    EgressDenied,
    FetchPolicy,
    RateLimiter,
    VirtualClock,
    check_request,
    load_recorded_widgets,
)
from regintel.fetch.secrets import ecfs_api_key
from regintel.ingest.canonical import as_ts, ensure_entity, insert_provenance, write_authorization
from regintel.policy.loader import load_policy
from regintel.runtime.onboard import onboard_pilot, onboard_target
from regintel.runtime.pipelines import ecfs_fetch_policy
from regintel.runtime.platform import seed_platform
from regintel.validation.drift import handle_width_drift
from regintel.workflow.gates import evaluate_hard_rules

ROOT = repo_root()
SAMPLES = ROOT / "samples"


def test_at1_lo_and_an_widths():
    spec = find_spec("uls.microwave")
    lo_width = next(r["field_count"] for r in spec["records"] if r["name"] == "LO")
    an_width = next(r["field_count"] for r in spec["records"] if r["name"] == "AN")
    assert lo_width == 51 and an_width == 38
    lo = parse_member(read_text(SAMPLES / "uls" / "l_micro_LO.head200.dat"), "LO", 51)
    an = parse_member(read_text(SAMPLES / "uls" / "l_micro_AN.head200.dat"), "AN", 38)
    assert lo.physical_lines == 200 and len(lo.records) == 200 and lo.quarantined == []
    assert an.physical_lines == 200 and len(an.records) == 200 and an.quarantined == []
    assert all(len(rec.fields) == 51 for rec in lo.records)
    assert all(len(rec.fields) == 38 for rec in an.records)


def test_at1_cp_physical_lines_and_join():
    counts = parse_counts_file((SAMPLES / "uls" / "l_micro_counts.txt").read_text(encoding="latin-1"))
    assert counts["CP.dat"] == PHASE3_CP_PHYSICAL_LINES == 74374
    # Phase 3 measured 68,210 records after the join. The weekly zip is not in the fixture
    # bundle; the same join is checked on the daily CP slice, where continuations exist.
    assert PHASE3_CP_RECORDS == 68210
    parsed = parse_member(read_text(SAMPLES / "uls" / "l_mw_fri" / "CP.dat"), "CP", 14)
    assert parsed.physical_lines == 34
    assert len(parsed.records) < parsed.physical_lines
    assert parsed.quarantined == []
    assert all(len(rec.fields) == 14 for rec in parsed.records)


def test_at1_sf_extra_pipe_quarantine():
    parsed = parse_member(read_text(ROOT / "tests" / "golden" / "sf_extra_pipe.dat"), "SF", 11)
    calls = [rec.get(5) for rec in parsed.records]
    assert calls == ["CALL001", "CALL003"]
    assert len(parsed.quarantined) == 1
    assert parsed.quarantined[0]["reason"] == "extra_pipe"
    assert parsed.quarantined[0]["observed_fields"] == 12
    # The following row kept its call sign in position 5; columns were not shifted.
    assert parsed.records[-1].get(5) == "CALL003"


def test_at2_bitemporal_correction_and_overlap(db):
    platform = seed_platform(db)
    source_id = platform.sources["fcc.uls"]
    prov = insert_provenance(
        db, source_id=source_id, source_record_id=None, method="human", source_identifier="usi:1"
    )
    entity = ensure_entity(db, "Authorization", authority_id=platform.authority_id)
    t1 = datetime(2026, 12, 1, tzinfo=UTC)
    t2 = datetime(2026, 12, 5, tzinfo=UTC)
    ext = {
        "uls_usi": 1,
        "radio_service_code": "CF",
        "grant_date": None,
        "expired_date": None,
        "cancellation_date": None,
    }
    write_authorization(
        db,
        entity_id=entity,
        subtype="license",
        service="microwave",
        status="active",
        source_status="A",
        valid_from=as_ts(datetime(2026, 1, 1, tzinfo=UTC)),
        valid_to=as_ts(datetime(2036, 1, 1, tzinfo=UTC)),
        provenance_id=prov,
        extension=ext,
        recorded_at=t1,
    )
    write_authorization(
        db,
        entity_id=entity,
        subtype="license",
        service="microwave",
        status="cancelled",
        source_status="C",
        valid_from=as_ts(datetime(2026, 1, 1, tzinfo=UTC)),
        valid_to=as_ts(datetime(2026, 11, 30, tzinfo=UTC)),
        provenance_id=prov,
        extension={**ext, "cancellation_date": datetime(2026, 11, 30).date()},
        recorded_at=t2,
    )
    rows = all_(
        db,
        """
        SELECT status, valid_to, recorded_at, superseded_at
          FROM canonical.authorization_v WHERE entity_id = :id ORDER BY recorded_at
        """,
        id=entity,
    )
    assert len(rows) == 2
    assert rows[0]["recorded_at"] == t1
    assert rows[0]["superseded_at"] == t2
    assert rows[0]["status"] == "active"
    assert rows[1]["status"] == "cancelled" and rows[1]["superseded_at"] is None
    with pytest.raises(IntegrityError):
        db.execute(
            __import__("sqlalchemy").text(
                """
                INSERT INTO canonical.authorization_v (
                    entity_id, subtype, service, status, valid_from, recorded_at, provenance_id
                ) VALUES (:entity, 'license', 'microwave', 'active', :valid_from, :recorded, :prov)
                """
            ),
            {
                "entity": entity,
                "valid_from": datetime(2026, 6, 1, tzinfo=UTC),
                "recorded": datetime(2026, 12, 6, tzinfo=UTC),
                "prov": prov,
            },
        )
        db.flush()


def test_at3_backfill_resume(db):
    settings = load_settings()
    first = onboard_target(db, "uls.microwave", settings=settings, confirm_sample_backfill=True, stop_after=4)
    assert first.status == "paused"
    keys_paused = scalar(db, "SELECT count(DISTINCT natural_key) FROM raw.source_record")
    rows_paused = scalar(db, "SELECT count(*) FROM raw.source_record")
    assert keys_paused == rows_paused == 4
    second = onboard_target(db, "uls.microwave", settings=settings, confirm_sample_backfill=True)
    assert second.status == "completed"
    keys = scalar(db, "SELECT count(DISTINCT natural_key) FROM raw.source_record")
    rows = scalar(db, "SELECT count(*) FROM raw.source_record")
    assert rows == keys
    assert keys > 4
    checkpoint = one(db, "SELECT status, records_done FROM workflow.backfill_checkpoint")
    assert checkpoint["status"] == "completed"
    assert int(checkpoint["records_done"]) == keys


def test_at4_ecfs_get_reconcile_and_filter_echo():
    spec = find_spec("ecfs.docket.23-320")
    policy = ecfs_fetch_policy(spec)
    method, url = build_filings_request(
        docket="23-320", offset=0, limit=25, api_key="DEMO_KEY", extra={"express_comment": "0"}
    )
    assert method == "GET"
    check_request(policy, method, url)
    with pytest.raises(EgressDenied) as denied:
        check_request(policy, "POST", "https://publicapi.fcc.gov/ecfs/filings")
    assert denied.value.rule == "no_write_methods"
    page = json.loads((SAMPLES / "ecfs" / "filings_23-320_nonexpress_p1.json").read_text())
    require_filter_echo(page["filing"], {"proceedings.name": "23-320", "express_comment": "0"})
    recon = reconcile_docket_aggregations(page, "23-320")
    assert recon["ok"]
    assert recon["counts"]["proceedings_name"] == PHASE3_NONEXPRESS_TOTAL == 577
    orders = json.loads((SAMPLES / "ecfs" / "filings_23-320_orders.json").read_text())
    mismatches = filter_echo(orders["filing"], {"submissiontype.short": "ORDER"})
    assert mismatches
    with pytest.raises(FilterEchoError):
        require_filter_echo(orders["filing"], {"submissiontype.short": "ORDER"})
    spec_text = (ROOT / "specs" / "fcc" / "ecfs_docket.spec.yaml").read_text(encoding="utf-8")
    assert "secret://fcc/api_data_gov_key" in spec_text
    assert "api_key: DEMO_KEY" not in spec_text


def test_at4_demo_key_refused_outside_mock(monkeypatch):
    monkeypatch.setenv("FCC_API_DATA_GOV_KEY", "DEMO_KEY")
    monkeypatch.setenv("REGINTEL_ALLOW_DEMO_KEY", "0")
    settings = load_settings()
    with pytest.raises(EgressDenied):
        ecfs_api_key(settings)
    monkeypatch.setenv("REGINTEL_ALLOW_DEMO_KEY", "1")
    assert ecfs_api_key(load_settings()) == "DEMO_KEY"


# Phase 3 pymupdf probe totals (2026-12-05). The probe script and its JSON
# were removed; these independent counts stay so stored native text is
# checked against a measurement that is not extract_pdf itself.
_PROBE_NATIVE_CHARS = {
    "DA-25-613A1": 15199,
    "DA-25-613A1-rcd": 15219,
    "FCC-24-52A1": 2354872,
}


def test_at5_documents_markdown_rendition_and_attachment_coverage(db):
    settings = load_settings()
    result = onboard_target(db, "ecfs.docket.23-320", settings=settings, confirm_sample_backfill=True)
    assert result.status == "completed"
    docs = all_(
        db,
        """
        SELECT d.source_document_ref, count(v.document_version_id) AS versions
          FROM doc.document d
          JOIN doc.document_version v ON v.document_id = d.document_id
         GROUP BY d.source_document_ref
        """,
    )
    by_ref = {row["source_document_ref"]: int(row["versions"]) for row in docs}
    assert by_ref.get("DA-25-613A1") == 2
    assert "DA-25-613A1_Rcd" not in by_ref
    assert by_ref.get("FCC-24-52A1") == 1
    texts = all_(
        db,
        """
        SELECT d.source_document_ref, t.char_count, t.role,
               (SELECT sum(p.native_char_count) FROM doc.document_page p WHERE p.document_version_id = v.document_version_id) AS native_chars,
               (SELECT count(*) FROM doc.document_text_chunk c WHERE c.document_text_id = t.document_text_id) AS chunks,
               (SELECT count(*) FROM doc.document_text_chunk c
                  JOIN doc.document_text_chunk_loc l ON l.chunk_id = c.chunk_id
                 WHERE c.document_text_id = t.document_text_id) AS locs
          FROM doc.document d
          JOIN doc.document_version v ON v.document_id = d.document_id
          JOIN doc.document_text t ON t.document_version_id = v.document_version_id AND t.role = 'active'
        """,
    )
    expected = _PROBE_NATIVE_CHARS
    # Both renditions share source_document_ref. Match native counts to either probe total.
    da_totals = []
    for row in texts:
        assert row["role"] == "active"
        assert int(row["chunks"]) >= 1
        assert int(row["locs"]) >= int(row["chunks"])
        native = int(row["native_chars"])
        if row["source_document_ref"] == "FCC-24-52A1":
            assert _within(native, expected["FCC-24-52A1"])
            assert _within(int(row["char_count"]), expected["FCC-24-52A1"])
        elif row["source_document_ref"] == "DA-25-613A1":
            da_totals.append(native)
            assert _within(int(row["char_count"]), native, pct=2) or _within(
                int(row["char_count"]), expected["DA-25-613A1"]
            )
    assert len(da_totals) == 2
    assert any(_within(n, expected["DA-25-613A1"]) for n in da_totals)
    assert any(_within(n, expected["DA-25-613A1-rcd"]) for n in da_totals)
    gaps = one(db, "SELECT gaps FROM quality.coverage_report WHERE scope_key = 'ecfs.docket.23-320'")
    blob = gaps["gaps"] if isinstance(gaps["gaps"], list) else json.loads(gaps["gaps"])
    filer = next(g for g in blob if g.get("host") == "www.fcc.gov")
    assert filer["stance"] == "browser_download"
    assert filer["implementation"] == "planned"
    assert "access_pending" not in filer["why"]
    assert "not fetched" not in filer["why"]
    counts = filer["attachments"]
    assert set(counts) == {"total", "downloaded", "extracted", "ocr", "gaps"}
    assert counts["total"] == counts["gaps"]
    assert counts["total"] > 0
    assert counts["downloaded"] == 0
    assert counts["extracted"] == 0
    spec_hosts = find_spec("ecfs.docket.23-320")["access"]["document_hosts"]
    stance = next(
        row["stance"]
        for row in spec_hosts
        if row["host"] == "www.fcc.gov" and row.get("path_prefix") == "/ecfs/document"
    )
    assert stance == "browser_download"


def test_at6_els_parked_zero_fetches(db, monkeypatch):
    def explode(*_args, **_kwargs):
        raise AssertionError("live HTTP was called")

    monkeypatch.setattr("httpx.Client", explode)
    spec_before = (ROOT / "specs" / "fcc" / "els_part5.spec.yaml").read_text(encoding="utf-8")
    assert "status: parked" in spec_before
    result = onboard_target(db, "fcc.els", settings=load_settings(), confirm_sample_backfill=True)
    assert result.status == "parked"
    assert result.fetch_count == 0
    assert scalar(db, "SELECT count(*) FROM raw.fetch") == 0
    state = scalar(
        db,
        """
        SELECT state FROM registry.integration i
          JOIN registry.source s ON s.source_id = i.source_id
         WHERE s.source_key = 'fcc.els' AND i.scope_key = 'els.part5'
        """,
    )
    assert state == "parked"
    assert "status: parked" in (ROOT / "specs" / "fcc" / "els_part5.spec.yaml").read_text(encoding="utf-8")
    run = one(db, "SELECT status, state FROM workflow.workflow_run")
    assert run["status"] == "parked" and run["state"] == "PARKED"


def test_at7_icfs_override_and_crafted_rpc_blocked(db):
    network = json.loads((SAMPLES / "icfs" / "sat_loa_summary_network.json").read_text())
    recorded = load_recorded_widgets(network)
    assert recorded
    policy = FetchPolicy(
        source_key="fcc.icfs",
        allowed_methods=("GET", "HEAD"),
        egress_allowlist=("fccprod.servicenowservices.com", "api-prod.fcc.gov"),
        robots="disallow_all",
        override_approved=False,
        max_requests_per_min=6,
        min_delay_ms=10000,
        recorded_widgets=recorded,
    )
    with pytest.raises(EgressDenied) as blocked:
        check_request(
            policy,
            "GET",
            "https://fccprod.servicenowservices.com/icfs?id=ibfs_application_summary&number=SAT-LOA-20261119-00459",
        )
    assert blocked.value.rule == "robots"
    policy = FetchPolicy(
        source_key="fcc.icfs",
        allowed_methods=("GET", "HEAD"),
        egress_allowlist=("fccprod.servicenowservices.com", "api-prod.fcc.gov"),
        robots="disallow_all",
        override_approved=True,
        max_requests_per_min=6,
        min_delay_ms=10000,
        recorded_widgets=recorded,
    )
    crafted = json.dumps({"table": "x_fmc_ibfs_base_table", "filter": "active=true", "fields": "number"})
    with pytest.raises(EgressDenied) as crafted_err:
        check_request(
            policy,
            "POST",
            "https://fccprod.servicenowservices.com/api/now/sp/widget/842c213fdb4a0410d02ffb0e0f961934",
            body=crafted,
        )
    assert crafted_err.value.rule == "no_crafted_internal_rpc"
    with pytest.raises(EgressDenied):
        check_request(
            policy, "GET", "https://fccprod.servicenowservices.com/api/now/table/x_fmc_ibfs_base_table"
        )
    replay = recorded[0]
    body = json.dumps({"table": replay.table, "filter": replay.filter, "fields": replay.fields})
    assert (
        check_request(
            policy,
            "POST",
            "https://fccprod.servicenowservices.com/api/now/sp/widget/842c213fdb4a0410d02ffb0e0f961934",
            body=body,
        )
        == "replay"
    )
    clock = VirtualClock()
    limiter = RateLimiter(6, 10000, clock)
    for _ in range(7):
        limiter.acquire()
    assert clock.now() >= 60
    result = onboard_target(db, "icfs.sat", settings=load_settings(), confirm_sample_backfill=True)
    assert result.status == "completed"
    override = one(db, "SELECT approver, max_requests_per_min, min_delay_ms FROM registry.robots_override")
    assert override["approver"] == "Jason"
    assert int(override["max_requests_per_min"]) <= 6
    assert int(override["min_delay_ms"]) >= 10000
    fetches = all_(db, "SELECT fetched_at FROM raw.fetch ORDER BY fetched_at")
    assert len(fetches) >= 1
    times = [row["fetched_at"] for row in fetches]
    for earlier, later in zip(times, times[1:], strict=False):
        assert (later - earlier).total_seconds() >= 10
    coverage = one(
        db, "SELECT gaps, reachable_summary FROM quality.coverage_report WHERE scope_key = 'icfs.sat'"
    )
    gaps = coverage["gaps"] if isinstance(coverage["gaps"], list) else json.loads(coverage["gaps"])
    assert any("public UI does not list" in g["what"] or "history" in g["what"].lower() for g in gaps)
    filing = scalar(
        db,
        "SELECT count(*) FROM canonical.ext_fcc_icfs_filing_v WHERE icfs_file_number = 'SAT-LOA-20261119-00459'",
    )
    assert int(filing) == 1
    hard = evaluate_hard_rules(
        load_policy(), {"crafted_internal_rpc": True, "allowed_methods": ["GET", "HEAD"]}
    )
    assert hard is not None and hard.decision == "block"


def test_at8_entities_frn_merge_and_affiliates(db):
    results = onboard_pilot(db, settings=load_settings(), confirm_sample_backfill=True)
    assert all(r.status in {"completed", "parked"} for r in results)
    frn_entities = scalar(
        db,
        """
        SELECT count(DISTINCT entity_id) FROM canonical.identifier
         WHERE scheme = 'fcc.frn' AND value = '0025897208' AND superseded_at IS NULL
        """,
    )
    assert int(frn_entities) == 1
    names = one(
        db,
        """
        SELECT p.attrs FROM canonical.party_v p
          JOIN canonical.identifier i ON i.entity_id = p.entity_id
         WHERE i.scheme = 'fcc.frn' AND i.value = '0025897208' AND p.superseded_at IS NULL
        """,
    )
    attrs = names["attrs"] if isinstance(names["attrs"], dict) else json.loads(names["attrs"])
    assert {
        "SpaceX",
        "Space Exploration Technologies Corp",
        "Space Exploration Technologies Corporation",
    } <= set(attrs["names"])
    queued = scalar(
        db,
        """
        SELECT count(*) FROM resolution.assertion
         WHERE decision = 'unresolved' AND decided_by = 'queue:human' AND superseded_at IS NULL
        """,
    )
    assert int(queued) >= 1
    same = scalar(
        db,
        """
        SELECT count(*) FROM resolution.assertion a
         WHERE a.decision = 'same_as' AND a.superseded_at IS NULL
           AND (a.entity_a IN (SELECT entity_id FROM canonical.party_v WHERE display_name ILIKE '%astranis%')
             OR a.entity_b IN (SELECT entity_id FROM canonical.party_v WHERE display_name ILIKE '%astranis%'))
        """,
    )
    assert int(same) == 0
    affiliate = scalar(
        db,
        """
        SELECT count(*) FROM graph.relationship_v
         WHERE rel_type = 'affiliated_with' AND superseded_at IS NULL
        """,
    )
    assert int(affiliate) >= 1
    evidence = scalar(
        db, "SELECT count(*) FROM evidence.fact_evidence WHERE fact_table = 'graph.relationship_v'"
    )
    assert int(evidence) >= 1


def test_at9_qa_from_chunks(db):
    onboard_target(db, "ecfs.docket.23-320", settings=load_settings(), confirm_sample_backfill=True)
    from regintel.agents.runner import FixtureRunner

    result, answer = FixtureRunner().answer_dockets(db, "Which dockets does FCC 24-52 cover?")
    assert result.runtime == "fixture" and result.ok
    assert set(answer["dockets"]) >= {"23-320", "17-108"}
    assert answer["citations"][0]["page"] == 1
    assert answer["answered_from"] == "document_text_chunk"
    runs = scalar(db, "SELECT count(*) FROM audit.agent_run WHERE runtime = 'fixture'")
    assert int(runs) == 1


def test_at10_breaking_drift_not_switched(db):
    platform = seed_platform(db)
    before = scalar(
        db,
        """
        SELECT count(*) FROM registry.integration_version v
          JOIN registry.integration i ON i.integration_id = v.integration_id
         WHERE i.scope_key = 'uls.microwave' AND v.status = 'active'
        """,
    )
    outcome = handle_width_drift(
        db,
        platform,
        load_policy(),
        find_spec("uls.microwave"),
        path=ROOT / "tests" / "golden" / "lo_52_fields.dat",
        record_type="LO",
        operator="local",
    )
    assert outcome["severity"] == "breaking"
    assert outcome["observed"] == 52 and outcome["expected"] == 51
    assert outcome["waiting"] is True
    assert outcome["switched"] is False
    after = scalar(
        db,
        """
        SELECT count(*) FROM registry.integration_version v
          JOIN registry.integration i ON i.integration_id = v.integration_id
         WHERE i.scope_key = 'uls.microwave' AND v.status = 'active'
        """,
    )
    assert int(before) == int(after) == 1
    step = one(
        db, "SELECT status, decision FROM workflow.workflow_step WHERE step_name = 'gate:drift_reentry'"
    )
    assert step["status"] == "waiting_approval"
    assert step["decision"] == "human_required"
    assert scalar(db, "SELECT count(*) FROM raw.source_record") == 0


def test_smoke_sql(engine):
    import conftest

    conftest.truncate(engine)
    url = conftest.psql_dsn()
    completed = subprocess.run(
        ["psql", url, "-f", str(ROOT / "tests" / "smoke_test.sql")],
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "known_now" in completed.stdout
    assert "robots_override" in completed.stdout


def test_schema_table_count(engine):
    with engine.connect() as conn:
        count = conn.execute(
            __import__("sqlalchemy").text(
                """
                SELECT count(*) FROM information_schema.tables
                 WHERE table_schema NOT IN ('pg_catalog', 'information_schema', 'public')
                   AND table_type = 'BASE TABLE'
                """
            )
        ).scalar_one()
    # 67 in the Phase 4 baseline, plus workflow.host_slot, workflow.completion,
    # and workflow.harvest_item (migration 0004), plus canonical.auction_bid_v
    # (migration 0011).
    assert int(count) == 71


def _within(observed: int, expected: int, pct: float = 2.0) -> bool:
    if expected == 0:
        return observed == 0
    return abs(observed - expected) / expected * 100.0 <= pct


def test_checked_in_specs_keep_els_parked():
    specs = load_specs()
    assert any(s["scope"]["key"] == "els.part5" and s["status"] == "parked" for s in specs)
    assert os.environ.get("REGINTEL_LIVE_HTTP") == "0"
