"""schema review writes one proposal and does not write a second for the same title."""

from __future__ import annotations

from sqlalchemy import text

from regintel.validation.schema_review import review_schema


def test_record_is_idempotent_and_a_large_change_waits(db):
    proposal = {
        "title": "Auction result extension",
        "target": "canonical.ext_auction_result_v",
        "kind": "table",
        "change_size": "large",
        "why": "A winning bid is not a filing or an authorization.",
        "alternatives": ["store the amount on authorization.attrs"],
        "columns": ["auction_id", "amount"],
    }
    first = review_schema(db, proposal, record=True)
    assert first["gate"] == "human"
    assert first["recorded"]["status"] == "awaiting_review"
    second = review_schema(db, proposal, record=True)
    assert second["recorded"]["status"] == "already_recorded"
    count = db.execute(text("SELECT count(*) FROM ontology.schema_proposal")).scalar_one()
    assert int(count) == 1
