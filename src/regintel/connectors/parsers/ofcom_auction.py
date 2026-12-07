"""Ofcom award files that are not one pipe-delimited table.

Principal and assignment files are CSV. The regulation 121 notice is a PDF
whose text is a three-column table: winner, frequencies, fee. One cell can
hold several ranges. Each range becomes one spectrum block. The fee is the
winner's total, not a price per block.
"""

from __future__ import annotations

import csv
import io
import re
from typing import Any

_RANGE = re.compile(
    r"(\d{1,3}(?:,\d{3})+|\d{3,4})\s*[-–]\s*(\d{1,3}(?:,\d{3})+|\d{3,4})\s*MHz",
    re.IGNORECASE,
)
_FEE = re.compile(r"£\s*([0-9][0-9,]*)")
_LONG_DATE = re.compile(
    r"(\d{1,2})\s+(January|February|March|April|May|June|July|August|September|October|November|December)\s+(20\d{2})",
    re.IGNORECASE,
)
_HEADER = re.compile(
    r"winning bidder|licence fee|frequencies|regulation|notification|ofcom website",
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
        if "£" not in cells[2]:
            continue
        fee_match = _FEE.search(cells[2])
        ranges = _ranges(cells[1])
        winner = cells[0].strip()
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
    found: list[dict[str, Any]] = []
    start = 0
    for match in _FEE.finditer(text):
        chunk = text[start : match.start()]
        start = match.end()
        winner = _winner_line(chunk)
        ranges = _ranges(chunk)
        if not winner or not ranges:
            continue
        found.append(
            _licence(
                winner,
                ranges,
                match.group(1).replace(",", ""),
                chunk,
                auction_id,
                granted_on or _date(text),
            )
        )
    return found


def _licence(
    winner: str,
    ranges: list[tuple[int, int]],
    fee: str,
    frequencies: str,
    auction_id: str,
    granted_on: str,
) -> dict[str, Any]:
    blocks = []
    for low, high in ranges:
        low_hz = low * 1_000_000
        high_hz = high * 1_000_000
        blocks.append(
            {
                "block_key": f"{auction_id}:{winner}:{low_hz}:{high_hz}",
                "freq_low_hz": str(low_hz),
                "freq_high_hz": str(high_hz),
                "label": f"{low}-{high} MHz",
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


def _ranges(text: str) -> list[tuple[int, int]]:
    found: list[tuple[int, int]] = []
    for low, high in _RANGE.findall(text):
        found.append((int(low.replace(",", "")), int(high.replace(",", ""))))
    return found


def _winner_line(chunk: str) -> str:
    for line in chunk.splitlines():
        line = line.strip(" |")
        if not line or _HEADER.search(line):
            continue
        if _ranges(line) and not re.sub(r"[^A-Za-z]", "", _RANGE.sub("", line)).strip("andAND"):
            # A line that is only ranges and the word "and".
            letters = re.sub(r"[^A-Za-z]", "", _RANGE.sub("", line))
            if letters.lower() in {"", "and"}:
                continue
        name = _RANGE.sub(" ", line)
        name = re.sub(r"\band\b", " ", name, flags=re.IGNORECASE)
        name = re.sub(r"\s+", " ", name).strip(" -–|,")
        if name and re.search(r"[A-Za-z]", name) and not _HEADER.search(name):
            return name
    return ""


def _date(text: str) -> str:
    match = _LONG_DATE.search(text)
    if not match:
        return ""
    day, month, year = match.groups()
    return f"{int(year):04d}-{_MONTHS[month.lower()]:02d}-{int(day):02d}"
