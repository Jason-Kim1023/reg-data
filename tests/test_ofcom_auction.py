"""Ofcom's 700 MHz award and FCC Auction 105 are one view."""

from __future__ import annotations

from decimal import Decimal

from sqlalchemy import text

from regintel.config import load_settings
from regintel.runtime.onboard import onboard_target
from regintel.validation.report import report_run

_OFCOM = "ofcom.spectrum_auction:auction=700mhz-2021"
_AUCTION_105 = "fcc.auction:auction=105,closed_on=2020-08-25,docket=19-244,band=3550-3650MHz"


def test_a_new_parser_version_rewrites_a_stale_price(db):
    """The same file sha is not a skip when locator.parser_version is older."""
    from pathlib import Path

    from regintel.runtime.import_existing import import_existing

    settings = load_settings()
    notice = Path(__file__).resolve().parents[1] / "samples" / "ofcom" / "700mhz-2021" / "notice-reg-121.md"
    url = "https://www.ofcom.org.uk/siteassets/resources/documents/notice-reg-121.pdf"
    first = import_existing(
        db, _OFCOM, settings=settings, file=str(notice), source_url=url, obtained_via="browser_download"
    )
    assert first["ok"] is True, first
    assert first["records"] == 10
    db.execute(
        text(
            """
            UPDATE canonical.authorization_v
               SET attrs = attrs || '{"price_amount": "1"}'::jsonb
             WHERE superseded_at IS NULL
               AND attrs->>'price_amount' = '475000000'
            """
        )
    )
    db.execute(
        text(
            """
            UPDATE raw.source_record
               SET locator = COALESCE(locator, '{}'::jsonb) || '{"parser_version": 0}'::jsonb
             WHERE record_type = 'licence_block'
            """
        )
    )
    db.execute(
        text(
            """
            INSERT INTO raw.source_record (
                source_id, ingest_run_id, raw_sha256, locator, record_type, natural_key, record_sha256
            )
            SELECT source_id, ingest_run_id, raw_sha256,
                   '{"parser_version": 0}'::jsonb, record_type,
                   '700mhz-2021:Award of the 700 MHz:1:2', 'stale-title-row'
              FROM raw.source_record
             WHERE record_type = 'licence_block'
             LIMIT 1
            """
        )
    )
    second = import_existing(
        db, _OFCOM, settings=settings, file=str(notice), source_url=url, obtained_via="browser_download"
    )
    assert second["ok"] is True, second
    assert second["skipped"] == 0
    prices = set(
        db.execute(
            text(
                """
                SELECT attrs->>'price_amount'
                  FROM canonical.authorization_v
                 WHERE superseded_at IS NULL
                """
            )
        ).scalars().all()
    )
    assert "1" not in prices
    assert "475000000" in prices
    stale = db.execute(
        text(
            """
            SELECT (locator->>'parser_version')::int
              FROM raw.source_record
             WHERE natural_key = '700mhz-2021:Award of the 700 MHz:1:2'
            """
        )
    ).scalar_one()
    assert stale == 2


def test_ofcom_award_is_one_query_with_auction_105(db):
    settings = load_settings()
    ofcom = onboard_target(db, _OFCOM, settings=settings, confirm_sample_backfill=True)
    assert ofcom.status == "completed", ofcom.detail
    assert ofcom.detail["records"] == 73
    assert ofcom.detail["reported"] == 73
    done = report_run(db, ofcom.run_id)
    assert done["ok"] is True, done["items"]

    authority = db.execute(
        text(
            """
            SELECT a.short_name, a.jurisdiction_code, j.data_protection_regime
              FROM registry.source s
              JOIN registry.authority a ON a.authority_id = s.authority_id
              JOIN registry.jurisdiction j ON j.jurisdiction_code = a.jurisdiction_code
             WHERE s.source_key = 'ofcom.spectrum_auction'
            """
        )
    ).one()
    assert authority.short_name == "Ofcom"
    assert authority.jurisdiction_code == "GB"
    assert authority.data_protection_regime == "gdpr_like"

    auction = onboard_target(db, _AUCTION_105, settings=settings, confirm_sample_backfill=True)
    assert auction.status == "completed", auction.detail

    rows = db.execute(
        text(
            """
            SELECT jurisdiction_code, auction_id, winner_name, price_amount, price_for_total,
                   price_currency, price_scope, gross_license_price, net_license_price, freq_low_hz
              FROM canonical.spectrum_auction_award
            """
        )
    ).all()
    assert {row.auction_id for row in rows} == {"700mhz-2021", "105"}
    assert {row.jurisdiction_code for row in rows} == {"GB", "US"}

    ee = [row for row in rows if row.winner_name == "EE Limited"]
    assert len(ee) == 4
    assert {row.price_amount for row in ee} == {Decimal("475000000")}
    assert {row.price_currency for row in ee} == {"GBP"}
    assert {row.price_scope for row in ee} == {"bidder"}
    assert sum(row.price_for_total or 0 for row in ee) == Decimal("475000000")
    assert 723_000_000 in {int(row.freq_low_hz) for row in ee}

    fcc = [row for row in rows if row.auction_id == "105"]
    assert len(fcc) == 3
    assert {row.price_amount for row in fcc} == {Decimal("11000"), Decimal("14450")}
    assert {row.net_license_price for row in fcc} == {"11000", "14450"}
    assert {row.freq_low_hz for row in fcc} == {None}

    for target, blocks in (
        ("ofcom.spectrum_auction:auction=800mhz-2.6ghz-2013", 16),
        ("ofcom.spectrum_auction:auction=mmwave-2025", 21),
    ):
        loaded = onboard_target(db, target, settings=settings, confirm_sample_backfill=True)
        assert loaded.status == "completed", loaded.detail
        assert loaded.detail["records"] == blocks
    again = db.execute(
        text(
            """
            SELECT auction_id, winner_name, price_amount, freq_low_hz
              FROM canonical.spectrum_auction_award
             WHERE auction_id IN ('800mhz-2.6ghz-2013', 'mmwave-2025')
            """
        )
    ).all()
    assert sum(1 for row in again if row.auction_id == "800mhz-2.6ghz-2013") == 16
    assert sum(1 for row in again if row.auction_id == "mmwave-2025") == 6
    ee = [row for row in again if row.winner_name == "Everything Everywhere Limited"]
    assert len(ee) == 4
    assert {row.price_amount for row in ee} == {Decimal("588876000")}
    assert 796_000_000 in {int(row.freq_low_hz) for row in ee}
    bt = [row for row in again if row.winner_name.startswith("British Telecommunications")]
    assert len(bt) == 2
    assert {row.price_amount for row in bt} == {Decimal("13000000")}
    assert {int(row.freq_low_hz) for row in bt} == {26_700_000_000, 41_500_000_000}
    assert sum(row.price_for_total or 0 for row in fcc) == sum(row.price_amount for row in fcc)

    ofcom_rows = [row for row in rows if row.auction_id == "700mhz-2021"]
    assert sum(row.price_amount for row in ofcom_rows) > sum(row.price_for_total or 0 for row in ofcom_rows)
    assert sum(row.price_for_total or 0 for row in ofcom_rows) == Decimal("1379400000")

    bids = db.execute(
        text(
            """
            SELECT auction_id, stage, bidder_name, round, amount, redacted
              FROM canonical.auction_bid_v
             WHERE superseded_at IS NULL
            """
        )
    ).all()
    principal = [row for row in bids if row.auction_id == "700mhz-2021" and row.stage == "principal"]
    assignment = [row for row in bids if row.auction_id == "700mhz-2021" and row.stage == "assignment"]
    assert len(principal) == 44
    assert len(assignment) == 19
    assert sum(1 for row in assignment if row.redacted and row.amount is None) == 9
    assert any(row.amount == 0 and row.redacted is False for row in assignment)
    assert {row.bidder_name for row in principal} == {
        "EE Limited",
        "Hutchison 3G UK Limited",
        "Telefónica UK Limited",
        "Vodafone Limited",
    }
    same_party = db.execute(
        text(
            """
            SELECT count(DISTINCT p.entity_id)
              FROM canonical.party_v p
              JOIN canonical.identifier i
                ON i.entity_id = p.entity_id
               AND i.scheme = 'ofcom.licensee_name'
               AND i.value = 'EE Limited'
               AND i.superseded_at IS NULL
             WHERE p.superseded_at IS NULL
            """
        )
    ).scalar_one()
    assert same_party == 1
    events = db.execute(
        text(
            """
            SELECT count(*)
              FROM canonical.event_v
             WHERE superseded_at IS NULL
               AND event_kind = 'spectrum_auction'
               AND attrs->>'auction_id' = '700mhz-2021'
            """
        )
    ).scalar_one()
    assert events == 1
    mm_bids = [row for row in bids if row.auction_id == "mmwave-2025"]
    assert sum(1 for row in mm_bids if row.stage == "principal") == 6
    assert sum(1 for row in mm_bids if row.stage == "assignment") == 9
    assert {row.bidder_name for row in mm_bids} == {
        "British Telecommunications Public Limited Company",
        "Telefonica UK Limited",
        "Vodafone Limited",
    }


def test_archived_awards_keep_the_published_fees(db):
    settings = load_settings()
    for target, blocks in (
        ("ofcom.spectrum_auction:auction=2.3-3.4ghz-2018", 5),
        ("ofcom.spectrum_auction:auction=3g-2000", 14),
        ("ofcom.spectrum_auction:auction=1452-1492mhz-2008", 1),
    ):
        loaded = onboard_target(db, target, settings=settings, confirm_sample_backfill=True)
        assert loaded.status == "completed", loaded.detail
        assert loaded.detail["records"] == blocks
    rows = db.execute(
        text(
            """
            SELECT auction_id, winner_name, price_amount, price_for_total, price_scope
              FROM canonical.spectrum_auction_award
             WHERE auction_id IN ('2.3-3.4ghz-2018', '3g-2000', '1452-1492mhz-2008')
            """
        )
    ).all()
    twenty_eighteen = [row for row in rows if row.auction_id == "2.3-3.4ghz-2018"]
    telefonica = [row for row in twenty_eighteen if row.winner_name == "Telefónica UK Limited"]
    assert {row.price_amount for row in telefonica} == {Decimal("205896000"), Decimal("317720000")}
    assert {row.price_scope for row in twenty_eighteen} == {None}
    assert sum(row.price_for_total or 0 for row in twenty_eighteen) == Decimal("1369879000")
    third_generation = [row for row in rows if row.auction_id == "3g-2000"]
    assert len(third_generation) == 14
    assert {row.price_scope for row in third_generation} == {"bidder"}
    assert sum(row.price_for_total or 0 for row in third_generation) == Decimal("22477400000")
    l_band = [row for row in rows if row.auction_id == "1452-1492mhz-2008"]
    assert l_band[0].winner_name == "Qualcomm UK Spectrum Limited"
    assert l_band[0].price_for_total == Decimal("8334000")
    flags = db.execute(
        text(
            """
            SELECT r.natural_key, p.capture->>'archived_copy' AS archived_copy
              FROM evidence.provenance p
              JOIN raw.source_record r ON r.source_record_id = p.source_record_id
             WHERE r.natural_key LIKE '2.3-3.4ghz-2018:%'
                OR r.natural_key LIKE '3g-2000:%'
                OR r.natural_key LIKE '1452-1492mhz-2008:%'
            """
        )
    ).all()
    archived = {row.natural_key: row.archived_copy for row in flags}
    assert all(value == "true" for key, value in archived.items() if key.startswith("2.3-3.4ghz-2018:"))
    assert all(value == "true" for key, value in archived.items() if key.startswith("3g-2000:"))
    assert all(value is None for key, value in archived.items() if key.startswith("1452-1492mhz-2008:"))
