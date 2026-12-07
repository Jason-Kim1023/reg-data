"""Fixture stand-in for the fresh-clone acceptance flow.

The live run is MB Docket 26-302 on the VM. CI uses the checked-in fixtures
and the same checks: locators, a cited search hit, and no suspicious file.
"""

from __future__ import annotations

from sqlalchemy import text

from regintel.config import load_settings
from regintel.runtime.onboard import onboard_target
from regintel.search.fts import search_chunks
from regintel.validation.audit import audit_attachments


def test_fixture_onboard_has_locators_a_citation_and_no_suspicious_file(db):
    onboard_target(db, "ecfs.docket.23-320", settings=load_settings(), confirm_sample_backfill=True)
    missing = db.execute(
        text(
            """
            SELECT count(*)
              FROM doc.document_text_chunk c
              JOIN doc.document_text t ON t.document_text_id = c.document_text_id
             WHERE t.role = 'active' AND t.superseded_at IS NULL
               AND NOT EXISTS (
                    SELECT 1 FROM doc.document_text_chunk_loc l WHERE l.chunk_id = c.chunk_id
               )
            """
        )
    ).scalar_one()
    assert int(missing) == 0
    found = search_chunks(db, "docket")
    assert found["ok"] is True
    assert found["hits"][0]["page"] >= 1
    assert found["hits"][0]["quote"]
    report = audit_attachments(db, "ecfs.docket.23-320")
    assert report["counts"]["suspicious"] == 0
