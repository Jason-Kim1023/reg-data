"""Auction 105 onboards from its spec. The fixture is a trimmed public results file."""

from __future__ import annotations

from datetime import UTC

from sqlalchemy import text

from regintel.config import load_settings
from regintel.connectors.spec_check import probe_target, validate_target
from regintel.runtime.onboard import onboard_target

_TARGET = (
    "fcc.auction:auction=105,closed_on=2020-08-25,docket=19-244,"
    "band=3550-3650MHz,service=priority_access"
)


def test_auction_spec_validates_and_the_fixture_probe_counts_rows():
    checked = validate_target(_TARGET)
    assert checked["ok"] is True
    assert checked["scope"] == "auction.105"
    assert validate_target("fcc.auction:auction=105")["scope"] == "auction.105"
    probed = probe_target(_TARGET, load_settings())
    assert probed["ok"] is True
    assert probed["live"] is False
    assert probed["reported_total"] == 3
    assert "license" in probed["field_names"]
    assert "frn" in probed["field_names"]


def test_auction_105_onboards_through_the_generic_path(db):
    result = onboard_target(db, _TARGET, settings=load_settings(), confirm_sample_backfill=True)
    assert result.status == "completed", result.detail
    assert result.detail["records"] == 3
    assert result.detail["reported"] == 3
    names = db.execute(
        text("SELECT display_name FROM canonical.party_v WHERE superseded_at IS NULL ORDER BY display_name")
    ).scalars().all()
    assert names == ["AirFi, Inc.", "Alabama Power Company"]
    assert db.execute(text("SELECT title FROM canonical.proceeding_v")).scalar_one() == "Auction 105"
    band = db.execute(text("SELECT attrs->>'band' FROM canonical.proceeding_v")).scalar_one()
    assert band == "3550-3650MHz"
    prices = db.execute(
        text(
            """
            SELECT attrs->>'gross_license_price'
              FROM canonical.authorization_v
             WHERE superseded_at IS NULL
             ORDER BY attrs->>'gross_license_price'
            """
        )
    ).scalars().all()
    assert prices == ["11000", "17000", "17000"]
    currencies = db.execute(
        text(
            """
            SELECT attrs->>'price_currency'
              FROM canonical.authorization_v
             WHERE superseded_at IS NULL
            """
        )
    ).scalars().all()
    assert currencies == ["USD", "USD", "USD"]
    events = db.execute(
        text("SELECT count(*) FROM canonical.event_v WHERE superseded_at IS NULL")
    ).scalar_one()
    assert events == 1
    db.execute(
        text(
            """
            UPDATE raw.source_record
               SET locator = locator || '{"parser_version": -1}'::jsonb
            """
        )
    )
    again = onboard_target(db, _TARGET, settings=load_settings(), confirm_sample_backfill=True)
    assert again.status == "completed", again.detail
    events = db.execute(
        text("SELECT count(DISTINCT entity_id) FROM canonical.event_v WHERE superseded_at IS NULL")
    ).scalar_one()
    assert events == 1
    awards = db.execute(text("SELECT count(*) FROM canonical.spectrum_auction_award")).scalar_one()
    assert awards == 3
    db.execute(
        text(
            """
            UPDATE canonical.authorization_v
               SET attrs = attrs - 'price_currency'
             WHERE superseded_at IS NULL
            """
        )
    )
    db.commit()
    from regintel.cli.main import main

    assert main(["backfill", "currency", "--scope", "fcc.auction:auction=105"]) == 0
    restored = db.execute(
        text(
            """
            SELECT count(*) FROM canonical.authorization_v
             WHERE superseded_at IS NULL AND attrs->>'price_currency' = 'USD'
            """
        )
    ).scalar_one()
    assert restored == 3
    assert db.execute(text("SELECT count(*) FROM graph.relationship_v WHERE rel_type = 'holds'")).scalar_one() == 3
    assert db.execute(text("SELECT count(*) FROM canonical.spectrum_assignment_v")).scalar_one() == 3
    frns = db.execute(
        text("SELECT value FROM canonical.identifier WHERE scheme = 'fcc.frn' ORDER BY value")
    ).scalars().all()
    assert frns == ["0001756469", "0025568932"]
    occurred = db.execute(
        text("SELECT occurred_at FROM canonical.event_v WHERE superseded_at IS NULL")
    ).scalar_one()
    assert occurred.astimezone(UTC).date().isoformat() == "2020-08-25"
    service = db.execute(text("SELECT service FROM canonical.authorization_v")).scalars().all()
    assert service == ["priority_access", "priority_access", "priority_access"]
