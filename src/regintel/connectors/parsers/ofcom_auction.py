"""Ofcom award notices that are not one pipe-delimited table.

A results notice is a table of winner, frequencies, and fee. One cell can
hold several ranges. Each range becomes one spectrum block. The fee is the
winner's total, not a price per block. When a notice also prints a base
price and an additional price, the licence fee is the largest amount. A £0
additional price does not replace it. A company name wrapped onto the next
line ("Limited", "UK Limited", "Public Limited Company") stays one winner.
GHz and the word "to" are ranges.
`context["layout"] == "licence_fee_line"` is the 2018 regulation 111 PDF:
a line that is only one £ amount closes the ranges since the previous close,
and a wrapped "Limited" stays on that winner. That layout is not the default.
Bid and round files are parsed only when the spec names that record. They
are not loaded as licence grants.
"""

from __future__ import annotations

import csv
import io
import json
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
    r"winning bidder|licence fee|license fee|additional price|base price|frequencies|"
    r"regulation|notification|ofcom website|"
    r"award of|notice under|spectrum band|wireless telegraphy|this is a notification|"
    r"publication of the results|whom licen|names of the persons|to whom licen",
    re.IGNORECASE,
)
_NAME_SUFFIX = re.compile(r"^(?:Limited|Ltd|PLC|Inc|Incorporated)$", re.IGNORECASE)
_SUFFIX_LINE = re.compile(
    r"^(?:limited|ltd\.?|plc|inc\.?|incorporated|uk limited|public limited company|limited company)$",
    re.IGNORECASE,
)
_NAME_CLOSED = re.compile(
    r"(?:limited|ltd\.?|plc|inc\.?|incorporated|company|corporation|llp)\.?$",
    re.IGNORECASE,
)
_LICENCE_NUMBER = re.compile(
    r"licen[cs]e\s*(?:no\.?|number)\s*[:.]?\s*(\d{4,})",
    re.IGNORECASE,
)
_LICENSEE = re.compile(r"^\s*licensee\s*:\s*(.+)", re.IGNORECASE | re.MULTILINE)
_LICENSEE_QUOTED = re.compile(
    r"([A-Z][A-Za-z0-9&.'’\-]*(?:\s+[A-Z0-9][A-Za-z0-9&.'’\-]*)*)\s*"
    r"\(\s*the\b[^)]{0,40}Licensee\b[^)]{0,10}\)",
)
_LICENCE_FEE_SENTENCE = re.compile(
    r"licen[cs]e fee[^£\n]{0,120}£\s*([0-9][0-9,]*)",
    re.IGNORECASE,
)
_ISSUE_DATE = re.compile(
    r"date of issue\s*:\s*(\d{1,2}\s+[A-Za-z]+\s+\d{4})",
    re.IGNORECASE,
)
_BULLET_WINNER = re.compile(r"^\s*[-–•]\s+(.+?)\s*$")
_LABEL_WORDS = frozenset(
    {
        "name",
        "of",
        "winning",
        "bidder",
        "to",
        "whom",
        "licence",
        "license",
        "granted",
        "frequencies",
        "frequency",
        "assigned",
        "base",
        "price",
        "prices",
        "additional",
        "fee",
        "paid",
        "licensee",
        "the",
        "and",
        "publication",
        "results",
        "auction",
        "under",
        "regulation",
        "notice",
        "n",
        "a",
        "na",
    }
)
_SPLIT_WORD = re.compile(r"([A-Za-z]{4,}) ([A-Za-z])\b")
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


_REDACTED = re.compile(r"^redacted$", re.IGNORECASE)
_NUMBER = re.compile(r"-?\d+(?:\.\d+)?")
_ROUND_BIDDER = re.compile(r"^(\d+)\s+(.+)$")
_SKIP_TABLE = ("total price", "base price", "licence fee", "license fee")


def parse(record: str, text: str, context: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Return normalized rows for one Ofcom file. `context` carries the auction id."""
    ctx = context or {}
    auction_id = str(ctx.get("auction_id") or "")
    if record in {"principal_bid", "assignment_bid"}:
        return _bid_rows(record, text, auction_id, str(ctx.get("tables") or ""))
    if record == "bidding_notice":
        return []
    if record in {"licence", "licence_block"} and spectrum_access_licence(text):
        return []
    if record == "licence":
        granted = str(ctx.get("granted_on") or "") or _date(text)
        return _checked(_licences(text, auction_id, granted, str(ctx.get("layout") or "")))
    if record == "licence_block":
        granted = str(ctx.get("granted_on") or "") or _date(text)
        return _checked(_flat_blocks(_licences(text, auction_id, granted, str(ctx.get("layout") or ""))))
    raise KeyError(record)


def _checked(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A sentence glued onto a company is a parse error, not a party to store."""
    for row in rows:
        name = str(row.get("winner") or "")
        words = name.split()
        if len(words) > 8 or re.search(r"[.:;]|,\s*,", name):
            raise ValueError(f"winner name is not a company name: {name}")
    return rows


def _bid_rows(record: str, text: str, auction_id: str, tables: str) -> list[dict[str, Any]]:
    """One row per round or per assignment option. REDACTED is an empty amount."""
    stage = "principal" if record == "principal_bid" else "assignment"
    from_csv = _csv_bids(text, auction_id, stage)
    if from_csv is not None:
        return _unique_bids(from_csv)
    return _unique_bids(_table_bids(f"{text}\n{tables}", auction_id, stage))


def _csv_bids(text: str, auction_id: str, stage: str) -> list[dict[str, Any]] | None:
    sample = text.lstrip("\ufeff")
    first = next((line for line in sample.splitlines() if line.strip()), "")
    if "Bidder" not in first or "," not in first:
        return None
    reader = csv.DictReader(io.StringIO(sample))
    names = [str(name).strip() for name in (reader.fieldnames or []) if name]
    if "Bidder" not in names:
        return None
    if stage == "principal" and not any("exposure" in name.lower() for name in names):
        return None
    if stage == "assignment" and "Amount" not in names:
        return None
    rows: list[dict[str, Any]] = []
    for raw in reader:
        columns = {
            str(key).strip(): (value.strip() if isinstance(value, str) else "")
            for key, value in raw.items()
            if key
        }
        bidder = columns.get("Bidder", "")
        if not bidder:
            continue
        if stage == "principal":
            amount, redacted = _amount_cell(columns.get("Financial exposure (GBP)", ""))
            round_name = columns.get("Round", "")
            band = ""
            bid_key = f"{auction_id}:principal:{round_name}:{bidder}"
        else:
            amount, redacted = _amount_cell(columns.get("Amount", ""))
            round_name = ""
            band = columns.get("Frequencies") or columns.get("Band") or ""
            bid_key = (
                f"{auction_id}:assignment:{bidder}:{columns.get('Band', '')}:"
                f"{columns.get('Assignment', '')}:{columns.get('Frequencies', '')}"
            )
        rows.append(
            _bid(
                bid_key=bid_key,
                auction_id=auction_id,
                stage=stage,
                round_name=round_name,
                bidder=bidder,
                amount=amount,
                redacted=redacted,
                band=band,
                columns=columns,
            )
        )
    return rows


def _table_bids(text: str, auction_id: str, stage: str) -> list[dict[str, Any]]:
    """A markdown table, or a wide sheet split into column groups of the same rows."""
    complete: list[dict[str, Any]] = []
    identities: list[tuple] = []
    amounts: list[tuple] = []
    for table in _markdown_tables(text):
        header_at = _header_at(table)
        if header_at is None:
            continue
        headers = table[header_at]
        joined = " ".join(headers).lower()
        if any(token in joined for token in _SKIP_TABLE):
            continue
        data = [row for row in table[header_at + 1 :] if any(cell.strip() for cell in row)]
        score, index = _amount_column(headers)
        if _names_a_bidder(headers):
            if score >= 2 and index is not None:
                complete.extend(_rows_from_table(headers, data, index, auction_id, stage))
            else:
                identities.append((headers, data))
        elif score:
            amounts.append((headers, data, score, index))
    if complete:
        return complete
    if not identities or not amounts:
        return []
    headers, data = identities[0]
    chosen = None
    for candidate in amounts:
        if len(candidate[1]) != len(data):
            continue
        if _better_amount(candidate, chosen):
            chosen = candidate
    if chosen is None or chosen[3] is None:
        return []
    rows: list[dict[str, Any]] = []
    for left, right in zip(data, chosen[1], strict=False):
        round_name, bidder = _identity(headers, left)
        if not bidder:
            continue
        cell = right[chosen[3]] if chosen[3] < len(right) else ""
        amount, redacted = _amount_cell(cell)
        columns = {**_paired(headers, left), **_paired(chosen[0], right)}
        rows.append(
            _bid(
                bid_key=f"{auction_id}:{stage}:{round_name}:{bidder}:{_band(headers, left)}",
                auction_id=auction_id,
                stage=stage,
                round_name=round_name,
                bidder=bidder,
                amount=amount,
                redacted=redacted,
                band=_band(headers, left),
                columns=columns,
            )
        )
    return rows


def _rows_from_table(
    headers: list[str], data: list[list[str]], amount_at: int, auction_id: str, stage: str
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for cells in data:
        round_name, bidder = _identity(headers, cells)
        if not bidder:
            continue
        cell = cells[amount_at] if amount_at < len(cells) else ""
        amount, redacted = _amount_cell(cell)
        band = _band(headers, cells)
        rows.append(
            _bid(
                bid_key=f"{auction_id}:{stage}:{round_name}:{bidder}:{band}",
                auction_id=auction_id,
                stage=stage,
                round_name=round_name,
                bidder=bidder,
                amount=amount,
                redacted=redacted,
                band=band,
                columns=_paired(headers, cells),
            )
        )
    return rows


def _bid(
    *,
    bid_key: str,
    auction_id: str,
    stage: str,
    round_name: str,
    bidder: str,
    amount: str,
    redacted: str,
    band: str,
    columns: dict,
) -> dict[str, Any]:
    return {
        "bid_key": bid_key,
        "auction_id": auction_id,
        "stage": stage,
        "round": round_name,
        "bidder": bidder,
        "amount": amount,
        "redacted": redacted,
        "band_or_lot": band,
        "financial_exposure_gbp": str(columns.get("Financial exposure (GBP)", "")),
        "source_columns": json.dumps(columns, ensure_ascii=False, sort_keys=True),
    }


def _amount_cell(raw: object) -> tuple[str, str]:
    """The amount cell. REDACTED is empty and flagged. Zero stays zero."""
    text = str(raw or "").strip().replace("£", "").replace(",", "").strip()
    if _REDACTED.fullmatch(text):
        return "", "true"
    if _NUMBER.fullmatch(text):
        return text, "false"
    return "", "false"


def _markdown_tables(text: str) -> list[list[list[str]]]:
    tables: list[list[list[str]]] = []
    current: list[list[str]] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("|") and stripped.count("|") >= 2:
            cells = [cell.strip() for cell in stripped.strip("|").split("|")]
            if cells and set("".join(cells).replace(":", "")) <= set("- "):
                continue
            current.append(cells)
            continue
        if current:
            tables.append(current)
            current = []
    if current:
        tables.append(current)
    return tables


def repair_split_word(text: str) -> str:
    """Join a letter that a PDF cell split off the end of a word ("commitmen t")."""
    return _SPLIT_WORD.sub(r"\1\2", text)


def _header_at(table: list[list[str]]) -> int | None:
    for index, cells in enumerate(table[:4]):
        joined = repair_split_word(" ".join(cells)).lower()
        if any(token in joined for token in ("bidder", "commitment", "exposure", "bid price", "amount")):
            return index
    return None


def _names_a_bidder(headers: list[str]) -> bool:
    return "bidder" in " ".join(headers).lower()


def _amount_column(headers: list[str]) -> tuple[int, int | None]:
    """The price column. A tie prefers the header that says Total."""
    best_score = 0
    best_index = None
    best_total = False
    for index, header in enumerate(headers):
        text = repair_split_word(header).lower()
        score = 0
        if "end of round commitment" in text or "financial exposure" in text:
            score = 3
        elif "bid price" in text and "total" not in text:
            score = 3
        elif text.strip() == "amount":
            score = 2
        elif "commitment" in text:
            score = 1
        prefers_total = "total" in text
        if score > best_score or (score == best_score and score and prefers_total and not best_total):
            best_score = score
            best_index = index
            best_total = prefers_total
    return best_score, best_index


def _prefers_total(headers: list[str]) -> bool:
    return "total" in repair_split_word(" ".join(headers)).lower()


def _better_amount(candidate: tuple, chosen: tuple | None) -> bool:
    if chosen is None or candidate[2] > chosen[2]:
        return True
    if candidate[2] == chosen[2] and candidate[2]:
        return _prefers_total(candidate[0]) and not _prefers_total(chosen[0])
    return False


def _identity(headers: list[str], cells: list[str]) -> tuple[str, str]:
    round_name = ""
    bidder = ""
    for index, header in enumerate(headers):
        if index >= len(cells):
            break
        low = header.lower().strip()
        value = cells[index].strip()
        round_header = low == "round" or low.startswith("round ")
        if "bidder" in low and not round_header:
            bidder = value
        elif round_header and "bidder" not in low:
            round_name = value
        elif round_header and "bidder" in low:
            match = _ROUND_BIDDER.match(value)
            if match:
                round_name, bidder = match.group(1), match.group(2).strip()
            else:
                bidder = value
    if not bidder and cells:
        match = _ROUND_BIDDER.match(cells[0].strip())
        if match:
            round_name, bidder = match.group(1), match.group(2).strip()
    return round_name, bidder


def _band(headers: list[str], cells: list[str]) -> str:
    for needle in ("option", "frequenc", "assignment", "band", "lot type"):
        for index, header in enumerate(headers):
            if index >= len(cells):
                break
            low = header.lower()
            if needle in low and "bid price" not in low and "price" not in low:
                return cells[index].strip()
    return ""


def _paired(headers: list[str], cells: list[str]) -> dict[str, str]:
    paired: dict[str, str] = {}
    for index, header in enumerate(headers):
        name = " ".join(header.split())
        if not name or index >= len(cells):
            continue
        paired[name] = cells[index].strip()
    return paired


def _unique_bids(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    unique: list[dict[str, Any]] = []
    for row in rows:
        key = str(row.get("bid_key") or "")
        if not key or key in seen:
            continue
        seen.add(key)
        unique.append(row)
    return unique


def _licences(text: str, auction_id: str, granted_on: str, layout: str = "") -> list[dict[str, Any]]:
    table = _markdown_licences(text, auction_id, granted_on)
    if table:
        return table
    if layout == "licence_fee_line":
        return _fee_line_licences(text, auction_id, granted_on)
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


def _name_closed(name: str) -> bool:
    """A legal name is complete once it ends in Limited, Company, or the like."""
    return bool(name and _NAME_CLOSED.search(name))


def _continue_name(current: str, name: str) -> str:
    """Append a wrapped name fragment. Empty means this line starts a new winner."""
    if not current or not name:
        return ""
    if current.lower().endswith(name.lower()):
        return current
    if not _name_closed(current):
        return f"{current} {name}"
    if _SUFFIX_LINE.fullmatch(name):
        return f"{current} {name}"
    return ""


def spectrum_access_licence(text: str) -> dict[str, str] | None:
    """A spectrum access licence, not an award results table.

    The real licence says "Licence no", names the holder as the Licensee,
    and states the fee in the body. An award notice that says "winning
    bidder" or "to whom licence granted" is not one. None when a required
    field is missing.
    """
    if "spectrum access" not in text.lower() or not re.search(r"licen[cs]e", text, re.IGNORECASE):
        return None
    if re.search(r"winning bidder|to whom licen", text, re.IGNORECASE):
        return None
    number = _LICENCE_NUMBER.search(text)
    licensee = _licensee_name(text)
    ranges = _ranges(text)
    if not number or not licensee or not ranges:
        return None
    low_hz, high_hz, _label = ranges[0]
    fee = _LICENCE_FEE_SENTENCE.search(text)
    issued = _ISSUE_DATE.search(text)
    return {
        "licence_number": number.group(1),
        "licensee": licensee,
        "freq_low_hz": str(low_hz),
        "freq_high_hz": str(high_hz),
        "granted_on": _date(issued.group(1)) if issued else _date(text),
        "fee_gbp": fee.group(1).replace(",", "") if fee else "",
    }


def _licensee_name(text: str) -> str:
    """The holder named on the grant. Later mentions of the word Licensee are not it."""
    quoted = _LICENSEE_QUOTED.search(text)
    if quoted:
        return " ".join(quoted.group(1).split())
    labeled = _LICENSEE.search(text)
    if not labeled:
        return ""
    name = labeled.group(1).splitlines()[0].strip()
    name = re.sub(r"\s*\(the\s+.*$", "", name, flags=re.IGNORECASE).strip(" .")
    return " ".join(name.split())


def _known_winners(text: str) -> list[str]:
    """Legal names from a bulleted list, when the notice prints one before the table."""
    found: list[str] = []
    for raw in text.splitlines():
        match = _BULLET_WINNER.match(raw.strip())
        if not match:
            continue
        name = re.sub(r"\s+and$", "", match.group(1).strip(" ;."), flags=re.IGNORECASE).strip(" ;.")
        if _name_closed(name) and name not in found:
            found.append(name)
    return found


def _table_header_line(line: str) -> bool:
    """A results-table header. Name fragments before it are the introduction."""
    low = line.lower()
    has_who = any(token in low for token in ("licensee", "winning bidder", "whom licen"))
    has_freq = "frequenc" in low
    has_money = "licence fee" in low or "license fee" in low or "base price" in low
    return has_who and (has_freq or has_money)


def _header_token(line: str) -> str | None:
    """A column label on a line of its own. pdftotext without -layout splits the header."""
    low = " ".join(line.lower().split())
    if low in {
        "licensee",
        "winning bidder",
        "whom licence granted",
        "name of winning bidder to",
        "name of winning bidder to whom licence granted",
    }:
        return "who"
    if low in {"frequencies", "frequencies assigned"}:
        return "freq"
    if low in {"licence fee paid", "licence fee", "license fee paid", "base price", "additional prices", "additional price"}:
        return "fee"
    return None


def _split_header_end(lines: list[str]) -> int | None:
    """Index of the first data line after Licensee / Frequencies / Licence fee paid.

    Blank lines may sit between those labels. A fee label counts only when it
    follows the other labels before any winner line. In the mmWave plain text
    the fee label is printed after the first name, so the table starts at the
    name.
    """
    saw_who = False
    saw_freq = False
    last_header: int | None = None
    for index, raw in enumerate(lines):
        line = raw.strip()
        if not line:
            continue
        kind = _header_token(line)
        if kind == "who":
            saw_who = True
            last_header = index
            continue
        if kind == "freq" and saw_who:
            saw_freq = True
            last_header = index
            continue
        if (
            kind == "fee"
            and saw_who
            and saw_freq
            and last_header is not None
            and index - last_header <= 3
        ):
            last_header = index
            continue
        if saw_who and saw_freq and last_header is not None:
            return last_header + 1
        saw_who = False
        saw_freq = False
        last_header = None
    if saw_who and saw_freq and last_header is not None:
        return last_header + 1
    return None


_SENTENCE_VERB = re.compile(r"\b(?:requires|shall|publish|provides)\b", re.IGNORECASE)


def _is_sentence(line: str) -> bool:
    """Preamble, not a licensee. A company name does not end a sentence."""
    stripped = line.strip()
    if not stripped:
        return False
    if stripped[-1] in ".:;":
        return True
    if ", ," in stripped or ",," in stripped:
        return True
    if stripped[0].islower():
        return True
    if _SENTENCE_VERB.search(stripped):
        return True
    return False


def _is_column_label(line: str) -> bool:
    """A header remnant or N/A. Not a licensee fragment."""
    stripped = line.strip()
    if re.fullmatch(r"n/?a\.?", stripped, re.IGNORECASE):
        return True
    words = re.findall(r"[A-Za-z]+", stripped)
    return bool(words) and all(word.lower() in _LABEL_WORDS for word in words)


def _licensee_column(line: str) -> str:
    """Text to the left of the first frequency or fee. That is the licensee column."""
    match = _RANGE.search(line) or _FEE.search(line)
    if not match:
        return line.strip()
    return line[: match.start()].strip()


def _snap_winner(name: str, known: list[str]) -> str:
    """Use the notice's own winner list when the table cell is that name plus a header."""
    if not known or not name:
        return name
    folded = " ".join(name.split()).casefold()
    for candidate in known:
        if candidate.casefold() == folded:
            return candidate
    contained = [candidate for candidate in known if candidate.casefold() in folded]
    if contained:
        return max(contained, key=len)
    return name


def _plaintext_licences(text: str, auction_id: str, granted_on: str) -> list[dict[str, Any]]:
    """One winner keeps every range until the next winner.

    A PDF table puts the fee on the first row of a winner and the rest of that
    winner's ranges after the fee. pdftotext -layout keeps the licensee in the
    left column and the fee further right; a line-oriented extract puts each
    fragment on its own line. Header and column-label lines are not names.
    A name split around the frequency column stays one winner until it ends in
    a legal suffix. When the notice lists the winners in bullets, those names
    are the canonical ones. The licence fee is the largest amount: a later £0
    additional price does not replace it.
    """
    granted = granted_on or _date(text)
    known = _known_winners(text)
    lines = text.splitlines()
    split_at = _split_header_end(lines)
    start = 0 if split_at is None else split_at
    if split_at is None:
        for index, raw in enumerate(lines):
            if _table_header_line(raw):
                start = index + 1
    open_winner = ""
    by_winner: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    pending_ranges: list[tuple[int, int, str]] = []
    pending_frequencies: list[str] = []
    pending_fee = 0
    gap_fee = False

    def bucket_for(winner: str) -> dict[str, Any]:
        if winner not in by_winner:
            by_winner[winner] = {"ranges": [], "fee": "", "frequencies": []}
            order.append(winner)
        return by_winner[winner]

    def take_pending(winner: str) -> None:
        nonlocal pending_fee, gap_fee
        bucket = bucket_for(winner)
        bucket["ranges"].extend(pending_ranges)
        bucket["frequencies"].extend(pending_frequencies)
        if pending_fee > int(bucket["fee"] or 0):
            bucket["fee"] = str(pending_fee)
        pending_ranges.clear()
        pending_frequencies.clear()
        pending_fee = 0
        gap_fee = False

    for raw_line in lines[start:]:
        line = raw_line.strip(" |")
        if not line or _HEADER.search(line) or _LONG_DATE.fullmatch(line) or _BULLET_WINNER.match(line):
            continue
        left = _licensee_column(line)
        has_money = bool(_FEE.search(line))
        has_range = bool(_RANGE.search(line))
        sentence = _is_sentence(line) or _is_sentence(left)
        if sentence and not has_money and not has_range:
            continue
        if not has_money and not has_range and (_is_column_label(line) or _is_column_label(left)):
            continue
        ranges = _ranges(line)
        amounts = [int(match.group(1).replace(",", "")) for match in _FEE.finditer(line)]
        best = max(amounts) if amounts else 0
        name = "" if sentence or _is_column_label(left) else _name_on_line(left)
        if name and (_LONG_DATE.fullmatch(name) or _is_column_label(name)):
            name = ""
        if name:
            continued = _continue_name(open_winner, name)
            if continued:
                if continued != open_winner and open_winner in by_winner:
                    by_winner[continued] = by_winner.pop(open_winner)
                    order[order.index(open_winner)] = continued
                open_winner = continued
                bucket_for(open_winner)
                if pending_ranges or pending_fee:
                    take_pending(open_winner)
            elif not _SUFFIX_LINE.fullmatch(name):
                if open_winner and (pending_ranges or pending_fee):
                    already = int(by_winner.get(open_winner, {}).get("fee") or 0)
                    if already and gap_fee:
                        open_winner = name
                        bucket_for(open_winner)
                        take_pending(open_winner)
                    else:
                        take_pending(open_winner)
                        open_winner = name
                        bucket_for(open_winner)
                else:
                    open_winner = name
                    bucket_for(open_winner)
        if not open_winner:
            if ranges:
                pending_ranges.extend(ranges)
                pending_frequencies.append(line)
            if best > pending_fee:
                pending_fee = best
            if best > 0:
                gap_fee = True
            continue
        closed = _name_closed(open_winner)
        on_name_line = bool(name)
        if on_name_line or not closed:
            bucket = bucket_for(open_winner)
            if ranges:
                bucket["ranges"].extend(ranges)
                bucket["frequencies"].append(line)
            if best > int(bucket["fee"] or 0):
                bucket["fee"] = str(best)
            continue
        if ranges:
            pending_ranges.extend(ranges)
            pending_frequencies.append(line)
        if best > pending_fee:
            pending_fee = best
        if best > 0:
            gap_fee = True
    if open_winner and (pending_ranges or pending_fee):
        take_pending(open_winner)
    merged: dict[str, dict[str, Any]] = {}
    merged_order: list[str] = []
    for winner in order:
        bucket = by_winner[winner]
        if not bucket["fee"] or not bucket["ranges"]:
            continue
        winner = _snap_winner(winner, known)
        current = merged.get(winner)
        if current is None:
            merged[winner] = bucket
            merged_order.append(winner)
            continue
        current["ranges"].extend(bucket["ranges"])
        current["frequencies"].extend(bucket["frequencies"])
        if int(bucket["fee"]) > int(current["fee"] or 0):
            current["fee"] = bucket["fee"]
    found: list[dict[str, Any]] = []
    for winner in merged_order:
        bucket = merged[winner]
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


def _fee_line_licences(text: str, auction_id: str, granted_on: str) -> list[dict[str, Any]]:
    """One licence fee per range, for a PDF that prints base price and then the fee.

    A line that is only one £ amount is the licence fee and closes the ranges
    collected since the previous close. The same winner can have a second fee
    on the next range. A following line that is only "Limited" stays on the
    name above it. The default plaintext rule, the largest amount is the
    licence fee, is unchanged.
    """
    granted = granted_on or _date(text)
    pending = ""
    winner = ""
    ranges: list[tuple[int, int, str]] = []
    frequencies: list[str] = []
    found: list[dict[str, Any]] = []
    closed = False

    def close(fee: str) -> None:
        nonlocal ranges, frequencies, closed
        if not winner or not ranges or not fee:
            return
        licence = _licence(winner, ranges, fee, " ".join(frequencies), auction_id, granted)
        low_hz, high_hz, _label = ranges[0]
        if len(ranges) == 1:
            licence["licence_key"] = f"{auction_id}:{winner}:{low_hz}:{high_hz}"
        found.append(licence)
        ranges = []
        frequencies = []
        closed = True

    for raw_line in text.splitlines():
        line = raw_line.strip(" |•\t")
        if not line or _HEADER.search(line):
            continue
        ranges_here = _ranges(line)
        fees = list(_FEE.finditer(line))
        leftover = re.sub(r"\s+", "", _FEE.sub("", line))
        if ranges_here:
            if closed:
                closed = False
            if pending:
                winner = pending
            ranges.extend(ranges_here)
            frequencies.append(line)
            continue
        if len(fees) == 1 and leftover == "":
            close(fees[0].group(1).replace(",", ""))
            continue
        if fees:
            continue
        name = _name_on_line(line)
        if not name:
            continue
        if _NAME_SUFFIX.fullmatch(name) and pending:
            pending = f"{pending} {name}"
            if not ranges:
                winner = pending
            continue
        if ranges and not closed:
            pending = f"{pending} {name}".strip()
            winner = pending
            continue
        pending = name
        winner = name
        closed = False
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
