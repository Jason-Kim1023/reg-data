"""ECFS paging. offset+limit is capped at 10,000; past that the API returns HTTP 200 HTML.

Date windows use date_disseminated=[gte]T0[lt]T1. Open-ended [gte] is a 400.
Same-day [gte]D[lte]D returns nothing, so the upper bound is exclusive.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable

ECFS_OFFSET_CAP = 10_000
ECFS_PAGE_LIMIT = 100


class EcfsPageError(Exception):
    """Non-JSON or error body. Retryable; never a crash."""

    def __init__(self, message: str, *, retryable: bool = True, parameter_error: bool = False):
        super().__init__(message)
        self.retryable = retryable
        self.parameter_error = parameter_error


class RateLimited(EcfsPageError):
    def __init__(self) -> None:
        super().__init__("429", retryable=True)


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


def date_window_param(start: datetime, end: datetime) -> str:
    """Exclusive upper bound. Both ends are required."""
    return f"[gte]{start.strftime('%Y-%m-%dT%H:%M:%S')}[lt]{end.strftime('%Y-%m-%dT%H:%M:%S')}"


def decode_ecfs_response(status: int, headers: dict, body: bytes) -> PageResult:
    if status == 429:
        raise RateLimited()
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
