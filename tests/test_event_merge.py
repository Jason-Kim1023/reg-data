"""Duplicate auction events fold onto the oldest, and the import check allows every obtained_via."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import text

from regintel.ingest.canonical import (
    add_identifier,
    ensure_entity,
    insert_provenance,
    link_relationship,
    write_event,
)
from regintel.ingest.events import merge_duplicate_events
from regintel.runtime.platform import seed_platform


def test_duplicate_auction_events_fold_onto_the_oldest(db):
    platform = seed_platform(db)
    source_id = platform.sources["ofcom.spectrum_auction"]
    when = datetime(2021, 4, 27, tzinfo=UTC)
    prov = insert_provenance(
        db,
        source_id=source_id,
        source_record_id=None,
        method="human",
        source_identifier="700mhz-2021",
    )
    older = ensure_entity(db, "Event", jurisdiction="GB", authority_id=platform.authority_id)
    newer = ensure_entity(db, "Event", jurisdiction="GB", authority_id=platform.authority_id)
    other = ensure_entity(db, "Event", jurisdiction="GB", authority_id=platform.authority_id)
    award = ensure_entity(db, "Authorization", jurisdiction="GB", authority_id=platform.authority_id)
    bid = ensure_entity(db, "AuctionBid", jurisdiction="GB", authority_id=platform.authority_id)
    write_event(
        db,
        entity_id=older,
        event_kind="spectrum_auction",
        occurred_at=when,
        provenance_id=prov,
        description="awards",
        attrs={"auction_id": "700mhz-2021"},
    )
    write_event(
        db,
        entity_id=newer,
        event_kind="spectrum_auction",
        occurred_at=when,
        provenance_id=prov,
        description="bids",
        attrs={"auction_id": "700mhz-2021"},
    )
    write_event(
        db,
        entity_id=other,
        event_kind="spectrum_auction",
        occurred_at=when,
        provenance_id=prov,
        description="other award",
        attrs={"auction_id": "mmwave-2025"},
    )
    add_identifier(db, newer, "event.natural_key", "700mhz-2021|spectrum_auction", prov, when)
    link_relationship(
        db,
        rel_type="resulted_in",
        from_id=older,
        to_id=award,
        provenance_id=prov,
        valid_from=when,
    )
    link_relationship(
        db,
        rel_type="bid_in",
        from_id=bid,
        to_id=newer,
        provenance_id=prov,
        valid_from=when,
    )

    assert merge_duplicate_events(db)["merged"] == 1

    current = db.execute(
        text(
            """
            SELECT entity_id
              FROM canonical.event_v
             WHERE superseded_at IS NULL
               AND event_kind = 'spectrum_auction'
            """
        )
    ).scalars().all()
    assert set(current) == {older, other}
    ends = db.execute(
        text(
            """
            SELECT rel_type, from_entity_id, to_entity_id
              FROM graph.relationship_v
             WHERE superseded_at IS NULL
               AND rel_type IN ('resulted_in', 'bid_in')
            """
        )
    ).all()
    assert {(row.rel_type, row.from_entity_id, row.to_entity_id) for row in ends} == {
        ("resulted_in", older, award),
        ("bid_in", bid, older),
    }
    owner = db.execute(
        text(
            """
            SELECT entity_id FROM canonical.identifier
             WHERE scheme = 'event.natural_key'
               AND value = '700mhz-2021|spectrum_auction'
               AND superseded_at IS NULL
            """
        )
    ).scalar_one()
    assert owner == older


def test_obtained_via_accepts_import_choices_and_keeps_http(db):
    platform = seed_platform(db)
    source_id = platform.sources["ofcom.spectrum_auction"]
    for via in ("browser_automation", "browser_download", "http", "http_get", "manual"):
        db.execute(
            text(
                """
                INSERT INTO registry.access_observation
                  (source_id, host, egress, outcome, obtained_via)
                VALUES (:source, 'www.ofcom.org.uk', 'other', 'ok', :via)
                """
            ),
            {"source": source_id, "via": via},
        )
    stored = db.execute(
        text(
            """
            SELECT obtained_via FROM registry.access_observation
             WHERE source_id = :source
             ORDER BY obtained_via
            """
        ),
        {"source": source_id},
    ).scalars().all()
    assert stored == ["browser_automation", "browser_download", "http", "http_get", "manual"]
