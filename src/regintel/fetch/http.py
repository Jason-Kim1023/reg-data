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
    rung: str | None = None
    ladder: tuple = ()


Transport = Callable[[str], FetchResponse]


@dataclass
class HttpStats:
    gets: list[str] = field(default_factory=list)
    retries: int = 0


_CAPTCHA_HTML = (
    "just a moment",
    "challenges.cloudflare.com",
    "cf-challenge",
    "recaptcha",
    "hcaptcha",
    "g-recaptcha",
    "awswaf",
    "aws-waf",
    "token.awswaf.com",
)


def header_values(headers: dict | None) -> dict[str, str]:
    return {str(key).lower(): str(value).lower() for key, value in (headers or {}).items()}


def challenge_signal(headers: dict | None, body: bytes) -> bool:
    """WAF action headers, or captcha HTML, on any status."""
    sample = body[:8000].decode("utf-8", "replace").lower()
    lowered = header_values(headers)
    action = lowered.get("x-amzn-waf-action", "")
    if "captcha" in action or "challenge" in action:
        return True
    mitigated = lowered.get("cf-mitigated", "")
    if "challenge" in mitigated or "captcha" in mitigated:
        return True
    return any(marker in sample for marker in _CAPTCHA_HTML)


def access_block(status: int, headers: dict | None, body: bytes) -> str | None:
    """Return captcha or http_block when the ladder must stop.

    A Cloudflare or AWS WAF challenge page is captcha: the same stop as a CAPTCHA.
    A bare 401 or 403 is http_block. A normal file returns None.
    """
    if challenge_signal(headers, body):
        return "captcha"
    if status in {401, 403} or status >= 400:
        return "http_block"
    return None


def payload_byte_count(body: bytes, headers: dict | None = None) -> int:
    """Bytes actually received.

    Exhibit responses are often chunked. A missing or zero Content-Length is
    not an empty file, so the logger must use the body length.
    """
    return len(body)


def httpx_transport(url: str, headers: dict | None = None) -> FetchResponse:
    import httpx

    with httpx.Client(timeout=60.0, follow_redirects=True) as client:
        response = client.get(url, headers=headers)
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
    log=None,
) -> FetchResponse:
    """GET under the fetch policy. Honor Retry-After, otherwise back off exponentially."""
    from regintel.connectors.ecfs_paging import (
        DEFAULT_ECFS_MIN_INTERVAL_S,
        backoff_seconds,
        parse_retry_after,
    )

    check_request(policy, "GET", url)
    last: FetchResponse | None = None
    base = backoff_s if backoff_s > 0 else DEFAULT_ECFS_MIN_INTERVAL_S
    for attempt in range(attempts):
        if stats is not None:
            stats.gets.append(url)
        response = transport(url)
        last = response
        retry = response.status == 429 or response.status >= 500 or (response.status == 200 and not response.body)
        if not retry:
            return response
        if stats is not None:
            stats.retries += 1
        if attempt + 1 == attempts:
            break
        retry_after = parse_retry_after(response.headers) if response.status == 429 else None
        wait = backoff_seconds(attempt, retry_after, base=base)
        if log is not None:
            log({"url": url, "status": response.status, "attempt": attempt, "seconds": wait})
        if wait > 0:
            sleep(wait)
    raise RetryableFetchError(
        f"GET {url} failed after {attempts} attempts (last {last.status if last else 'none'})"
    )
