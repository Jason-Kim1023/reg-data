"""Exact normalized names become one party. Two FRNs, and a foreign FRN, do not."""

from __future__ import annotations

import json
from datetime import UTC, datetime

from sqlalchemy import text

from regintel.cli.main import main
from regintel.connectors.parties import classify_party
from regintel.ingest.canonical import (
    add_identifier,
    as_ts,
    ensure_entity,
    find_by_identifier,
    insert_provenance,
    link_relationship,
    write_party,
)
from regintel.resolution.entities import find_or_create_party, resolve_parties
from regintel.runtime.platform import seed_platform


def _party(db, platform, prov, name: str, normalized: str):
    entity = ensure_entity(db, "Party", authority_id=platform.authority_id)
    write_party(
        db,
        entity_id=entity,
        party_kind="organization",
        display_name=name,
        normalized_name=normalized,
        provenance_id=prov,
        valid_from=as_ts(datetime(2026, 1, 1, tzinfo=UTC)),
    )
    return entity


def test_merge_moves_the_relationship_and_keeps_the_frn(db):
    platform = seed_platform(db)
    prov = insert_provenance(
        db,
        source_id=platform.sources["fcc.icfs"],
        source_record_id=None,
        method="human",
        source_identifier="merge",
    )
    when = as_ts(datetime(2026, 1, 1, tzinfo=UTC))
    survivor = _party(db, platform, prov, "Example Carrier, LLC", "example carrier")
    duplicate = _party(db, platform, prov, "Example Carrier Inc", "example carrier")
    add_identifier(db, survivor, "fcc.frn", "0012345678", prov, when)
    filing = ensure_entity(db, "Filing", authority_id=platform.authority_id)
    link_relationship(
        db,
        rel_type="applied_by",
        from_id=filing,
        to_id=duplicate,
        provenance_id=prov,
        valid_from=when,
    )
    first = resolve_parties(db)
    assert first["merged"] == 1
    current = db.execute(
        text(
            """
            SELECT entity_id FROM canonical.party_v
             WHERE superseded_at IS NULL AND normalized_name = 'example carrier'
            """
        )
    ).scalars().all()
    assert current == [survivor]
    assert find_by_identifier(db, "fcc.frn", "0012345678") == survivor
    moved = db.execute(
        text(
            """
            SELECT to_entity_id FROM graph.relationship_v
             WHERE rel_type = 'applied_by' AND from_entity_id = :filing
               AND superseded_at IS NULL
            """
        ),
        {"filing": filing},
    ).scalar_one()
    assert moved == survivor
    again = resolve_parties(db)
    assert again["merged"] == 0


def test_two_frns_under_one_name_stay_split(db):
    platform = seed_platform(db)
    prov = insert_provenance(
        db,
        source_id=platform.sources["fcc.icfs"],
        source_record_id=None,
        method="human",
        source_identifier="split",
    )
    when = as_ts(datetime(2026, 1, 1, tzinfo=UTC))
    left = _party(db, platform, prov, "Example Carrier, LLC", "example carrier")
    right = _party(db, platform, prov, "Example Carrier Inc", "example carrier")
    add_identifier(db, left, "fcc.frn", "0011111111", prov, when)
    add_identifier(db, right, "fcc.frn", "0022222222", prov, when)
    assert resolve_parties(db)["merged"] == 0
    current = db.execute(
        text("SELECT count(*) FROM canonical.party_v WHERE superseded_at IS NULL")
    ).scalar_one()
    assert current == 2


def test_a_foreign_frn_is_not_attached(db):
    platform = seed_platform(db)
    prov = insert_provenance(
        db,
        source_id=platform.sources["fcc.icfs"],
        source_record_id=None,
        method="human",
        source_identifier="foreign",
    )
    when = as_ts(datetime(2026, 1, 1, tzinfo=UTC))
    other = find_or_create_party(
        db, name="Other Company, LLC", frn="0011111111", authority_id=platform.authority_id
    )
    write_party(
        db,
        entity_id=other,
        party_kind="organization",
        display_name="Other Company, LLC",
        normalized_name="other company",
        provenance_id=prov,
        valid_from=when,
    )
    add_identifier(db, other, "fcc.frn", "0011111111", prov, when)
    applicant = find_or_create_party(
        db, name="Example Carrier, LLC", frn="0011111111", authority_id=platform.authority_id
    )
    assert applicant != other
    write_party(
        db,
        entity_id=applicant,
        party_kind="organization",
        display_name="Example Carrier, LLC",
        normalized_name="example carrier",
        provenance_id=prov,
        valid_from=when,
    )
    add_identifier(db, applicant, "fcc.frn", "0011111111", prov, when)
    assert find_by_identifier(db, "fcc.frn", "0011111111") == other
    again = find_or_create_party(
        db, name="Example Carrier, LLC", frn="0011111111", authority_id=platform.authority_id
    )
    assert again == applicant


def test_resolve_parties_dry_run_writes_nothing(db, capsys):
    platform = seed_platform(db)
    prov = insert_provenance(
        db,
        source_id=platform.sources["fcc.icfs"],
        source_record_id=None,
        method="human",
        source_identifier="dry",
    )
    _party(db, platform, prov, "Example Carrier, LLC", "example carrier")
    _party(db, platform, prov, "Example Carrier Inc", "example carrier")
    db.commit()
    assert main(["resolve", "parties", "--dry-run"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True
    assert payload["merged"] == 1
    current = db.execute(
        text("SELECT count(*) FROM canonical.party_v WHERE superseded_at IS NULL")
    ).scalar_one()
    assert current == 2
    queued = db.execute(
        text("SELECT count(*) FROM resolution.assertion WHERE superseded_at IS NULL")
    ).scalar_one()
    assert queued == 0


def test_a_two_character_name_is_not_merged(db):
    platform = seed_platform(db)
    prov = insert_provenance(
        db,
        source_id=platform.sources["fcc.icfs"],
        source_record_id=None,
        method="human",
        source_identifier="short",
    )
    _party(db, platform, prov, "CN", "cn")
    _party(db, platform, prov, "CN", "cn")
    assert resolve_parties(db)["merged"] == 0
    current = db.execute(
        text("SELECT count(*) FROM canonical.party_v WHERE superseded_at IS NULL AND normalized_name = 'cn'")
    ).scalar_one()
    assert current == 2
    stored = {
        row[0]
        for row in db.execute(text("SELECT entity_id FROM canonical.party_v WHERE superseded_at IS NULL"))
    }
    fresh = find_or_create_party(db, name="CN", authority_id=platform.authority_id)
    assert fresh not in stored


def test_merge_resumes_in_batches(db):
    platform = seed_platform(db)
    prov = insert_provenance(
        db,
        source_id=platform.sources["fcc.icfs"],
        source_record_id=None,
        method="human",
        source_identifier="batches",
    )
    _party(db, platform, prov, "North Carrier, LLC", "north carrier")
    _party(db, platform, prov, "North Carrier Inc", "north carrier")
    _party(db, platform, prov, "South Carrier, LLC", "south carrier")
    _party(db, platform, prov, "South Carrier Inc", "south carrier")
    assert resolve_parties(db, batch_size=1)["merged"] == 2
    current = db.execute(
        text("SELECT count(*) FROM canonical.party_v WHERE superseded_at IS NULL")
    ).scalar_one()
    assert current == 2


def test_a_public_company_suffix_is_an_organization():
    assert classify_party("Example Ventures Plc") == ("organization", False)
    assert classify_party("Jane Q Public") == ("person", True)
