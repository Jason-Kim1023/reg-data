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
