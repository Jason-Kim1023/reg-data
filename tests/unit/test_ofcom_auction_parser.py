"""Ofcom award files: CSV rows, the notice table, and a challenge page."""

from __future__ import annotations

from pathlib import Path

from regintel.connectors.parsers.ofcom_auction import parse
from regintel.fetch.http import access_block

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "samples" / "ofcom" / "700mhz-2021"
CONTEXT = {"auction_id": "700mhz-2021", "granted_on": "2021-04-27"}


def test_principal_and_assignment_counts_match_the_captured_files():
    principal = parse(
        "principal_bid", (FIXTURE / "principal-stage-bid-data.csv").read_text(encoding="utf-8"), CONTEXT
    )
    assignment = parse(
        "assignment_bid", (FIXTURE / "assignment-stage-bid-data.csv").read_text(encoding="utf-8"), CONTEXT
    )
    assert len(principal) == 44
    assert len(assignment) == 19
    closing = {row["bidder"]: row["financial_exposure_gbp"] for row in principal if row["round"] == "11"}
    assert closing == {
        "EE": "452000000",
        "H3G": "280000000",
        "Telefonica": "448000000",
        "Vodafone": "176400000",
    }
    redacted = [row for row in assignment if row["amount"] == "REDACTED"]
    assert len(redacted) == 9


def test_notice_flattens_to_one_row_per_range():
    rows = parse("licence_block", (FIXTURE / "notice-reg-121.md").read_text(encoding="utf-8"), CONTEXT)
    assert len(rows) == 10
    ee = [row for row in rows if row["winner"] == "EE Limited"]
    assert len(ee) == 4
    assert {row["fee_gbp"] for row in ee} == {"475000000"}
    assert "723000000" in {row["freq_low_hz"] for row in ee}


def test_notice_is_four_winners_and_ten_ranges():
    licences = parse("licence", (FIXTURE / "notice-reg-121.md").read_text(encoding="utf-8"), CONTEXT)
    fees = {row["winner"]: row["fee_gbp"] for row in licences}
    assert fees == {
        "EE Limited": "475000000",
        "Hutchison 3G UK Limited": "280000000",
        "Telefónica UK Limited": "448000000",
        "Vodafone Limited": "176400000",
    }
    assert sum(int(row["fee_gbp"]) for row in licences) == 1_379_400_000
    blocks = [block for row in licences for block in row["blocks"]]
    assert len(blocks) == 10
    ee = next(row for row in licences if row["winner"] == "EE Limited")
    assert ee["granted_on"] == "2021-04-27"
    lows = {block["freq_low_hz"] for block in ee["blocks"]}
    assert "723000000" in lows
    assert "3680000000" in lows


def test_pdf_reading_order_keeps_ranges_with_the_bidder_who_paid():
    """The notice text in PDF reading order: the fee sits above later ranges."""
    text = (FIXTURE / "notice-reg-121.txt").read_text(encoding="utf-8")
    licences = parse("licence", text, CONTEXT)
    fees = {row["winner"]: row["fee_gbp"] for row in licences}
    assert fees == {
        "EE Limited": "475000000",
        "Hutchison 3G UK Limited": "280000000",
        "Telefónica UK Limited": "448000000",
        "Vodafone Limited": "176400000",
    }
    assert "Award of the 700 MHz" not in fees
    rows = parse("licence_block", text, CONTEXT)
    assert len(rows) == 10
    by_winner: dict[str, set[str]] = {}
    for row in rows:
        by_winner.setdefault(row["winner"], set()).add(row["label"])
    assert by_winner["EE Limited"] == {
        "723-733 MHz",
        "778-788 MHz",
        "738-758 MHz",
        "3680-3720 MHz",
    }
    assert "3760-3800 MHz" in by_winner["Telefónica UK Limited"]
    assert by_winner["Vodafone Limited"] == {"3720-3760 MHz"}
    assert "738-758 MHz" not in by_winner["Hutchison 3G UK Limited"]


def test_plaintext_notice_uses_the_same_ranges():
    text = """
    EE Limited
    723-733 MHz and 778-788 MHz
    £475,000,000
    Vodafone Limited
    3720-3760 MHz
    £176,400,000
    """
    rows = parse("licence", text, CONTEXT)
    assert [row["winner"] for row in rows] == ["EE Limited", "Vodafone Limited"]
    assert len(rows[0]["blocks"]) == 2
    assert rows[1]["blocks"][0]["freq_low_hz"] == "3720000000"


def test_cloudflare_challenge_is_a_stop_and_a_csv_is_not():
    page = b"<html><title>Just a moment...</title><script src='https://challenges.cloudflare.com/cdn-cgi/challenge'></script>"
    assert access_block(403, {"cf-mitigated": "challenge"}, page) == "captcha"
    assert access_block(403, {}, b"forbidden") == "http_block"
    assert access_block(200, {}, b"Bidder,Band\nEE,700\n") is None
