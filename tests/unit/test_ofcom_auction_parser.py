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
    closing = {row["bidder"]: row["amount"] for row in principal if row["round"] == "11"}
    assert closing == {
        "EE": "452000000",
        "H3G": "280000000",
        "Telefonica": "448000000",
        "Vodafone": "176400000",
    }
    opening = next(row for row in principal if row["round"] == "1" and row["bidder"] == "Telefonica")
    assert opening["amount"] == "0"
    assert opening["redacted"] == "false"
    assert "REDACTED" in opening["source_columns"]
    redacted = [row for row in assignment if row["redacted"] == "true"]
    assert len(redacted) == 9
    assert {row["amount"] for row in redacted} == {""}
    zeros = [row for row in assignment if row["amount"] == "0"]
    assert zeros
    assert {row["redacted"] for row in zeros} == {"false"}


def test_each_award_case_names_its_results_file():
    from regintel.connectors.spec_loader import find_spec

    four_g = find_spec("ofcom.spectrum_auction:auction=800mhz-2.6ghz-2013")
    assert four_g["fetch"]["files"][0]["url"].endswith("4g-final-results.pdf?v=334392")
    assert four_g["_params"]["granted_on"] == "2013-03-01"
    try:
        find_spec("ofcom.spectrum_auction:auction=not-an-award")
    except KeyError as exc:
        assert "not-an-award" in str(exc)
    else:
        raise AssertionError("unknown auction id")


def test_two_result_files_load_as_one_table():
    from regintel.config import load_settings
    from regintel.connectors.spec_loader import find_spec
    from regintel.ingest.tabular import load_table

    spec = find_spec("ofcom.spectrum_auction:auction=700mhz-2021")
    spec["fetch"]["files"] = [
        spec["fetch"]["files"][0],
        {
            "role": "full",
            "url": "https://example.test/second.pdf",
            "fixture": "ofcom/mmwave-2025/regulation-120-results.md",
            "record": "licence_block",
        },
    ]
    loaded = load_table(spec, load_settings())
    assert loaded["ok"] is True, loaded
    assert loaded["reported"] == 16
    assert [part["end"] - part["start"] for part in loaded["parts"]] == [10, 6]
    assert loaded["parts"][1]["url"] == "https://example.test/second.pdf"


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


def test_ghz_and_to_are_ranges():
    text = """
    | British Telecommunications Public Limited Company | 26.7-27.5 GHz 41.5-42.5 GHz | £13,000,000 |
    | Telefonica UK Limited | 25.1 to 25.9 GHz | £13,000,000 |
    """
    rows = parse("licence_block", text, {"auction_id": "mmwave-2025", "granted_on": "2025-10-24"})
    assert len(rows) == 3
    bt = [row for row in rows if row["winner"].startswith("British Telecommunications")]
    assert bt[0]["freq_low_hz"] == "26700000000"
    assert bt[0]["freq_high_hz"] == "27500000000"
    assert bt[0]["fee_gbp"] == "13000000"
    assert rows[-1]["freq_low_hz"] == "25100000000"


def test_the_last_fee_on_a_winner_is_the_licence_fee():
    text = """
    Vodafone Limited
    801 to 811 MHz
    £790,761,000
    £802,860,143
    """
    rows = parse("licence", text, {"auction_id": "800mhz-2.6ghz-2013", "granted_on": "2013-03-01"})
    assert rows[0]["fee_gbp"] == "802860143"
    assert rows[0]["blocks"][0]["freq_low_hz"] == "801000000"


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


def test_mmwave_bid_fixtures_keep_redacted_eligibility_off_the_amount():
    mmwave = ROOT / "samples" / "ofcom" / "mmwave-2025"
    context = {"auction_id": "mmwave-2025", "granted_on": "2025-10-24"}
    principal = parse("principal_bid", (mmwave / "principal-stage-bids.md").read_text(encoding="utf-8"), context)
    assignment = parse("assignment_bid", (mmwave / "assignment-stage-bids.md").read_text(encoding="utf-8"), context)
    notice = parse("bidding_notice", (mmwave / "bidding-data-notice.md").read_text(encoding="utf-8"), context)
    assert len(principal) == 6
    assert len(assignment) == 9
    assert notice == []
    opening = next(row for row in principal if row["round"] == "1" and row["bidder"] == "BT")
    assert opening["amount"] == "16000000"
    assert opening["redacted"] == "false"
    assert "Redacted" in opening["source_columns"]
    closing = [row for row in principal if row["round"] == "2"]
    assert {row["amount"] for row in closing} == {"13000000"}
    bt = next(row for row in assignment if row["bidder"] == "BT" and row["band_or_lot"] == "41.5-42.5")
    assert bt["amount"] == "5000"
    assert any(row["amount"] == "0" and row["redacted"] == "false" for row in assignment)


def test_a_split_principal_sheet_uses_the_end_of_round_commitment():
    text = """
| Round Bidder | Eligibility | 26L requested change in demand |
| --- | --- | --- |
| 1 BT | Redacted | 3 |
| 1 Telefonica | Redacted | 4 |

| Total target commitment | 26L bid result |
| --- | --- |
| 16000000 | Fully Applied |
| 13000000 | Fully Applied |

| Total end of round commitment |
| --- |
| 16000000 |
| 13000000 |
"""
    rows = parse("principal_bid", text, {"auction_id": "mmwave-2025"})
    assert [(row["round"], row["bidder"], row["amount"], row["redacted"]) for row in rows] == [
        ("1", "BT", "16000000", "false"),
        ("1", "Telefonica", "13000000", "false"),
    ]


def test_2018_pdf_keeps_a_separate_fee_on_each_range():
    from regintel.config import load_settings
    from regintel.connectors.spec_loader import find_spec
    from regintel.ingest.tabular import load_table

    spec = find_spec("ofcom.spectrum_auction:auction=2.3-3.4ghz-2018")
    loaded = load_table(spec, load_settings())
    assert loaded["ok"], loaded
    rows = loaded["rows"]
    fees = {(row["winner"], row["label"]): row["fee_gbp"] for row in rows}
    assert fees == {
        ("EE Limited", "3540-3580 MHz"): "303594000",
        ("Hutchison 3G UK Limited", "3460-3480 MHz"): "164429000",
        ("Telefónica UK Limited", "2350-2390 MHz"): "205896000",
        ("Telefónica UK Limited", "3500-3540 MHz"): "317720000",
        ("Vodafone Limited", "3410-3460 MHz"): "378240000",
    }
    assert sum(int(row["fee_gbp"]) for row in rows) == 1_369_879_000
    assert len({row["licence_key"] for row in rows}) == 5
    assert spec["fetch"]["files"][0]["archived_copy"] is True


def test_3g_fixture_matches_the_press_release_and_the_statutory_schedule():
    import re
    from xml.etree import ElementTree

    folder = ROOT / "samples" / "ofcom" / "3g-2000"
    html = (folder / "press-200427.htm").read_text(encoding="windows-1252")
    names = re.findall(r"<font face=\"Times New Roman\">([^£<][^<]*)</font>", html)
    fees = re.findall(r"£([0-9,]+)", html)
    winners = [name.strip() for name in names if "Limited" in name and "\n" not in name]
    assert list(zip(winners, fees, strict=True)) == [
        ("TIW UMTS (UK) Limited", "4,384,700,000"),
        ("Vodafone Limited", "5,964,000,000"),
        ("BT (3G) Limited", "4,030,100,000"),
        ("One2One Personal Communications Limited", "4,003,600,000"),
        ("Orange 3G Limited", "4,095,000,000"),
    ]
    root = ElementTree.fromstring((folder / "si-1999-3162.xml").read_text(encoding="utf-8"))
    cells = ["".join(node.itertext()).strip() for node in root.iter() if node.tag.endswith("td")]
    letters = [cell for cell in cells if cell.startswith("Licence ")]
    ranges = [cell for cell in cells if "–" in cell]
    assert letters == ["Licence A", "Licence B", "Licence C", "Licence D", "Licence E"]
    by_letter = {
        "Licence A": ranges[0:3],
        "Licence B": ranges[3:5],
        "Licence C": ranges[5:8],
        "Licence D": ranges[8:11],
        "Licence E": ranges[11:14],
    }
    assert by_letter["Licence B"] == ["1944.9–1959.7", "2134.9–2149.7"]
    rows = parse(
        "licence_block",
        (folder / "winners.md").read_text(encoding="utf-8"),
        {"auction_id": "3g-2000", "granted_on": "2000-04-27"},
    )
    assert len(rows) == 14
    expected_fees = {
        "TIW UMTS (UK) Limited": "4384700000",
        "Vodafone Limited": "5964000000",
        "BT (3G) Limited": "4030100000",
        "One2One Personal Communications Limited": "4003600000",
        "Orange 3G Limited": "4095000000",
    }
    assert {row["winner"]: row["fee_gbp"] for row in rows} == expected_fees
    vodafone = {row["label"] for row in rows if row["winner"] == "Vodafone Limited"}
    assert vodafone == {"1944.9-1959.7 MHz", "2134.9-2149.7 MHz"}


def test_l_band_licence_text_is_one_fee_and_one_range():
    text = (ROOT / "samples" / "ofcom" / "1452-1492mhz-2008" / "licence-309189.md").read_text(encoding="utf-8")
    rows = parse("licence_block", text, {"auction_id": "1452-1492mhz-2008", "granted_on": "2008-05-16"})
    assert len(rows) == 1
    assert rows[0]["winner"] == "Qualcomm UK Spectrum Limited"
    assert rows[0]["fee_gbp"] == "8334000"
    assert rows[0]["freq_low_hz"] == "1452000000"
    assert rows[0]["freq_high_hz"] == "1492000000"


def test_pdftotext_layout_keeps_only_the_named_winners():
    notices = (
        (
            "700mhz-2021/notice-reg-121.layout.txt",
            "700mhz-2021",
            {
                "EE Limited": 475_000_000,
                "Hutchison 3G UK Limited": 280_000_000,
                "Telefónica UK Limited": 448_000_000,
                "Vodafone Limited": 176_400_000,
            },
            10,
            1_379_400_000,
        ),
        (
            "800mhz-2.6ghz-2013/final-results.layout.txt",
            "800mhz-2.6ghz-2013",
            {
                "Everything Everywhere Limited": 588_876_000,
                "Hutchison 3G UK Limited": 225_000_000,
                "Niche Spectrum Ventures Limited": 201_537_179,
                "Telefónica UK Limited": 550_000_000,
                "Vodafone Limited": 802_860_143,
            },
            16,
            2_368_273_322,
        ),
        (
            "mmwave-2025/regulation-120-results.layout.txt",
            "mmwave-2025",
            {
                "British Telecommunications Public Limited Company": 13_000_000,
                "Telefonica UK Limited": 13_000_000,
                "Vodafone Limited": 13_000_000,
            },
            6,
            39_000_000,
        ),
    )
    for rel, auction, expected, rows_n, total in notices:
        rows = parse("licence_block", (ROOT / "samples" / "ofcom" / rel).read_text(encoding="utf-8"), {"auction_id": auction})
        fees = {row["winner"]: int(row["fee_gbp"]) for row in rows}
        assert set(fees) == set(expected)
        assert fees == expected
        assert len(rows) == rows_n
        assert sum(fees.values()) == total


def _plain_from_layout(text: str) -> str:
    """A pdftotext-without-layout shape of a layout fixture: header labels on their own lines."""
    from regintel.connectors.parsers.ofcom_auction import _table_header_line

    preamble = (
        "Regulation 111 provides that Ofcom shall publish the names of the winning bidders.\n"
        "were granted, and, in relation to each of them:\n"
        "This information is set out below:\n"
    )
    body = [
        line.strip()
        for line in text.splitlines()
        if line.strip() and not _table_header_line(line)
    ]
    return preamble + "Licensee\n\nFrequencies\n\nLicence fee paid\n\n" + "\n".join(body) + "\n"


def test_plain_text_extracts_keep_the_same_winners_as_layout():
    pairs = (
        ("700mhz-2021/notice-reg-121.layout.txt", "700mhz-2021"),
        ("800mhz-2.6ghz-2013/final-results.layout.txt", "800mhz-2.6ghz-2013"),
        ("mmwave-2025/regulation-120-results.layout.txt", "mmwave-2025"),
    )
    for rel, auction in pairs:
        layout = (ROOT / "samples" / "ofcom" / rel).read_text(encoding="utf-8")
        laid = parse("licence_block", layout, {"auction_id": auction})
        plain = parse("licence_block", _plain_from_layout(layout), {"auction_id": auction})
        assert [(row["winner"], row["freq_low_hz"], row["fee_gbp"]) for row in plain] == [
            (row["winner"], row["freq_low_hz"], row["fee_gbp"]) for row in laid
        ]


def test_mmwave_plain_text_is_three_companies_and_six_blocks():
    text = (ROOT / "samples" / "ofcom" / "mmwave-2025" / "regulation-120-results.plain.txt").read_text(
        encoding="utf-8"
    )
    rows = parse("licence_block", text, {"auction_id": "mmwave-2025"})
    fees = {row["winner"]: int(row["fee_gbp"]) for row in rows}
    assert fees == {
        "British Telecommunications Public Limited Company": 13_000_000,
        "Telefonica UK Limited": 13_000_000,
        "Vodafone Limited": 13_000_000,
    }
    assert len(rows) == 6
    assert sum(fees.values()) == 39_000_000


def test_a_sentence_glued_onto_a_winner_is_a_parse_error():
    from regintel.ingest.tabular import table_from_bytes

    text = """
    Licensee

    Frequencies

    This information is set out below British Telecommunications Public Limited Company 26.7-27.5 GHz
    £13,000,000
    """
    parsed = table_from_bytes(
        text.encode(),
        {"fetch": {"parse": {"parser": "ofcom_auction"}}},
        file_entry={"record": "licence_block"},
    )
    assert parsed["ok"] is False
    assert parsed["reason"] == "parse_error"
    assert "company name" in parsed["detail"]


def test_a_real_spectrum_access_licence_names_qualcomm_and_the_fee():
    from regintel.connectors.parsers.ofcom_auction import spectrum_access_licence

    text = (ROOT / "samples" / "ofcom" / "1452-1492mhz-2008" / "licence-309189.layout.txt").read_text(encoding="utf-8")
    found = spectrum_access_licence(text)
    assert found is not None
    assert found["licence_number"] == "309189"
    assert found["licensee"] == "Qualcomm UK Spectrum Limited"
    assert found["granted_on"] == "2008-05-16"
    assert found["freq_low_hz"] == "1452000000"
    assert found["freq_high_hz"] == "1492000000"
    assert found["fee_gbp"] == "8334000"
    assert parse("licence_block", text, {"auction_id": "1452-1492mhz-2008"}) == []


def test_a_spectrum_access_licence_is_not_an_award_table():
    from regintel.connectors.parsers.ofcom_auction import spectrum_access_licence

    text = """
    SPECTRUM ACCESS LICENCE
    Licence number 309189
    Licensee: Qualcomm UK Spectrum Limited
    16 May 2008
    1452-1492 MHz
    """
    found = spectrum_access_licence(text)
    assert found is not None
    assert found["licence_number"] == "309189"
    assert found["licensee"] == "Qualcomm UK Spectrum Limited"
    assert found["freq_low_hz"] == "1452000000"
    assert parse("licence_block", text, {"auction_id": "1452-1492mhz-2008"}) == []


def test_a_wrapped_2013_name_keeps_the_licence_fee_not_the_zero_additional_price():
    text = (ROOT / "samples" / "ofcom" / "800mhz-2.6ghz-2013" / "final-results.md").read_text(encoding="utf-8")
    rows = parse("licence_block", text, {"auction_id": "800mhz-2.6ghz-2013", "granted_on": "2013-03-01"})
    assert len(rows) == 16
    fees = {row["winner"]: int(row["fee_gbp"]) for row in rows}
    assert fees == {
        "Everything Everywhere Limited": 588_876_000,
        "Hutchison 3G UK Limited": 225_000_000,
        "Niche Spectrum Ventures Limited": 201_537_179,
        "Telefónica UK Limited": 550_000_000,
        "Vodafone Limited": 802_860_143,
    }
    assert sum(fees.values()) == 2_368_273_322


def test_a_wrapped_mmwave_name_is_the_full_company():
    text = (ROOT / "samples" / "ofcom" / "mmwave-2025" / "regulation-120-results.md").read_text(encoding="utf-8")
    rows = parse("licence_block", text, {"auction_id": "mmwave-2025", "granted_on": "2025-10-24"})
    assert len(rows) == 6
    fees = {row["winner"]: int(row["fee_gbp"]) for row in rows}
    assert fees == {
        "British Telecommunications Public Limited Company": 13_000_000,
        "Telefonica UK Limited": 13_000_000,
        "Vodafone Limited": 13_000_000,
    }
    assert sum(fees.values()) == 39_000_000


def test_a_split_commitment_header_prefers_the_total_column():
    from regintel.ingest.tabular import _pdf_cell

    assert _pdf_cell("end of round commitmen t") == "end of round commitment"
    text = """
| Round | Bidder | 26L end of round commitmen t | Total end of round commitmen t |
| --- | --- | --- | --- |
| 1 | BT | 100 | 16000000 |
| 1 | Telefonica | 100 | 13000000 |
| 1 | Vodafone | 100 | 13000000 |
| 2 | BT | 100 | 13000000 |
| 2 | Telefonica | 100 | 13000000 |
| 2 | Vodafone | 100 | 13000000 |
"""
    rows = parse("principal_bid", text, {"auction_id": "mmwave-2025"})
    assert len(rows) == 6
    opening = next(row for row in rows if row["round"] == "1" and row["bidder"] == "BT")
    assert opening["amount"] == "16000000"
    assert {row["amount"] for row in rows if row["round"] == "2"} == {"13000000"}


def test_cloudflare_challenge_is_a_stop_and_a_csv_is_not():
    page = b"<html><title>Just a moment...</title><script src='https://challenges.cloudflare.com/cdn-cgi/challenge'></script>"
    assert access_block(403, {"cf-mitigated": "challenge"}, page) == "captcha"
    assert access_block(403, {}, b"forbidden") == "http_block"
    assert access_block(200, {}, b"Bidder,Band\nEE,700\n") is None
