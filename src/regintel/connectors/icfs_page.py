"""Parse an ICFS public application page. No file number or applicant is hard-coded."""

from __future__ import annotations

import re

FILE_NUMBER_RE = re.compile(r"\b([A-Z]{3}-[A-Z0-9]{2,4}-\d{8}-\d{5})\b")
FRN_RE = re.compile(r"ibfs_frn_summary&number=(\d{10})")
CALL_RE = re.compile(r"ibfs_callsign_summary&number=([A-Za-z0-9]+)")
SYS_RE = re.compile(r"sys_id=([0-9a-f]{32})")
EXHIBIT_RE = re.compile(r"https://api-prod\.fcc\.gov/icfs-attachment/exp/api/v1/[0-9a-f]+")
APPLICANT_MATTER_RE = re.compile(r"In the Matter of\s+(.+?)\s+Application\b", re.IGNORECASE | re.DOTALL)
APPLICANT_LABEL_RE = re.compile(r"Applicant(?: Name)?:\s*(.+)")


def _clean(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip(" \t\r\n,")


def looks_like_js_shell(text: str) -> bool:
    """True when the document is the unrendered ServiceNow shell.

    A plain GET of the ICFS home page is that shell: about 187 KB of script and
    no SAT file numbers. File numbers appear only after the public UI renders.
    """
    if FILE_NUMBER_RE.search(text):
        return False
    lowered = text.lower()
    if "<script" not in lowered:
        return False
    return "servicenow" in lowered or "webpack" in lowered or "ng-app" in lowered or len(text) > 50_000


def parse_icfs_page(text: str, url: str = "") -> dict:
    blob = f"{url}\n{text}"
    numbers = []
    for found in FILE_NUMBER_RE.findall(blob):
        if found not in numbers:
            numbers.append(found)
    frns = FRN_RE.findall(blob)
    calls = [c for c in CALL_RE.findall(blob) if c.upper() != "NUMBER"]
    applicant = ""
    matter = APPLICANT_MATTER_RE.search(text)
    if matter:
        applicant = _clean(matter.group(1))
    if not applicant:
        label = APPLICANT_LABEL_RE.search(text)
        if label:
            applicant = _clean(label.group(1))
    exhibits = []
    for href in EXHIBIT_RE.findall(blob):
        if href not in exhibits:
            exhibits.append(href)
    sys_ids = SYS_RE.findall(blob)
    return {
        "file_number": numbers[0] if numbers else "",
        "file_numbers": numbers,
        "frn": frns[0] if frns else "",
        "call_sign": calls[0] if calls else "",
        "applicant_name": applicant,
        "sys_id": sys_ids[0] if sys_ids else "",
        "exhibits": exhibits,
        "url": url,
    }
