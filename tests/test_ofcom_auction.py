"""Ofcom's 700 MHz award and FCC Auction 105 are one view."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pymupdf
from sqlalchemy import text

from regintel.config import load_settings
from regintel.ingest.repair import restore_retired_parses
from regintel.ingest.tabular import _stamp_parser_version, _supersede_record_facts
from regintel.runtime.import_existing import import_existing
from regintel.runtime.onboard import onboard_target
from regintel.validation.report import coverage_by_source, report_run

_ROOT = Path(__file__).resolve().parents[1]
_AWARD_FILES = (
    (
        "700mhz-2021",
        "ofcom/700mhz-2021/notice-reg-121.md",
        "https://www.ofcom.org.uk/siteassets/resources/documents/spectrum/spectrum-management/spectrum-awards/700-mhz-and-3.6-3.8-ghz/notices/notice-reg-121.pdf?v=326352",
        "licence_block",
    ),
    (
        "800mhz-2.6ghz-2013",
        "ofcom/800mhz-2.6ghz-2013/final-results.md",
        "https://www.ofcom.org.uk/siteassets/resources/documents/spectrum/spectrum-information/4g-final-results.pdf?v=334392",
        "licence_block",
    ),
    (
        "mmwave-2025",
        "ofcom/mmwave-2025/regulation-120-results.md",
        "https://www.ofcom.org.uk/siteassets/resources/documents/consultations/category-1-10-weeks/237135-enabling-mmwave-spectrum-for-new-uses/associated-documents/oct-25-updates/regulation-120-results-of-the-mmwave-auction.pdf?v=406750",
        "licence_block",
    ),
    (
        "2.3-3.4ghz-2018",
        "ofcom/2.3-3.4ghz-2018/regulation-111.pdf",
        "https://web.archive.org/web/20180706190941/https://www.ofcom.org.uk/__data/assets/pdf_file/0018/112932/Regulation-111-Final-outcome-of-award.pdf",
        "licence_block",
    ),
    (
        "3g-2000",
        "ofcom/3g-2000/winners.md",
        "https://web.archive.org/web/20070930031550/http://www.ofcom.org.uk/static/archive/spectrumauctions/press/200427.htm",
        "licence_block",
    ),
    (
        "1452-1492mhz-2008",
        "ofcom/1452-1492mhz-2008/licence-309189.md",
        "https://www.ofcom.org.uk/siteassets/resources/documents/consultations/7920-licence-variation-1.4ghz/statement/sa_1452_licence_qualcomm_0309189.pdf?v=334701",
        "licence_block",
    ),
    (
        "700mhz-2021",
        "ofcom/700mhz-2021/assignment-stage-bid-data.csv",
        "https://www.ofcom.org.uk/siteassets/resources/documents/spectrum/spectrum-management/spectrum-awards/700-mhz-and-3.6-3.8-ghz/auction-data/assignment-stage-bid-data.csv?v=191058",
        "assignment_bid",
    ),
)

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
    assert stale == 0
    rewritten = db.execute(
        text(
            """
            SELECT max((locator->>'parser_version')::int)
              FROM raw.source_record
             WHERE record_type = 'licence_block'
               AND natural_key <> '700mhz-2021:Award of the 700 MHz:1:2'
            """
        )
    ).scalar_one()
    assert rewritten == 5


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


def _counts(db) -> tuple[dict[str, int], dict[str, int]]:
    awards = db.execute(
        text("SELECT auction_id, count(*) AS n FROM canonical.spectrum_auction_award GROUP BY auction_id")
    ).all()
    bids = db.execute(
        text(
            """
            SELECT auction_id, count(*) AS n
              FROM canonical.auction_bid_v
             WHERE superseded_at IS NULL
             GROUP BY auction_id
            """
        )
    ).all()
    return (
        {row.auction_id: int(row.n) for row in awards},
        {row.auction_id: int(row.n) for row in bids},
    )


def _stored_version(db, auction: str, record_type: str) -> int | None:
    return db.execute(
        text(
            """
            SELECT max(COALESCE((locator->>'parser_version')::int, 0))
              FROM raw.source_record
             WHERE record_type = :rtype
               AND natural_key LIKE :prefix
            """
        ),
        {"rtype": record_type, "prefix": f"{auction}:%"},
    ).scalar()


def test_reimporting_one_auction_does_not_retire_the_others(db):
    settings = load_settings()
    for auction, _fixture, _url, _record in _AWARD_FILES:
        if _record != "licence_block":
            continue
        loaded = onboard_target(
            db,
            f"ofcom.spectrum_auction:auction={auction}",
            settings=settings,
            confirm_sample_backfill=True,
        )
        assert loaded.status == "completed", loaded.detail
    awards, bids = _counts(db)
    assert awards == {
        "700mhz-2021": 10,
        "800mhz-2.6ghz-2013": 16,
        "mmwave-2025": 6,
        "2.3-3.4ghz-2018": 5,
        "3g-2000": 14,
        "1452-1492mhz-2008": 1,
    }
    assert bids == {"700mhz-2021": 63, "mmwave-2025": 15}
    listed = {row["scope"]: row for row in coverage_by_source(db)["sources"]}
    seven_hundred = listed["ofcom.auction.700mhz-2021"]
    assert seven_hundred["awards"] == 10
    assert seven_hundred["bids"] == 63
    assert seven_hundred["records_loaded"] == 10
    db.execute(
        text(
            """
            UPDATE raw.source_record
               SET locator = COALESCE(locator, '{}'::jsonb) || '{"parser_version": 0}'::jsonb
            """
        )
    )
    seen: set[tuple[str, str]] = set()
    for auction, fixture, url, record in _AWARD_FILES:
        again = import_existing(
            db,
            f"ofcom.spectrum_auction:auction={auction}",
            settings=settings,
            file=str(_ROOT / "samples" / fixture),
            source_url=url,
            obtained_via="browser_download",
        )
        assert again["ok"] is True, again
        assert _counts(db) == (awards, bids)
        assert _stored_version(db, auction, record) == 5
        seen.add((auction, record))
        for other, _fixture, _url, other_record in _AWARD_FILES:
            if (other, other_record) in seen or other_record != record:
                continue
            assert _stored_version(db, other, other_record) == 0
    assert _stored_version(db, "mmwave-2025", "assignment_bid") == 0
    assert _stored_version(db, "mmwave-2025", "principal_bid") == 0


def test_repair_parses_restores_a_wiped_auction_once(db):
    settings = load_settings()
    for auction in ("700mhz-2021", "800mhz-2.6ghz-2013"):
        loaded = onboard_target(
            db,
            f"ofcom.spectrum_auction:auction={auction}",
            settings=settings,
            confirm_sample_backfill=True,
        )
        assert loaded.status == "completed", loaded.detail
    before = _counts(db)
    victims = db.execute(
        text(
            """
            SELECT source_record_id
              FROM raw.source_record
             WHERE natural_key LIKE '800mhz-2.6ghz-2013:%'
               AND record_type = 'licence_block'
            """
        )
    ).scalars().all()
    for record_id in victims:
        _supersede_record_facts(db, int(record_id))
        _stamp_parser_version(db, int(record_id), 4)
    assert _counts(db)[0].get("800mhz-2.6ghz-2013", 0) == 0
    preview = restore_retired_parses(db, dry_run=True)
    assert preview["restored"] == len(victims)
    assert _counts(db)[0].get("800mhz-2.6ghz-2013", 0) == 0
    restored = restore_retired_parses(db)
    assert restored["restored"] == len(victims)
    assert _counts(db) == before
    assert _stored_version(db, "800mhz-2.6ghz-2013", "licence_block") == 0
    assert restore_retired_parses(db)["restored"] == 0


def test_a_spectrum_access_licence_pdf_attaches_to_the_existing_award(db, tmp_path):
    settings = load_settings()
    loaded = onboard_target(
        db,
        "ofcom.spectrum_auction:auction=1452-1492mhz-2008",
        settings=settings,
        confirm_sample_backfill=True,
    )
    assert loaded.status == "completed", loaded.detail
    document = pymupdf.open()
    page = document.new_page()
    licence_text = (_ROOT / "samples" / "ofcom" / "1452-1492mhz-2008" / "licence-309189.layout.txt").read_text(
        encoding="utf-8"
    )
    for index, line in enumerate(line for line in licence_text.splitlines() if line.strip()):
        page.insert_text((72, 72 + index * 14), line[:110])
    path = tmp_path / "sa_1452_licence_qualcomm_0309189.pdf"
    document.save(path)
    document.close()
    url = (
        "https://www.ofcom.org.uk/siteassets/resources/documents/consultations/"
        "7920-licence-variation-1.4ghz/statement/sa_1452_licence_qualcomm_0309189.pdf?v=334701"
    )
    attached = import_existing(
        db,
        "ofcom.spectrum_auction:auction=1452-1492mhz-2008",
        settings=settings,
        file=str(path),
        source_url=url,
        obtained_via="browser_download",
    )
    assert attached["ok"] is True, attached
    assert attached["records"] == 0
    awards, _bids = _counts(db)
    assert awards == {"1452-1492mhz-2008": 1}
    row = db.execute(
        text(
            """
            SELECT attrs->>'price_amount' AS price_amount,
                   attrs->>'licence_number' AS licence_number,
                   attrs->>'source_document_version_id' AS document_version_id
              FROM canonical.authorization_v
             WHERE superseded_at IS NULL
               AND attrs->>'auction_id' = '1452-1492mhz-2008'
            """
        )
    ).one()
    assert Decimal(row.price_amount) == Decimal("8334000")
    assert row.licence_number == "309189"
    assert row.document_version_id
    stored = db.execute(
        text("SELECT count(*) FROM doc.document_version WHERE document_version_id = CAST(:id AS uuid)"),
        {"id": row.document_version_id},
    ).scalar_one()
    assert stored == 1
    cited = db.execute(
        text(
            """
            SELECT DISTINCT fe.fact_table
              FROM evidence.fact_evidence fe
              JOIN evidence.provenance p ON p.provenance_id = fe.provenance_id
              JOIN doc.document_span s ON s.document_span_id = p.document_span_id
             WHERE s.document_version_id = CAST(:id AS uuid)
            """
        ),
        {"id": row.document_version_id},
    ).scalars().all()
    assert set(cited) >= {
        "canonical.authorization_v",
        "canonical.event_v",
        "canonical.spectrum_assignment_v",
    }
    blank = pymupdf.open()
    blank.new_page().insert_text((72, 72), "This page is not an award notice.")
    blank_path = tmp_path / "blank.pdf"
    blank.save(blank_path)
    blank.close()
    rejected = import_existing(
        db,
        "ofcom.spectrum_auction:auction=1452-1492mhz-2008",
        settings=settings,
        file=str(blank_path),
        source_url="https://www.ofcom.org.uk/siteassets/resources/documents/not-an-award.pdf",
        obtained_via="manual",
    )
    assert rejected["ok"] is False
    assert rejected["reason"] == "unsupported_format"
    assert _counts(db)[0] == {"1452-1492mhz-2008": 1}


def test_layout_text_creates_only_the_named_winners(db):
    settings = load_settings()
    notices = (
        (
            "700mhz-2021",
            "ofcom/700mhz-2021/notice-reg-121.layout.txt",
            "https://www.ofcom.org.uk/siteassets/resources/documents/spectrum/spectrum-management/spectrum-awards/700-mhz-and-3.6-3.8-ghz/notices/notice-reg-121.pdf?v=326352",
            {"EE Limited", "Hutchison 3G UK Limited", "Telefónica UK Limited", "Vodafone Limited"},
            10,
        ),
        (
            "800mhz-2.6ghz-2013",
            "ofcom/800mhz-2.6ghz-2013/final-results.layout.txt",
            "https://www.ofcom.org.uk/siteassets/resources/documents/spectrum/spectrum-information/4g-final-results.pdf?v=334392",
            {
                "Everything Everywhere Limited",
                "Hutchison 3G UK Limited",
                "Niche Spectrum Ventures Limited",
                "Telefónica UK Limited",
                "Vodafone Limited",
            },
            16,
        ),
        (
            "mmwave-2025",
            "ofcom/mmwave-2025/regulation-120-results.layout.txt",
            "https://www.ofcom.org.uk/siteassets/resources/documents/consultations/category-1-10-weeks/237135-enabling-mmwave-spectrum-for-new-uses/associated-documents/oct-25-updates/regulation-120-results-of-the-mmwave-auction.pdf?v=406750",
            {
                "British Telecommunications Public Limited Company",
                "Telefonica UK Limited",
                "Vodafone Limited",
            },
            6,
        ),
    )
    for auction, fixture, url, names, blocks in notices:
        loaded = import_existing(
            db,
            f"ofcom.spectrum_auction:auction={auction}",
            settings=settings,
            file=str(_ROOT / "samples" / fixture),
            source_url=url,
            obtained_via="browser_download",
        )
        assert loaded["ok"] is True, loaded
        winners = db.execute(
            text("SELECT DISTINCT winner_name FROM canonical.spectrum_auction_award WHERE auction_id = :auction"),
            {"auction": auction},
        ).scalars().all()
        parties = db.execute(
            text(
                """
                SELECT DISTINCT p.display_name
                  FROM canonical.party_v p
                  JOIN graph.relationship_v holds
                    ON holds.from_entity_id = p.entity_id
                   AND holds.rel_type = 'holds'
                   AND holds.superseded_at IS NULL
                  JOIN canonical.authorization_v a
                    ON a.entity_id = holds.to_entity_id
                   AND a.superseded_at IS NULL
                 WHERE p.superseded_at IS NULL
                   AND a.attrs->>'auction_id' = :auction
                """
            ),
            {"auction": auction},
        ).scalars().all()
        assert set(winners) == names
        assert set(parties) == names
        assert _counts(db)[0][auction] == blocks
