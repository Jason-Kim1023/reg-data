"""Imported captures go through the spec parser and the normal file path."""

from __future__ import annotations

import json

import pytest
from sqlalchemy import text

from regintel.connectors.templates.portal_crawl import _already_stored
from regintel.runtime.import_existing import import_existing

_FILE = "SAT-LOA-20261119-00459"
_URL = "https://api-prod.fcc.gov/icfs-attachment/exp/api/v1/abc123def"
_OTHER = "https://example.test/other-scope.pdf"


def _capture(number: str, applicant: str, exhibit_url: str = _URL) -> dict:
    return {
        "url": f"https://fccprod.servicenowservices.com/icfs?id=ibfs_application_summary&number={number}",
        "applicant_name": applicant,
        "links": [
            [number, f"https://fccprod.servicenowservices.com/icfs?id=ibfs_application_summary&number={number}"],
            ["0032990756", "https://fccprod.servicenowservices.com/icfs?id=ibfs_frn_summary&number=0032990756"],
        ],
        "exhibits": {"narrative.txt": exhibit_url},
    }


def test_json_capture_maps_party_and_keeps_the_original_url(db, tmp_path):
    apps = tmp_path / "apps"
    files = tmp_path / "files"
    apps.mkdir()
    files.mkdir()
    (apps / "1.json").write_text(json.dumps(_capture(_FILE, "Example Carrier")), encoding="utf-8")
    (files / "narrative.txt").write_text("Exhibit text for the application.\n", encoding="utf-8")
    (apps / "empty.json").write_text("  \n", encoding="utf-8")

    first = import_existing(db, "fcc.icfs:service=sat", raw_dir=str(tmp_path))
    assert first["ok"] is True
    assert first["records"] == 1
    assert first["gaps"] >= 1
    assert first["stored"] == 1
    party = db.execute(
        text("SELECT display_name FROM canonical.party_v WHERE superseded_at IS NULL")
    ).scalar_one()
    assert party == "Example Carrier"
    frn = db.execute(text("SELECT value FROM canonical.identifier WHERE scheme = 'fcc.frn'")).scalar_one()
    assert frn == "0032990756"
    stored = db.execute(
        text("SELECT source_url, parent_record_id FROM workflow.harvest_item WHERE status = 'stored'")
    ).mappings().one()
    assert stored["source_url"] == _URL
    assert stored["parent_record_id"] is not None
    assert "file://" not in stored["source_url"]
    text_row = db.execute(text("SELECT count(*) FROM doc.document_text WHERE role = 'active'")).scalar_one()
    assert text_row == 1
    source_id = db.execute(text("SELECT source_id FROM registry.source WHERE source_key = 'fcc.icfs'")).scalar_one()
    assert _already_stored(db, source_id, f"icfs:{_FILE}") is True

    second = import_existing(db, "fcc.icfs:service=sat", raw_dir=str(tmp_path))
    assert second["records"] == 0
    assert second["stored"] == 0
    assert second["skipped"] >= 1
    assert db.execute(text("SELECT count(*) FROM raw.source_record WHERE natural_key = :key"), {"key": f"icfs:{_FILE}"}).scalar_one() == 1


def test_applicant_frn_beats_the_first_summary_link():
    from regintel.connectors.icfs_page import parse_icfs_capture

    parsed = parse_icfs_capture(
        {
            "file_number": "SAT-LOA-20260101-00001",
            "form": {
                "applicant_name": {"display_value": "Example Carrier, LLC"},
                "frn": {"display_value": "0012345678"},
            },
            "links": [
                [
                    "0032990756",
                    "https://fccprod.servicenowservices.com/icfs?id=ibfs_frn_summary&number=0032990756",
                ]
            ],
        }
    )
    assert parsed["applicant_name"] == "Example Carrier, LLC"
    assert parsed["frn"] == "0012345678"


def test_same_applicant_without_an_frn_is_one_party(db, tmp_path):
    apps = tmp_path / "apps"
    apps.mkdir()
    (tmp_path / "files").mkdir()

    def capture(number: str) -> dict:
        return {
            "url": f"https://fccprod.servicenowservices.com/icfs?id=ibfs_application_summary&number={number}",
            "applicant_name": "Example Carrier, LLC",
            "links": [
                [number, f"https://fccprod.servicenowservices.com/icfs?id=ibfs_application_summary&number={number}"]
            ],
        }

    (apps / "1.json").write_text(json.dumps(capture(_FILE)), encoding="utf-8")
    (apps / "2.json").write_text(json.dumps(capture("SAT-LOA-20261119-00460")), encoding="utf-8")
    result = import_existing(db, "fcc.icfs:service=sat", raw_dir=str(tmp_path))
    assert result["ok"] is True, result
    assert result["records"] == 2
    parties = db.execute(
        text("SELECT count(*) FROM canonical.party_v WHERE superseded_at IS NULL")
    ).scalar_one()
    assert parties == 1


def test_a_zip_named_as_text_is_unsupported_once(db, tmp_path):
    apps = tmp_path / "apps"
    files = tmp_path / "files"
    apps.mkdir()
    files.mkdir()
    (apps / "1.json").write_text(json.dumps(_capture(_FILE, "Example Carrier")), encoding="utf-8")
    (files / "narrative.txt").write_bytes(b"PK\x03\x04this is a zip, not text")
    first = import_existing(db, "fcc.icfs:service=sat", raw_dir=str(tmp_path))
    assert first["ok"] is True, first
    row = db.execute(
        text("SELECT status, gap_reason FROM workflow.harvest_item WHERE source_url = :url"),
        {"url": _URL},
    ).mappings().one()
    assert row["status"] == "gap"
    assert row["gap_reason"] == "unsupported_format"
    second = import_existing(db, "fcc.icfs:service=sat", raw_dir=str(tmp_path))
    assert second["gaps"] == 0
    assert second["skipped"] >= 1
    assert db.execute(text("SELECT count(*) FROM workflow.harvest_item WHERE gap_reason = 'unsupported_format'")).scalar_one() == 1


def test_same_natural_key_is_not_inserted_twice(db, tmp_path):
    apps = tmp_path / "apps"
    files = tmp_path / "files"
    apps.mkdir()
    files.mkdir()
    (apps / "1.json").write_text(json.dumps(_capture(_FILE, "Example Carrier")), encoding="utf-8")
    (apps / "2.json").write_text(json.dumps(_capture(_FILE, "Different Bytes Carrier")), encoding="utf-8")
    (files / "narrative.txt").write_text("one exhibit\n", encoding="utf-8")
    result = import_existing(db, "fcc.icfs:service=sat", raw_dir=str(tmp_path))
    assert result["records"] == 1
    assert result["skipped"] >= 1
    assert db.execute(text("SELECT count(*) FROM raw.source_record WHERE natural_key = :key"), {"key": f"icfs:{_FILE}"}).scalar_one() == 1


def test_import_commits_in_batches_and_resumes(db, tmp_path, monkeypatch):
    apps = tmp_path / "apps"
    files = tmp_path / "files"
    apps.mkdir()
    files.mkdir()
    (files / "narrative.txt").write_text("batch exhibit\n", encoding="utf-8")
    (apps / "1.json").write_text(json.dumps(_capture(_FILE, "Example Carrier")), encoding="utf-8")
    other = "SAT-LOA-20261119-00460"
    (apps / "2.json").write_text(json.dumps(_capture(other, "Second Carrier")), encoding="utf-8")

    def commit_each(session, counts, spec, dry_run):
        if not dry_run:
            session.commit()

    monkeypatch.setattr("regintel.runtime.import_existing._batch", commit_each)
    real = __import__("regintel.runtime.icfs_ingest", fromlist=["map_icfs_capture"]).map_icfs_capture
    calls = {"n": 0}

    def stop_on_second(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("stopped")
        return real(*args, **kwargs)

    monkeypatch.setattr("regintel.runtime.icfs_ingest.map_icfs_capture", stop_on_second)
    with pytest.raises(RuntimeError, match="stopped"):
        import_existing(db, "fcc.icfs:service=sat", raw_dir=str(tmp_path))
    db.rollback()
    assert db.execute(text("SELECT count(*) FROM raw.source_record WHERE natural_key LIKE 'icfs:%'")).scalar_one() == 1
    monkeypatch.setattr("regintel.runtime.icfs_ingest.map_icfs_capture", real)
    resumed = import_existing(db, "fcc.icfs:service=sat", raw_dir=str(tmp_path))
    assert resumed["records"] == 1
    assert resumed["skipped"] >= 1
    assert db.execute(text("SELECT count(*) FROM raw.source_record WHERE natural_key LIKE 'icfs:%'")).scalar_one() == 2


def test_from_database_is_scoped_and_rerun_is_skipped(db, tmp_path):
    apps = tmp_path / "apps"
    files = tmp_path / "files"
    apps.mkdir()
    files.mkdir()
    (apps / "1.json").write_text(json.dumps(_capture(_FILE, "Example Carrier")), encoding="utf-8")
    (files / "narrative.txt").write_text("linked later\n", encoding="utf-8")
    import_existing(db, "fcc.icfs:service=sat", raw_dir=str(tmp_path))
    db.execute(text("DELETE FROM workflow.harvest_item"))
    source_id = db.execute(text("SELECT source_id FROM registry.source WHERE source_key = 'fcc.icfs'")).scalar_one()
    _insert_version(db, source_id, _OTHER)
    # A raw row for another service on the same source must not pull its document in.
    digest = "c" * 64
    db.execute(
        text(
            """
            INSERT INTO raw.raw_object (sha256, storage_uri, byte_size, media_type)
            VALUES (:sha, 'memory://other', 4, 'application/json')
            ON CONFLICT (sha256) DO NOTHING
            """
        ),
        {"sha": digest},
    )
    ingest = db.execute(text("SELECT ingest_run_id FROM raw.ingest_run LIMIT 1")).scalar_one()
    db.execute(
        text(
            """
            INSERT INTO raw.source_record (
                source_id, ingest_run_id, raw_sha256, locator, record_type, natural_key, record_sha256
            ) VALUES (
                :source, :ingest, :sha, '{}'::jsonb, 'application', 'icfs:SES-LIC-20261119-00001', :sha
            )
            """
        ),
        {"source": source_id, "ingest": ingest, "sha": digest},
    )
    linked = import_existing(db, "fcc.icfs:service=sat", from_database=True)
    assert linked["linked"] == 1
    assert linked["skipped"] == 0
    urls = db.execute(text("SELECT source_url FROM workflow.harvest_item WHERE status = 'stored'")).scalars().all()
    assert urls == [_URL]
    parent = db.execute(text("SELECT parent_record_id FROM workflow.harvest_item")).scalar_one()
    assert parent is not None
    again = import_existing(db, "fcc.icfs:service=sat", from_database=True)
    assert again["linked"] == 0
    assert again["skipped"] == 1


def test_issued_document_parent_comes_from_the_filing_that_cites_it(db):
    da_here = "https://docs.fcc.gov/public/attachments/DA-HERE.pdf"
    da_there = "https://docs.fcc.gov/public/attachments/DA-THERE.pdf"
    here = import_existing(
        db,
        "fcc.ecfs:docket=23-320",
        raw_dir=_filing_dir(db, "23-320", "501", da_here),
    )
    assert here["records"] == 1
    there = import_existing(
        db,
        "fcc.ecfs:docket=26-302",
        raw_dir=_filing_dir(db, "26-302", "502", da_there),
    )
    assert there["records"] == 1
    source_id = db.execute(text("SELECT source_id FROM registry.source WHERE source_key = 'fcc.ecfs'")).scalar_one()
    db.execute(text("DELETE FROM workflow.harvest_item"))
    _insert_version(db, source_id, da_here)
    _insert_version(db, source_id, da_there)
    linked = import_existing(db, "fcc.ecfs:docket=23-320", from_database=True)
    assert linked["linked"] == 1
    row = db.execute(
        text("SELECT source_url, parent_record_id FROM workflow.harvest_item")
    ).mappings().one()
    assert row["source_url"] == da_here
    assert row["parent_record_id"] is not None
    filing = db.execute(
        text("SELECT natural_key FROM raw.source_record WHERE source_record_id = :id"),
        {"id": row["parent_record_id"]},
    ).scalar_one()
    assert filing == "ecfs:501"
    again = import_existing(db, "fcc.ecfs:docket=23-320", from_database=True)
    assert again["linked"] == 0
    assert again["skipped"] == 1


def test_legacy_file_number_display_value_and_file_field():
    from regintel.connectors.icfs_page import parse_icfs_capture

    parsed = parse_icfs_capture(
        {
            "file_number": "SAT-T/C-20010315-00001",
            "url": "https://fccprod.servicenowservices.com/icfs?id=ibfs_application_summary",
            "xhr": [
                {
                    "body": json.dumps(
                        {"applicant_name": {"display_value": "Example Carrier, LLC", "value": "abc"}}
                    )
                }
            ],
            "files": {
                "slot": {
                    "file": "narrative.pdf",
                    "url": "https://api-prod.fcc.gov/icfs-attachment/exp/api/v1/abc123",
                }
            },
        }
    )
    assert parsed["file_number"] == "SAT-T/C-20010315-00001"
    assert parsed["applicant_name"] == "Example Carrier, LLC"
    assert parsed["exhibits"][0]["filename"] == "narrative.pdf"
    assert parsed["exhibits"][0]["url"].endswith("abc123")


def test_skipped_record_still_attaches_exhibits(db, tmp_path):
    apps = tmp_path / "apps"
    files = tmp_path / "files"
    apps.mkdir()
    files.mkdir()
    (apps / "1.json").write_text(json.dumps(_capture(_FILE, "Example Carrier")), encoding="utf-8")
    first = import_existing(db, "fcc.icfs:service=sat", raw_dir=str(tmp_path))
    assert first["records"] == 1
    assert first["stored"] == 0
    (files / "narrative.txt").write_text("arrived on the second pass\n", encoding="utf-8")
    second = import_existing(db, "fcc.icfs:service=sat", raw_dir=str(tmp_path))
    assert second["records"] == 0
    assert second["skipped"] >= 1
    assert second["stored"] == 1
    parent = db.execute(
        text("SELECT parent_record_id FROM workflow.harvest_item WHERE source_url = :url"),
        {"url": _URL},
    ).scalar_one()
    assert parent is not None


def test_import_closes_its_run_so_onboard_can_start(db, tmp_path):
    from regintel.workflow.engine import create_request, create_run

    apps = tmp_path / "apps"
    apps.mkdir()
    (apps / "1.json").write_text(json.dumps(_capture(_FILE, "Example Carrier")), encoding="utf-8")
    scope = "icfs.sat"
    source_id = None
    # A leftover import run from before this fix used the onboard workflow type.
    seeded = import_existing(db, "fcc.icfs:service=sat", raw_dir=str(tmp_path))
    source_id = db.execute(text("SELECT source_id FROM registry.source WHERE source_key = 'fcc.icfs'")).scalar_one()
    db.execute(
        text(
            """
            INSERT INTO workflow.workflow_run (
                run_id, workflow_type, workflow_version, source_id, scope_key,
                state, status, idempotency_key
            ) VALUES (
                gen_random_uuid(), 'onboard_source', '4.0.0', :source, :scope,
                'ACCEPTED', 'running', :key
            )
            """
        ),
        {"source": source_id, "scope": scope, "key": f"import-run:{scope}:stale"},
    )
    db.commit()
    again = import_existing(db, "fcc.icfs:service=sat", raw_dir=str(tmp_path))
    assert again["ok"] is True
    running = db.execute(
        text(
            """
            SELECT count(*) FROM workflow.workflow_run
             WHERE scope_key = :scope AND status IN ('running', 'waiting')
               AND idempotency_key LIKE 'import-run:%'
            """
        ),
        {"scope": scope},
    ).scalar_one()
    assert running == 0
    create_run(
        db,
        request_id=create_request(
            db,
            target_ref=f"fcc.icfs/{scope}",
            idempotency_key="onboard-after-import",
            history_mode="full_history",
            requested_by="test",
        ),
        source_id=source_id,
        scope_key=scope,
        idempotency_key="run-after-import",
    )
    assert seeded["run_id"]


def test_one_stored_page_links_every_filing_in_it(db, tmp_path):
    """Two source rows can share one raw object. Parsing it once still links both filings."""
    from regintel.config import load_settings
    from regintel.fetch.store import store_for
    from regintel.ingest.canonical import ensure_raw_object

    da_a = "https://docs.fcc.gov/public/attachments/DA-A.pdf"
    da_b = "https://docs.fcc.gov/public/attachments/DA-B.pdf"
    import_existing(db, "fcc.ecfs:docket=23-320", raw_dir=_filing_dir(db, "23-320", "501", da_a))
    import_existing(db, "fcc.ecfs:docket=23-320", raw_dir=_filing_dir(db, "23-320", "503", da_b))
    combined = {
        "filing": [
            {
                "id_submission": "501",
                "proceedings": [{"name": "23-320"}],
                "documents": [{"src": da_a}],
            },
            {
                "id_submission": "503",
                "proceedings": [{"name": "23-320"}],
                "documents": [{"src": da_b}],
            },
        ]
    }
    body = json.dumps(combined).encode()
    digest, uri = store_for(load_settings()).put(body, "application/json")
    ensure_raw_object(db, digest, uri, len(body), "application/json")
    db.execute(
        text("UPDATE raw.source_record SET raw_sha256 = :sha WHERE natural_key IN ('ecfs:501', 'ecfs:503')"),
        {"sha": digest},
    )
    db.execute(text("DELETE FROM workflow.harvest_item"))
    source_id = db.execute(text("SELECT source_id FROM registry.source WHERE source_key = 'fcc.ecfs'")).scalar_one()
    _insert_version(db, source_id, da_a)
    _insert_version(db, source_id, da_b)
    linked = import_existing(db, "fcc.ecfs:docket=23-320", from_database=True)
    assert linked["linked"] == 2
    urls = set(db.execute(text("SELECT source_url FROM workflow.harvest_item")).scalars().all())
    assert urls == {da_a, da_b}


def _filing_dir(db, docket: str, submission: str, document_url: str) -> str:
    del db
    import tempfile
    from pathlib import Path

    root = Path(tempfile.mkdtemp())
    filings = root / "filings"
    filings.mkdir()
    payload = {
        "filing": [
            {
                "id_submission": submission,
                "proceedings": [{"name": docket, "id_proceeding": int(submission)}],
                "filers": [{"name": "Example Carrier"}],
                "submissiontype": {"short": "COMMENT"},
                "documents": [{"src": document_url}],
            }
        ]
    }
    (filings / f"{submission}.json").write_text(json.dumps(payload), encoding="utf-8")
    return str(root)


def test_a_stored_identifier_closes_the_renamed_missing_url_gap(db):
    from regintel.fetch.ledger import bind_download
    from regintel.ingest.canonical import ensure_raw_object

    sid = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
    digest = "cd" * 32
    ensure_raw_object(db, digest, "memory://exhibit", 4, "application/pdf")
    bind_download(
        db,
        scope_key="icfs.sat",
        url=f"https://api-prod.fcc.gov/icfs-attachment/exp/api/v1/{sid}",
        status="stored",
        sha256=digest,
    )
    bind_download(
        db,
        scope_key="icfs.sat",
        url=f"missing:files/SAT-LOA-20260101-00001__{sid}.pdf",
        status="gap",
        gap_reason="missing_url",
    )
    result = import_existing(db, "fcc.icfs:service=sat", from_database=True)
    assert result["ok"] is True
    assert result["gaps_closed"] == 1
    row = db.execute(
        text(
            """
            SELECT status, gap_reason FROM workflow.harvest_item
             WHERE source_url = :url
            """
        ),
        {"url": f"missing:files/SAT-LOA-20260101-00001__{sid}.pdf"},
    ).one()
    assert row.status == "stored"
    assert row.gap_reason is None


def test_filling_the_applicant_closes_the_missing_applicant_gap(db, tmp_path):
    from regintel.runtime.ingest_shared import write_coverage

    apps = tmp_path / "apps"
    apps.mkdir()
    (tmp_path / "files").mkdir()
    number = _FILE
    url = f"https://fccprod.servicenowservices.com/icfs?id=ibfs_application_summary&number={number}"
    (apps / "1.json").write_text(
        json.dumps({"url": url, "applicant_name": "", "links": [[number, url]]}),
        encoding="utf-8",
    )
    first = import_existing(db, "fcc.icfs:service=sat", raw_dir=str(tmp_path))
    assert first["ok"] is True, first
    gap = db.execute(
        text(
            """
            SELECT status, gap_reason FROM workflow.harvest_item
             WHERE gap_reason = 'applicant_missing'
            """
        )
    ).one()
    assert gap.status == "gap"
    source_id = db.execute(
        text("SELECT source_id FROM registry.source WHERE source_key = 'fcc.icfs'")
    ).scalar_one()
    run_id = db.execute(
        text("SELECT run_id FROM workflow.workflow_run WHERE scope_key = 'icfs.sat' LIMIT 1")
    ).scalar_one()
    write_coverage(
        db,
        run_id=run_id,
        source_id=source_id,
        scope_key="icfs.sat",
        history_mode="full_history",
        summary={},
        gaps=[
            {
                "what": f"applicant name missing for {number}",
                "why": "The rendered summary had no applicant. No placeholder name was stored.",
            }
        ],
    )
    (apps / "1.json").write_text(json.dumps(_capture(number, "Example Carrier")), encoding="utf-8")
    second = import_existing(db, "fcc.icfs:service=sat", raw_dir=str(tmp_path))
    assert second["ok"] is True, second
    closed = db.execute(
        text(
            """
            SELECT status, gap_reason FROM workflow.harvest_item
             WHERE source_url = :url
            """
        ),
        {"url": url},
    ).one()
    assert closed.status == "stored"
    assert closed.gap_reason is None
    report = db.execute(text("SELECT gaps FROM quality.coverage_report")).scalar_one()
    assert report[0]["superseded_at"]


def test_a_stored_file_closes_the_missing_url_gap(db):
    from regintel.fetch.ledger import bind_download
    from regintel.ingest.canonical import ensure_raw_object

    digest = "ab" * 32
    ensure_raw_object(db, digest, "memory://narrative", 4, "application/pdf")
    bind_download(
        db,
        scope_key="icfs.sat",
        url="https://example.test/files/narrative.pdf",
        status="stored",
        sha256=digest,
    )
    bind_download(
        db,
        scope_key="icfs.sat",
        url="missing:exhibits/narrative.pdf",
        status="gap",
        gap_reason="missing_url",
    )
    result = import_existing(db, "fcc.icfs:service=sat", from_database=True)
    assert result["ok"] is True
    assert result["gaps_closed"] == 1
    row = db.execute(
        text(
            """
            SELECT status, gap_reason FROM workflow.harvest_item
             WHERE source_url = 'missing:exhibits/narrative.pdf'
            """
        )
    ).one()
    assert row.status == "stored"
    assert row.gap_reason is None


def _insert_version(db, source_id, url: str) -> None:
    digest = url.encode().hex()[:64].ljust(64, "a")
    db.execute(
        text(
            """
            INSERT INTO raw.raw_object (sha256, storage_uri, byte_size, media_type)
            VALUES (:sha, 'memory://doc', 4, 'application/pdf')
            ON CONFLICT (sha256) DO NOTHING
            """
        ),
        {"sha": digest},
    )
    db.execute(
        text(
            """
            INSERT INTO doc.document (source_id, source_document_ref, title, doc_kind)
            VALUES (:source, :url, 'exhibit', 'exhibit')
            """
        ),
        {"source": source_id, "url": url},
    )
    db.execute(
        text(
            """
            INSERT INTO doc.document_version (document_id, raw_sha256, source_url, media_type, retrieved_at)
            SELECT document_id, :sha, :url, 'application/pdf', now()
              FROM doc.document
             WHERE source_document_ref = :url
            """
        ),
        {"sha": digest, "url": url},
    )


def test_obtained_file_dry_run_writes_no_registry_rows(db, tmp_path):
    path = tmp_path / "rows.csv"
    path.write_bytes(b"holder,license\nExample,AAA\n")
    before = {
        table: db.execute(text(f"SELECT count(*) FROM {table}")).scalar()
        for table in ("registry.source", "registry.authority", "workflow.workflow_run")
    }
    result = import_existing(
        db,
        "fcc.auction:auction=105",
        file=str(path),
        source_url="https://example.test/rows.csv",
        obtained_via="browser_download",
        dry_run=True,
    )
    after = {
        table: db.execute(text(f"SELECT count(*) FROM {table}")).scalar()
        for table in before
    }
    assert result["dry_run"] is True
    assert after == before
