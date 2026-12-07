"""Already-fetched files and existing document rows enter the current model once."""

from __future__ import annotations

from sqlalchemy import text

from regintel.runtime.import_existing import import_existing


def test_empty_capture_is_a_gap_and_rerun_does_not_duplicate(db, tmp_path):
    kept = tmp_path / "applications" / "SAT-LOA-20261119-00459"
    (kept / "exhibits").mkdir(parents=True)
    (kept / "page.html").write_text("<html>applicant Example Carrier</html>", encoding="utf-8")
    (kept / "exhibits" / "note.pdf").write_bytes(b"%PDF-1.4\n")
    empty = tmp_path / "applications" / "SAT-AMD-00000000-00000"
    empty.mkdir(parents=True)
    (empty / "page.html").write_text("  \n", encoding="utf-8")

    first = import_existing(db, "fcc.icfs:service=sat", raw_dir=str(tmp_path))
    assert first["ok"] is True
    assert first["records"] == 1
    assert first["gaps"] == 1
    assert first["stored"] == 1
    versions = db.execute(text("SELECT count(*) FROM doc.document_version")).scalar_one()
    parent = db.execute(
        text(
            """
            SELECT parent_record_id FROM workflow.harvest_item
             WHERE status = 'stored'
            """
        )
    ).scalar_one()
    assert parent is not None

    second = import_existing(db, "fcc.icfs:service=sat", raw_dir=str(tmp_path))
    assert second["records"] == 0
    assert second["skipped"] == 1
    assert second["linked"] == 1
    assert db.execute(text("SELECT count(*) FROM doc.document_version")).scalar_one() == versions
    assert db.execute(text("SELECT count(*) FROM workflow.harvest_item WHERE status = 'gap'")).scalar_one() == 1
    assert (
        db.execute(text("SELECT count(*) FROM raw.source_record WHERE natural_key LIKE 'icfs:%'")).scalar_one()
        == 1
    )


def test_from_database_links_the_existing_version(db, tmp_path):
    kept = tmp_path / "applications" / "SAT-LOA-20261119-00459"
    kept.mkdir(parents=True)
    (kept / "page.html").write_text("<html>applicant Example Carrier</html>", encoding="utf-8")
    import_existing(db, "fcc.icfs:service=sat", raw_dir=str(tmp_path))
    # The page import stores a source record and no document. Add a document the
    # way an older loader would have: a version and text, no harvest row.
    db.execute(text("DELETE FROM workflow.harvest_item"))
    db.execute(
        text(
            """
            INSERT INTO raw.raw_object (sha256, storage_uri, byte_size, media_type)
            VALUES ('abc123', 'memory://abc123', 4, 'application/pdf')
            ON CONFLICT (sha256) DO NOTHING
            """
        )
    )
    source_id = db.execute(text("SELECT source_id FROM registry.source WHERE source_key = 'fcc.icfs'")).scalar_one()
    db.execute(
        text(
            """
            INSERT INTO doc.document (source_id, source_document_ref, title, doc_kind)
            VALUES (:source, 'https://example.test/exhibit.pdf', 'exhibit', 'exhibit')
            """
        ),
        {"source": source_id},
    )
    db.execute(
        text(
            """
            INSERT INTO doc.document_version (document_id, raw_sha256, source_url, media_type, retrieved_at)
            SELECT document_id, 'abc123', 'https://example.test/exhibit.pdf', 'application/pdf', now()
              FROM doc.document
             WHERE source_document_ref = 'https://example.test/exhibit.pdf'
            """
        )
    )
    before = db.execute(text("SELECT count(*) FROM doc.document_version")).scalar_one()
    linked = import_existing(db, "icfs.sat", from_database=True)
    assert linked["ok"] is True
    assert linked["linked"] == 1
    assert db.execute(text("SELECT count(*) FROM doc.document_version")).scalar_one() == before
    status = db.execute(
        text(
            """
            SELECT status FROM workflow.harvest_item
             WHERE source_url = 'https://example.test/exhibit.pdf'
            """
        )
    ).scalar_one()
    assert status == "stored"
