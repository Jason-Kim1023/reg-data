"""Parse an ICFS public application page. No file number or applicant is hard-coded."""

from __future__ import annotations

import html
import json
import re
from datetime import UTC, datetime

# Modern SAT-LOA-20261119-00459 and legacy SAT-STA-INTR2001-00695.
FILE_NUMBER_RE = re.compile(
    r"\b([A-Z]{3}-[A-Z0-9]{2,4}-(?:[A-Z]{2,8}\d{4}|\d{8})-\d{5})\b"
)
FRN_RE = re.compile(r"ibfs_frn_summary&(?:amp;)?number=(\d{10})")
_FRN_DIGITS = re.compile(r"^\d{10}$")
CALL_RE = re.compile(r"ibfs_callsign_summary&(?:amp;)?number=([A-Za-z0-9]+)")
SYS_RE = re.compile(r"sys_id=([0-9a-f]{32})")
EXHIBIT_RE = re.compile(r"https://api-prod\.fcc\.gov/icfs-attachment/exp/api/v1/[0-9a-f]+")
APPLICANT_MATTER_RE = re.compile(r"In the Matter of\s+(.+?)\s+Application\b", re.IGNORECASE | re.DOTALL)
APPLICANT_LABEL_RE = re.compile(r"Applicant(?: Name)?:\s*(.+)")
APPLICANT_INFO_RE = re.compile(
    r"""ng-repeat="info in c\.data\.summary\.applicant_info[^"]*"[^>]*>\s*([^<]+?)(?:\s*<br\s*/?>|\s*</div>)""",
    re.IGNORECASE,
)
_SKIP_APPLICANT_LINES = {"applicant", "applicant info", "applicant name", "frn(s)", "frn", "contact info"}


def _clean(value: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(value)).strip(" \t\r\n,")


def file_number_service(file_number: str) -> str:
    return file_number.split("-", 1)[0].upper()


def select_file_numbers(numbers: list[str], service: str = "SAT") -> tuple[list[str], dict[str, int]]:
    """Keep one service. The public home lists mix SAT with SES, ITC, and SCL."""
    kept: list[str] = []
    counts: dict[str, int] = {}
    wanted = service.upper()
    for number in numbers:
        svc = file_number_service(number)
        counts[svc] = counts.get(svc, 0) + 1
        if svc == wanted and number not in kept:
            kept.append(number)
    return kept, counts


def received_from_file_number(file_number: str) -> datetime:
    """Date embedded in a file number. Legacy INTR2001 has a year and no month."""
    parts = file_number.split("-")
    token = parts[2] if len(parts) >= 3 else ""
    if re.fullmatch(r"\d{8}", token):
        return datetime.strptime(token, "%Y%m%d").replace(tzinfo=UTC)
    year = re.search(r"(?:19|20)\d{2}", token)
    if year:
        return datetime(int(year.group(0)), 1, 1, tzinfo=UTC)
    return datetime(1970, 1, 1, tzinfo=UTC)


def _html_lines(text: str) -> list[str]:
    unescaped = html.unescape(text)
    no_script = re.sub(r"<script[\s\S]*?</script>", " ", unescaped, flags=re.IGNORECASE)
    no_style = re.sub(r"<style[\s\S]*?</style>", " ", no_script, flags=re.IGNORECASE)
    broken = re.sub(r"<br\s*/?>", "\n", no_style, flags=re.IGNORECASE)
    broken = re.sub(r"</(?:div|p|dt|dd|tr|li|h\d)>", "\n", broken, flags=re.IGNORECASE)
    plain = re.sub(r"<[^>]+>", " ", broken)
    lines = []
    for line in plain.splitlines():
        cleaned = _clean(line)
        if cleaned:
            lines.append(cleaned)
    return lines


def _applicant_from_rendered(text: str) -> str:
    """Name from the public summary widget, then from the Applicant Info heading."""
    for raw in APPLICANT_INFO_RE.findall(text):
        name = _clean(raw)
        if name and name.lower().rstrip(":") not in _SKIP_APPLICANT_LINES:
            return name
    lines = _html_lines(text)
    for index, line in enumerate(lines):
        if line.lower().rstrip(":") not in {"applicant info", "applicant", "applicant name"}:
            continue
        for nxt in lines[index + 1 : index + 8]:
            key = nxt.lower().rstrip(":")
            if key in _SKIP_APPLICANT_LINES or key.startswith("contact info"):
                if key.startswith("contact"):
                    break
                continue
            if re.fullmatch(r"\d{10}", nxt):
                continue
            return nxt
        break
    return ""


_HREF_RE = re.compile(r"""(?:href|src)\s*=\s*["']([^"']+)["']""", re.IGNORECASE)
_NUMBER_PARAM_RE = re.compile(r"(?:[?&])number=([^&#'\"<>\s]+)", re.IGNORECASE)
_MISSING_PHRASES = (
    "no records found",
    "record not found",
    "does not exist",
    "no matching records",
    "invalid file number",
)
_FILE_NUMBER_KEYS = {"file_number", "file_numbers"}


def _append_number(numbers: list[str], token: str) -> None:
    token = html.unescape(token).strip()
    if FILE_NUMBER_RE.fullmatch(token) and token not in numbers:
        numbers.append(token)


def file_numbers_from_target(target: str) -> list[str]:
    """File numbers that appear in a URL or an href, not in the surrounding prose."""
    numbers: list[str] = []
    if not target:
        return numbers
    plain = html.unescape(target)
    for raw in _NUMBER_PARAM_RE.findall(plain):
        _append_number(numbers, raw)
    for found in FILE_NUMBER_RE.findall(plain):
        _append_number(numbers, found)
    return numbers


def file_numbers_from_page(text: str, url: str = "") -> list[str]:
    """Numbers from the page URL and from link targets. Prose is ignored."""
    numbers = file_numbers_from_target(url)
    for href in _HREF_RE.findall(text):
        for token in file_numbers_from_target(href):
            _append_number(numbers, token)
    return numbers


def portal_record_missing(text: str, parsed: dict) -> bool:
    """True when the portal says this file number is not a record.

    A page that names an applicant or an exhibit is a record, even if the
    prose contains one of these phrases.
    """
    if str(parsed.get("applicant_name") or "").strip():
        return False
    exhibits = parsed.get("exhibits") or []
    if isinstance(exhibits, list) and any(exhibits):
        return False
    lowered = text.lower()
    return any(phrase in lowered for phrase in _MISSING_PHRASES)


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


def parse_icfs_record(text: str, url: str = "", *, discover: dict | None = None) -> dict:
    """Parse a rendered page or a JSON capture of the portal's own responses.

    A capture is the page URL, the XHR bodies, the link list, and the exhibit
    map. It has no HTML. The same fields come out of either form.
    """
    stripped = text.lstrip()
    if stripped.startswith("{") or stripped.startswith("["):
        try:
            payload = json.loads(stripped)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict):
            return parse_icfs_capture(payload, url, discover=discover)
    return parse_icfs_page(text, url, discover=discover)


def parse_icfs_capture(payload: dict, url: str = "", *, discover: dict | None = None) -> dict:
    """Read one JSON capture. Applicant, FRN, and exhibits stay inside the payload."""
    page_url = str(payload.get("url") or url or "")
    blob = json.dumps(payload)
    numbers: list[str] = []
    explicit = str(payload.get("file_number") or "").strip()
    if explicit:
        # Legacy file numbers contain "/", which FILE_NUMBER_RE does not match.
        numbers.append(explicit)
    for token in file_numbers_from_target(page_url):
        _append_number(numbers, token)
    _structured_file_numbers(payload, numbers)
    _discover_into(numbers, discover, payload=payload, text="", url=page_url)
    frn = _applicant_frn(payload)
    calls: list[str] = []
    for label, href in _link_pairs(payload):
        for token in file_numbers_from_target(href):
            _append_number(numbers, token)
        if not frn:
            matched = FRN_RE.search(href) or FRN_RE.search(label)
            if matched:
                frn = matched.group(1)
        call = CALL_RE.search(href)
        if call and call.group(1).upper() != "NUMBER":
            calls.append(call.group(1))
    if not frn:
        found = FRN_RE.findall(blob)
        frn = found[0] if found else ""
    return {
        "file_number": numbers[0] if numbers else "",
        "file_numbers": numbers,
        "frn": frn,
        "call_sign": calls[0] if calls else "",
        "applicant_name": _applicant_from_capture(payload),
        "exhibits": _exhibit_values(payload, blob),
        "sys_ids": SYS_RE.findall(blob)[:4],
        "url": page_url,
    }


def _link_pairs(payload: dict) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for item in payload.get("links") or []:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            pairs.append((str(item[0]), str(item[1])))
        elif isinstance(item, dict):
            label = str(item.get("label") or item.get("text") or "")
            href = str(item.get("href") or item.get("url") or "")
            pairs.append((label, href))
    return pairs


def _frn_digits(value) -> str:
    if isinstance(value, dict):
        return _frn_digits(value.get("display_value"))
    text = str(value or "").strip()
    return text if _FRN_DIGITS.match(text) else ""


def _applicant_frn(payload: dict) -> str:
    """The FRN on the same object as the applicant, not the first FRN in the page."""
    found: list[str] = []

    def walk(value) -> None:
        if isinstance(value, dict):
            applicant = ""
            for key in ("applicant_name", "applicant"):
                child = value.get(key)
                if isinstance(child, str):
                    applicant = child
                elif isinstance(child, dict) and isinstance(child.get("display_value"), str):
                    applicant = child["display_value"]
            cleaned = _clean(applicant) if applicant else ""
            if cleaned and cleaned.casefold() not in _SKIP_APPLICANT_LINES:
                for key in ("frn", "applicant_frn"):
                    digits = _frn_digits(value.get(key))
                    if digits:
                        found.append(digits)
            for child in value.values():
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)
        elif isinstance(value, str) and (value.startswith("{") or value.startswith("[")):
            try:
                walk(json.loads(value))
            except json.JSONDecodeError:
                return

    walk(payload)
    return found[0] if found else ""


def _applicant_from_capture(payload: dict) -> str:
    found: list[str] = []

    def walk(value, key: str | None = None) -> None:
        if isinstance(value, dict):
            for child_key, child in value.items():
                if child_key in {"applicant_name", "applicant"} and isinstance(child, str):
                    cleaned = _clean(child)
                    if cleaned and cleaned.casefold() not in _SKIP_APPLICANT_LINES:
                        found.append(cleaned)
                elif (
                    child_key in {"applicant_name", "applicant"}
                    and isinstance(child, dict)
                    and isinstance(child.get("display_value"), str)
                ):
                    # Form fields: {"display_value": "Example Carrier, LLC", ...}
                    cleaned = _clean(child["display_value"])
                    if cleaned and cleaned.casefold() not in _SKIP_APPLICANT_LINES:
                        found.append(cleaned)
                else:
                    walk(child, child_key)
        elif isinstance(value, list):
            for child in value:
                walk(child, key)
        elif isinstance(value, str) and key in {"body", "post"}:
            text = value.strip()
            if text.startswith("{") or text.startswith("["):
                try:
                    walk(json.loads(text))
                except json.JSONDecodeError:
                    return
            else:
                label = APPLICANT_LABEL_RE.search(text)
                if label:
                    cleaned = _clean(label.group(1))
                    if cleaned:
                        found.append(cleaned)

    walk(payload)
    return found[0] if found else ""


def _exhibit_values(payload: dict, blob: str) -> list[dict]:
    found: list[dict] = []
    seen: set[str] = set()

    def add(url: str, filename: str = "", path: str = "") -> None:
        if not url or url in seen or not str(url).startswith("http"):
            return
        seen.add(url)
        found.append({"url": url, "filename": filename, "path": path})

    for key in ("exhibits", "exhibit_map", "files"):
        block = payload.get(key)
        if isinstance(block, dict):
            for name, value in block.items():
                if isinstance(value, str):
                    add(value, filename=str(name))
                elif isinstance(value, dict):
                    add(
                        str(value.get("url") or ""),
                        filename=str(value.get("filename") or value.get("file") or name),
                        path=str(value.get("path") or ""),
                    )
        elif isinstance(block, list):
            for item in block:
                if isinstance(item, str):
                    add(item)
                elif isinstance(item, dict):
                    add(
                        str(item.get("url") or ""),
                        filename=str(item.get("filename") or ""),
                        path=str(item.get("path") or ""),
                    )
    for label, href in _link_pairs(payload):
        if EXHIBIT_RE.search(href):
            add(href, filename="" if label in {"", "Download"} else label)
    for href in EXHIBIT_RE.findall(blob):
        add(href)
    return found


def _discover_into(
    numbers: list[str],
    discover: dict | None,
    *,
    payload,
    text: str,
    url: str,
) -> None:
    """Spec fields and table cells. The pattern has to match the whole value."""
    if not discover or not discover.get("pattern"):
        return
    from regintel.connectors.discover import discover_ids, discover_in

    fields = list(discover.get("fields") or [])
    pattern = str(discover["pattern"])
    for token in discover_ids(text, url, fields=fields, pattern=pattern):
        _append_number(numbers, token)
    if payload is not None:
        for token in discover_in(payload, fields=fields, pattern=pattern):
            _append_number(numbers, token)


def _structured_file_numbers(payload: dict, numbers: list[str]) -> None:
    """file_number fields and hrefs. A file number typed in prose is not a field."""

    def walk(value, key: str = "") -> None:
        if isinstance(value, dict):
            for child_key, child in value.items():
                walk(child, str(child_key))
            return
        if isinstance(value, list):
            for child in value:
                walk(child, key)
            return
        if not isinstance(value, str):
            return
        if key in _FILE_NUMBER_KEYS:
            _append_number(numbers, value)
        for href in _HREF_RE.findall(value):
            for token in file_numbers_from_target(href):
                _append_number(numbers, token)

    walk(payload)


def parse_icfs_page(text: str, url: str = "", *, discover: dict | None = None) -> dict:
    blob = f"{url}\n{text}"
    numbers = file_numbers_from_page(text, url)
    _discover_into(numbers, discover, payload=None, text=text, url=url)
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
    if not applicant:
        applicant = _applicant_from_rendered(text)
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
