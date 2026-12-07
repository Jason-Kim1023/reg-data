"""Ofcom's 700 MHz award and FCC Auction 105 are one view."""

from __future__ import annotations

from decimal import Decimal

from sqlalchemy import text

from regintel.config import load_settings
from regintel.runtime.onboard import onboard_target
from regintel.validation.report import report_run

_OFCOM = "ofcom.spectrum_auction:auction=700mhz-2021"
_AUCTION_105 = "fcc.auction:auction=105,closed_on=2020-08-25,docket=19-244,band=3550-3650MHz"


def test_ofcom_award_is_one_query_with_auction_105(db):
    settings = load_settings()
    ofcom = onboard_target(db, _OFCOM, settings=settings, confirm_sample_backfill=True)
    assert ofcom.status == "completed", ofcom.detail
    assert ofcom.detail["records"] == 10
    assert ofcom.detail["reported"] == 10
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
    assert sum(row.price_for_total or 0 for row in fcc) == sum(row.price_amount for row in fcc)

    ofcom_rows = [row for row in rows if row.auction_id == "700mhz-2021"]
    assert sum(row.price_amount for row in ofcom_rows) > sum(row.price_for_total or 0 for row in ofcom_rows)
    assert sum(row.price_for_total or 0 for row in ofcom_rows) == Decimal("1379400000")
