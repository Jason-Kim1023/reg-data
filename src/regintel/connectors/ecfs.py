"""rest_paged template for ECFS. GET only. Unknown filters must echo in the rows."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlencode, urlparse

from regintel.fetch.guard import FetchPolicy, check_request


class FilterEchoError(Exception):
    def __init__(self, message: str, mismatches: list[str]):
        super().__init__(message)
        self.mismatches = mismatches


def build_filings_request(
    *,
    docket: str,
    offset: int,
    limit: int,
    api_key: str,
    extra: dict[str, str] | None = None,
    base_url: str = "https://publicapi.fcc.gov/ecfs/filings",
) -> tuple[str, str]:
    params = {
        "proceedings.name": docket,
        "sort": "date_disseminated,ASC",
        "api_key": api_key,
        "offset": str(offset),
        "limit": str(limit),
    }
    if extra:
        params.update(extra)
    url = base_url.rstrip("?") + "?" + urlencode(params)
    return "GET", url


def assert_get_only(method: str, url: str, policy: FetchPolicy) -> None:
    check_request(policy, method, url)


def filing_proceedings(filing: dict[str, Any]) -> list[str]:
    names = []
    for proc in filing.get("proceedings") or []:
        if isinstance(proc, dict) and proc.get("name"):
            names.append(str(proc["name"]))
    return names


def filter_echo(filings: list[dict[str, Any]], filters: dict[str, str]) -> list[str]:
    """Return mismatch descriptions. Empty means every row echoes the filters.

    ECFS silently ignores unknown parameters, so the response itself is checked.
    """
    mismatches: list[str] = []
    for filing in filings:
        sid = str(filing.get("id_submission"))
        if "proceedings.name" in filters:
            if filters["proceedings.name"] not in filing_proceedings(filing):
                mismatches.append(f"{sid} missing docket {filters['proceedings.name']}")
        short = (
            ((filing.get("submissiontype") or {}).get("short"))
            if isinstance(filing.get("submissiontype"), dict)
            else None
        )
        if "submissiontype.short" in filters and short != filters["submissiontype.short"]:
            mismatches.append(f"{sid} type {short} != {filters['submissiontype.short']}")
        if "express_comment" in filters:
            observed = filing.get("express_comment")
            if str(observed) != str(filters["express_comment"]):
                mismatches.append(f"{sid} express_comment {observed}")
    return mismatches


def require_filter_echo(filings: list[dict[str, Any]], filters: dict[str, str]) -> None:
    mismatches = filter_echo(filings, filters)
    if mismatches:
        raise FilterEchoError("filter was not echoed by the response", mismatches)


def aggregation_count(payload: dict[str, Any], agg: str, key: str) -> int | None:
    block = (payload.get("aggregations") or {}).get(agg) or {}
    for bucket in block.get("buckets") or []:
        if str(bucket.get("key")) == key:
            return int(bucket["doc_count"])
    return None


def reconciles(observed: int, expected: int, tolerance_pct: float = 0.5) -> bool:
    if expected == 0:
        return observed == 0
    return abs(observed - expected) / expected * 100.0 <= tolerance_pct


# Acceptance-fixture fact. The engine does not treat this as every docket's total.
PHASE3_NONEXPRESS_TOTAL = 577


def reconcile_docket_aggregations(payload: dict[str, Any], docket: str) -> dict[str, Any]:
    """Compare aggregation buckets that all count the same filtered population.

    The docket's own proceedings_name bucket is the expected total, so any
    proceeding works. Buckets that disagree fail the reconcile.
    """
    docket_n = aggregation_count(payload, "proceedings_name", docket)
    express_n = aggregation_count(payload, "express_comment", "0")
    status_n = aggregation_count(payload, "filingstatus_description", "DISSEMINATED")
    numbers = {"proceedings_name": docket_n, "express_comment_0": express_n, "disseminated": status_n}
    present = [n for n in numbers.values() if n is not None]
    expected = docket_n if docket_n is not None else (present[0] if present else None)
    ok = expected is not None and all(reconciles(n, expected) for n in present)
    return {"ok": ok, "counts": numbers, "expected": expected}


def document_host(url: str) -> str:
    return (urlparse(url).hostname or "").lower()


def is_filer_upload(url: str) -> bool:
    parsed = urlparse(url)
    return (parsed.hostname or "").lower() == "www.fcc.gov" and parsed.path.startswith("/ecfs/document")


def attachment_srcs(filing: dict[str, Any]) -> list[str]:
    """HTTP document URLs on one filing, in the order the API listed them."""
    found: list[str] = []
    for doc in filing.get("documents") or []:
        if not isinstance(doc, dict):
            continue
        src = str(doc.get("src") or "")
        if src.startswith("http://") or src.startswith("https://"):
            found.append(src)
    return found


def is_fcc_issued(url: str) -> bool:
    return document_host(url) == "docs.fcc.gov"
