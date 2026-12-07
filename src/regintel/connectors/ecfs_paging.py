"""ECFS paging. offset+limit is capped at 10,000; past that the API returns HTTP 200 HTML.

Date windows use date_disseminated=[gte]T0[lt]T1. Open-ended [gte] is a 400.
Same-day [gte]D[lte]D returns nothing, so the upper bound is exclusive.
The live API accepts only millisecond UTC instants: 2023-09-01T00:00:00.000Z.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Callable

ECFS_OFFSET_CAP = 10_000
ECFS_PAGE_LIMIT = 100
# Published ceiling: 500 requests/hour for one key, one request every 7.2s.
# No slower courtesy gap. A 429 still waits for Retry-After. A second key is not used.
DEFAULT_ECFS_MIN_INTERVAL_S = 7.2
FAILED_TO_GET_FILING = b"Failed to get filing"


class EcfsPageError(Exception):
    """Non-JSON or error body. Retryable unless the server rejected the request shape."""

    def __init__(
        self,
        message: str,
        *,
        retryable: bool = True,
        parameter_error: bool = False,
        format_error: bool = False,
    ):
        super().__init__(message)
        self.retryable = retryable
        self.parameter_error = parameter_error
        self.format_error = format_error


class RateLimited(EcfsPageError):
    def __init__(self, retry_after: float | None = None) -> None:
        super().__init__("429", retryable=True)
        self.retry_after = retry_after


@dataclass
class PageResult:
    filings: list[dict]
    total: int


def looks_like_json(body: bytes) -> bool:
    stripped = body.lstrip()
    return stripped.startswith(b"{") or stripped.startswith(b"[")


def is_parameter_error(body: bytes) -> bool:
    return b"Parameters incorrectly formatted" in body


def offset_within_cap(offset: int, limit: int, cap: int = ECFS_OFFSET_CAP) -> bool:
    return offset >= 0 and limit > 0 and offset + limit <= cap


def format_ecfs_instant(value: datetime) -> str:
    """Millisecond UTC, which is the only instant form the live filings API accepts."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    value = value.astimezone(UTC).replace(microsecond=0)
    return value.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def parse_ecfs_instant(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def date_window_param(start: datetime, end: datetime) -> str:
    """Exclusive upper bound. Both ends are required, in millisecond UTC."""
    return f"[gte]{format_ecfs_instant(start)}[lt]{format_ecfs_instant(end)}"


def is_format_error(status: int, body: bytes) -> bool:
    """HTTP 400 'Failed to get filing' means the query shape was rejected.

    Retrying it immediately does not change the result. The usual cause is a
    date_disseminated value without the millisecond UTC suffix.
    """
    return status == 400 and FAILED_TO_GET_FILING in body


def parse_retry_after(headers: dict | None) -> float | None:
    """Seconds to wait. Retry-After may be a delta or an HTTP-date."""
    if not headers:
        return None
    raw = None
    for key, value in headers.items():
        if str(key).lower() == "retry-after":
            raw = value
            break
    if raw is None or raw == "":
        return None
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        pass
    try:
        when = parsedate_to_datetime(str(raw))
    except (TypeError, ValueError, IndexError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - datetime.now(UTC)).total_seconds())


def backoff_seconds(
    attempt: int,
    retry_after: float | None,
    *,
    base: float = DEFAULT_ECFS_MIN_INTERVAL_S,
) -> float:
    """Honor Retry-After. Otherwise wait base * 2**attempt, capped at 5 minutes."""
    if retry_after is not None and retry_after >= 0:
        return float(retry_after)
    return min(float(base) * (2**attempt), 300.0)


def decode_ecfs_response(status: int, headers: dict, body: bytes) -> PageResult:
    if status == 429:
        raise RateLimited(parse_retry_after(headers))
    if is_format_error(status, body):
        raise EcfsPageError(
            "ECFS rejected the request shape (Failed to get filing)",
            retryable=False,
            format_error=True,
        )
    if status >= 400 or is_parameter_error(body) or not looks_like_json(body):
        raise EcfsPageError(
            f"ECFS returned status {status} non-json body ({len(body)} bytes)",
            retryable=True,
            parameter_error=is_parameter_error(body) or (status == 200 and not looks_like_json(body)),
        )
    try:
        payload = json.loads(body.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise EcfsPageError("ECFS body was not JSON", retryable=True) from exc
    total_raw = headers.get("total") or headers.get("Total") or "0"
    try:
        total = int(total_raw)
    except (TypeError, ValueError):
        total = 0
    filings = payload.get("filing") if isinstance(payload, dict) else None
    if not isinstance(filings, list):
        raise EcfsPageError("ECFS JSON had no filing list", retryable=True)
    return PageResult(filings=filings, total=total)


def split_windows(
    start: datetime,
    end: datetime,
    total_of: Callable[[datetime, datetime], int],
    *,
    cap: int = ECFS_OFFSET_CAP,
) -> list[tuple[datetime, datetime, int]]:
    """Split [start, end) until each window's total is under the offset cap."""
    total = total_of(start, end)
    if total <= cap or (end - start) <= timedelta(seconds=1):
        return [(start, end, total)]
    mid = start + (end - start) / 2
    return split_windows(start, mid, total_of, cap=cap) + split_windows(mid, end, total_of, cap=cap)


def offsets_for_total(total: int, *, limit: int = ECFS_PAGE_LIMIT, cap: int = ECFS_OFFSET_CAP) -> list[int]:
    """Page a window without ever asking for offset+limit above the cap."""
    bounded = min(total, cap)
    return list(range(0, bounded, limit))
