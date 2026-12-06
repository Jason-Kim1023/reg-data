"""GET/HEAD client. 429 backs off. Non-JSON error bodies are retryable, not crashes."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable

from regintel.fetch.guard import FetchPolicy, check_request


class RetryableFetchError(Exception):
    pass


@dataclass
class FetchResponse:
    status: int
    headers: dict
    body: bytes
    url: str


Transport = Callable[[str], FetchResponse]


@dataclass
class HttpStats:
    gets: list[str] = field(default_factory=list)
    retries: int = 0


def httpx_transport(url: str) -> FetchResponse:
    import httpx

    with httpx.Client(timeout=60.0, follow_redirects=True) as client:
        response = client.get(url)
    return FetchResponse(
        status=response.status_code,
        headers={k.lower(): v for k, v in response.headers.items()},
        body=response.content,
        url=str(response.url),
    )


def get_ok(
    policy: FetchPolicy,
    url: str,
    transport: Transport,
    *,
    attempts: int = 4,
    backoff_s: float = 0.0,
    stats: HttpStats | None = None,
    sleep=time.sleep,
) -> FetchResponse:
    """GET under the fetch policy. Honor 429. Retry non-success and empty error bodies."""
    check_request(policy, "GET", url)
    last: FetchResponse | None = None
    for attempt in range(attempts):
        if stats is not None:
            stats.gets.append(url)
        response = transport(url)
        last = response
        if response.status == 429 or response.status >= 500:
            if stats is not None:
                stats.retries += 1
            if attempt + 1 == attempts:
                break
            sleep(backoff_s * (attempt + 1))
            continue
        if response.status == 200 and not response.body:
            if stats is not None:
                stats.retries += 1
            if attempt + 1 == attempts:
                break
            sleep(backoff_s * (attempt + 1))
            continue
        return response
    raise RetryableFetchError(
        f"GET {url} failed after {attempts} attempts (last {last.status if last else 'none'})"
    )
