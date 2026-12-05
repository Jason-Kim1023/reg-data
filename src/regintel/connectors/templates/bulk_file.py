"""bulk_file template: pipe-delimited ULS members.

Free-text members contain raw newlines, so a physical line is not a record.
Lines are joined until the field count matches. A row with more pipes than
fields is quarantined and does not shift the next record.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

# Widths observed on the daily microwave fixture for members the spec stores raw.
# Mapped members take their width from the spec (LO 51, AN 38, HD 59, EN 30, ...).
FREE_TEXT_WIDTH: dict[str, int] = {
    "CP": 14,
    "SF": 11,
    "CO": 0,  # filled from the file only when a spec record declares field_count
}

# Phase 3 measurement of complete/l_micro.zip CP.dat after this join rule.
# The zip itself is not in the fixture bundle; the counts file records the physical lines.
PHASE3_CP_PHYSICAL_LINES = 74374
PHASE3_CP_RECORDS = 68210


@dataclass
class ParsedRecord:
    record_type: str
    fields: list[str]
    start_line: int
    end_line: int
    raw: str

    def get(self, pos: int) -> str:
        """1-based field position, as in the FCC data dictionary."""
        if pos < 1 or pos > len(self.fields):
            return ""
        return self.fields[pos - 1].strip()


@dataclass
class ParseResult:
    record_type: str
    expected_fields: int
    physical_lines: int
    records: list[ParsedRecord] = field(default_factory=list)
    quarantined: list[dict] = field(default_factory=list)


def parse_member(text: str, record_type: str, field_count: int) -> ParseResult:
    if field_count < 1:
        raise ValueError(f"{record_type} field_count")
    lines = text.splitlines()
    physical = sum(1 for line in lines if line.strip() != "")
    result = ParseResult(record_type=record_type, expected_fields=field_count, physical_lines=physical)
    buf: list[str] = []
    start = 0
    for index, line in enumerate(lines, start=1):
        if line.strip() == "" and not buf:
            continue
        if not buf:
            start = index
        buf.append(line.rstrip("\r"))
        joined = "\n".join(buf)
        width = joined.count("|") + 1 if joined else 0
        if width == field_count:
            result.records.append(
                ParsedRecord(
                    record_type=record_type,
                    fields=joined.split("|"),
                    start_line=start,
                    end_line=index,
                    raw=joined,
                )
            )
            buf = []
        elif width > field_count:
            result.quarantined.append(
                {
                    "record_type": record_type,
                    "start_line": start,
                    "end_line": index,
                    "observed_fields": width,
                    "expected_fields": field_count,
                    "reason": "extra_pipe",
                    "preview": joined[:240],
                }
            )
            buf = []
    if buf:
        joined = "\n".join(buf)
        result.quarantined.append(
            {
                "record_type": record_type,
                "start_line": start,
                "end_line": start + len(buf) - 1,
                "observed_fields": joined.count("|") + 1,
                "expected_fields": field_count,
                "reason": "incomplete_record",
                "preview": joined[:240],
            }
        )
    return result


def read_text(path: Path) -> str:
    return path.read_bytes().decode("latin-1")


def field_count_for(spec: dict, record_type: str) -> int | None:
    for record in spec.get("records") or []:
        if record.get("name") == record_type and record.get("field_count"):
            return int(record["field_count"])
    if record_type in FREE_TEXT_WIDTH and FREE_TEXT_WIDTH[record_type] > 0:
        return FREE_TEXT_WIDTH[record_type]
    return None


def parse_counts_file(text: str) -> dict[str, int]:
    """ULS `counts` is `wc -l` of each member: physical lines, not records."""
    counts: dict[str, int] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].isdigit() and parts[-1].endswith(".dat"):
            counts[Path(parts[-1]).name] = int(parts[0])
    return counts
