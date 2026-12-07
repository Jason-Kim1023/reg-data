"""Ofcom award notices that are not one pipe-delimited table.

A results notice is a table of winner, frequencies, and fee. One cell can
hold several ranges. Each range becomes one spectrum block. The fee is the
winner's total, not a price per block. When a notice also prints a base
price, the last amount is the licence fee. GHz and the word "to" are ranges.
Bid and round files are parsed only when the spec names that record. They
are not loaded as licence grants.
"""

from __future__ import annotations

import csv
import io
import re
from typing import Any

_RANGE = re.compile(
    r"(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s*(?:[-–]|to)\s*"
    r"(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s*(GHz|MHz)",
    re.IGNORECASE,
)
_FEE = re.compile(r"£\s*([0-9][0-9,]*)")
_LONG_DATE = re.compile(
    r"(\d{1,2})\s+(January|February|March|April|May|June|July|August|September|October|November|December)\s+(20\d{2})",
    re.IGNORECASE,
)
_HEADER = re.compile(
    r"winning bidder|licence fee|frequencies|regulation|notification|ofcom website|"
    r"award of|notice under|spectrum band|wireless telegraphy|this is a notification",
    re.IGNORECASE,
)
_MONTHS = {
    "january": 1,
    "february": 2,
    "march": 3,
    "april": 4,
    "may": 5,
    "june": 6,
    "july": 7,
    "august": 8,
    "september": 9,
    "october": 10,
    "november": 11,
    "december": 12,
}


def parse(record: str, text: str, context: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Return normalized rows for one Ofcom file. `context` carries the auction id."""
    ctx = context or {}
    auction_id = str(ctx.get("auction_id") or "")
    if record == "principal_bid":
        return _csv_rows(text, auction_id, kind="principal_bid")
    if record == "assignment_bid":
        return _csv_rows(text, auction_id, kind="assignment_bid")
    if record == "licence":
        granted = str(ctx.get("granted_on") or "") or _date(text)
        return _licences(text, auction_id, granted)
    if record == "licence_block":
        granted = str(ctx.get("granted_on") or "") or _date(text)
        return _flat_blocks(_licences(text, auction_id, granted))
    raise KeyError(record)


def _csv_rows(text: str, auction_id: str, *, kind: str) -> list[dict[str, Any]]:
    reader = csv.DictReader(io.StringIO(text))
    rows: list[dict[str, Any]] = []
    for raw in reader:
        columns = {
            str(key).strip(): (value.strip() if isinstance(value, str) else value)
            for key, value in raw.items()
            if key
        }
        if kind == "principal_bid":
            rows.append(
                {
                    "auction_id": auction_id,
                    "round": columns.get("Round", ""),
                    "bidder": columns.get("Bidder", ""),
                    "financial_exposure_gbp": columns.get("Financial exposure (GBP)", ""),
                    "columns": columns,
                }
            )
            continue
        rows.append(
            {
                "auction_id": auction_id,
                "bidder": columns.get("Bidder", ""),
                "band": columns.get("Band", ""),
                "assignment": columns.get("Assignment", ""),
                "frequencies": columns.get("Frequencies", ""),
                "amount": columns.get("Amount", ""),
                "columns": columns,
            }
        )
    return rows


def _licences(text: str, auction_id: str, granted_on: str) -> list[dict[str, Any]]:
    table = _markdown_licences(text, auction_id, granted_on)
    if table:
        return table
    return _plaintext_licences(text, auction_id, granted_on)


def _markdown_licences(text: str, auction_id: str, granted_on: str) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("|"):
            continue
        cells = [cell.strip() for cell in stripped.strip("|").split("|")]
        if len(cells) < 3:
            continue
        if set(cells[0].replace(":", "")) <= {"-", " "}:
            continue
        fee_cells = [cell for cell in cells if "£" in cell]
        if not fee_cells:
            continue
        fee_match = _FEE.search(fee_cells[-1])
        ranges = _ranges(" ".join(cells))
        winner = _name_on_line(cells[0]) or cells[0].strip()
        if not fee_match or not ranges or not winner:
            continue
        found.append(
            _licence(
                winner,
                ranges,
                fee_match.group(1).replace(",", ""),
                cells[1],
                auction_id,
                granted_on or _date(text),
            )
        )
    return found


def _plaintext_licences(text: str, auction_id: str, granted_on: str) -> list[dict[str, Any]]:
    """One winner keeps every range until the next winner.

    A PDF table puts the fee on the first row of a winner and the rest of that
    winner's ranges after the fee. Splitting the text at each fee gives those
    ranges to the next bidder, and the document title becomes a winner.
    """
    granted = granted_on or _date(text)
    open_winner = ""
    by_winner: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip(" |")
        if not line or _HEADER.search(line):
            continue
        ranges = _ranges(line)
        fee = _FEE.search(line)
        name = _name_on_line(line)
        if name:
            open_winner = name
            if name not in by_winner:
                by_winner[name] = {"ranges": [], "fee": "", "frequencies": []}
                order.append(name)
        if not open_winner:
            continue
        bucket = by_winner[open_winner]
        if ranges:
            bucket["ranges"].extend(ranges)
            bucket["frequencies"].append(line)
        if fee:
            # The last amount on a winner is the licence fee when the notice
            # also prints a base price. One fee stays that fee.
            bucket["fee"] = fee.group(1).replace(",", "")
    found: list[dict[str, Any]] = []
    for winner in order:
        bucket = by_winner[winner]
        if not bucket["fee"] or not bucket["ranges"]:
            continue
        found.append(
            _licence(
                winner,
                bucket["ranges"],
                bucket["fee"],
                " ".join(bucket["frequencies"]),
                auction_id,
                granted,
            )
        )
    return found


def _licence(
    winner: str,
    ranges: list[tuple[int, int, str]],
    fee: str,
    frequencies: str,
    auction_id: str,
    granted_on: str,
) -> dict[str, Any]:
    blocks = []
    for low_hz, high_hz, label in ranges:
        blocks.append(
            {
                "block_key": f"{auction_id}:{winner}:{low_hz}:{high_hz}",
                "freq_low_hz": str(low_hz),
                "freq_high_hz": str(high_hz),
                "label": label,
            }
        )
    return {
        "licence_key": f"{auction_id}:{winner}",
        "winner": winner,
        "frequencies": " ".join(frequencies.split()),
        "fee_gbp": fee,
        "granted_on": granted_on,
        "auction_id": auction_id,
        "blocks": blocks,
    }


def _flat_blocks(licences: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for licence in licences:
        for block in licence["blocks"]:
            rows.append(
                {
                    "winner": licence["winner"],
                    "licence_key": licence["licence_key"],
                    "fee_gbp": licence["fee_gbp"],
                    "granted_on": licence["granted_on"],
                    "auction_id": licence["auction_id"],
                    "block_key": block["block_key"],
                    "freq_low_hz": block["freq_low_hz"],
                    "freq_high_hz": block["freq_high_hz"],
                    "label": block["label"],
                }
            )
    return rows


def _ranges(text: str) -> list[tuple[int, int, str]]:
    """Hertz bounds and the label as printed. GHz and `to` are the same range."""
    from decimal import Decimal

    found: list[tuple[int, int, str]] = []
    for low, high, unit in _RANGE.findall(text):
        scale = Decimal("1000000000") if unit.lower() == "ghz" else Decimal("1000000")
        low_hz = int((Decimal(low.replace(",", "")) * scale).to_integral_value())
        high_hz = int((Decimal(high.replace(",", "")) * scale).to_integral_value())
        found.append((low_hz, high_hz, f"{low.replace(',', '')}-{high.replace(',', '')} {unit}"))
    return found


def _name_on_line(line: str) -> str:
    """A bidder name. A line that is only ranges, a fee, or a title is not one."""
    if _HEADER.search(line):
        return ""
    name = _RANGE.sub(" ", line)
    name = _FEE.sub(" ", name)
    name = re.sub(r"\band\b", " ", name, flags=re.IGNORECASE)
    name = re.sub(r"\b(?:MHz|GHz|to)\b", " ", name, flags=re.IGNORECASE)
    name = re.sub(r"\s+", " ", name).strip(" -–|,")
    if not name or not re.search(r"[A-Za-z]", name):
        return ""
    letters = re.sub(r"[^A-Za-z]", "", name)
    if letters.lower() in {"and", "mhz", "ghz", "to"}:
        return ""
    return name


def _date(text: str) -> str:
    match = _LONG_DATE.search(text)
    if not match:
        return ""
    day, month, year = match.groups()
    return f"{int(year):04d}-{_MONTHS[month.lower()]:02d}-{int(day):02d}"
