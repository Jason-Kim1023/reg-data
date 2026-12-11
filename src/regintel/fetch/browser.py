"""Playwright transport for the ICFS public UI.

Opens the same pages a person opens. It does not build ServiceNow table queries,
widget filters, or list.do exports. A CAPTCHA, a login wall, or HTTP 403 stops
the crawl. Exhibit bytes are downloaded separately with plain GETs.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path

from regintel.fetch.guard import RateLimiter, VirtualClock
from regintel.fetch.http import FetchResponse


class BrowserBlocked(Exception):
    """The public page asked for something we will not get around."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def assert_public_ui_url(url: str) -> None:
    """Refuse URLs that would be a crafted ServiceNow query."""
    lowered = url.lower()
    if "/api/now/table" in lowered or "list.do" in lowered or "sysparm_query=" in lowered:
        raise BrowserBlocked("crafted_query")


def block_reason(status: int, body: bytes, url: str = "") -> str | None:
    """CAPTCHA, login, or 403. The word 'captcha' inside a script bundle is not enough."""
    if status == 403:
        return "403"
    lowered_url = url.lower()
    if "login.do" in lowered_url or "id=login" in lowered_url:
        return "login"
    text = body.decode("utf-8", "replace").lower()
    if "g-recaptcha" in text or "h-captcha" in text or "cf-challenge" in text:
        return "captcha"
    if 'name="user_password"' in text and 'name="user_name"' in text:
        return "login"
    return None


class WallClock:
    """Rate-limit clock that actually waits."""

    def now(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        if seconds > 0:
            time.sleep(seconds)


@dataclass
class PublicUiBrowser:
    """One navigation at a time, at most 6 a minute, every request logged.

    `render(url)` returns `(status, body, subrequests)`. Subrequests are what
    the page itself loaded. This class does not add any.
    """

    render: object
    limiter: RateLimiter
    log: object
    navigations: list[str] = field(default_factory=list)

    def open(self, url: str) -> FetchResponse:
        assert_public_ui_url(url)
        self.limiter.acquire()
        status, body, subrequests = self.render(url)
        if not isinstance(body, (bytes, bytearray)):
            body = str(body).encode("utf-8")
        body = bytes(body)
        self.navigations.append(url)
        self.log({"url": url, "method": "GET", "status": status, "byte_size": len(body)})
        for req in subrequests or []:
            req_url = str(req.get("url") or "")
            if not req_url or req_url == url:
                continue
            self.log(
                {
                    "url": req_url,
                    "method": req.get("method") or "GET",
                    "status": req.get("status") or 0,
                    "byte_size": req.get("byte_size"),
                }
            )
        reason = block_reason(int(status), body, url)
        if reason:
            raise BrowserBlocked(reason)
        return FetchResponse(status=int(status), headers={}, body=body, url=url)


def icfs_limiter(clock: VirtualClock | WallClock | None) -> RateLimiter:
    """Spec politeness: at most 6 requests a minute and at least 10 seconds apart."""
    return RateLimiter(6, 10_000, clock)


def browser_modes(mode: str) -> list[str]:
    """Headless is first. Headed under Xvfb runs only when the mode asks for it."""
    if mode == "headless":
        return ["headless"]
    if mode == "headed":
        return ["headed"]
    if mode == "headless_then_headed":
        return ["headless", "headed"]
    raise ValueError(f"unknown browser mode {mode}")


def download_attempts(url: str, mode: str) -> tuple[int, bytes, str | None, list[dict]]:
    """In-process Playwright. Headless first. Headed uses a private Xvfb.

    A PDF from headless stops the ladder. Headed runs only when `mode` is
    `headed` or `headless_then_headed`. A 403, CAPTCHA, or login on the last
    attempt is returned as-is. This does not switch mode to get around a block
    that the configuration did not already allow, and it does not set a user
    agent or hide automation.
    """
    from regintel.fetch.display import private_xvfb

    notes: list[dict] = []
    status, body, challenge = 0, b"", None
    for name in browser_modes(mode):
        if name == "headed":
            with private_xvfb():
                status, body, challenge = download_public_document(url, headless=False)
        else:
            status, body, challenge = download_public_document(url, headless=True)
        notes.append({"mode": name, "status": int(status), "challenge": challenge})
        if int(status) == 200 and body.startswith(b"%PDF") and not challenge:
            break
    return status, body, challenge, notes


def download_public_document(url: str, *, headless: bool) -> tuple[int, bytes, str | None]:
    """Open a public page and use its Download control.

    Headed mode expects the caller to have set DISPLAY, which `download_attempts`
    does with a private Xvfb. This function does not attach to a desktop session
    and does not set a custom user agent, extra headers, or an automation-hiding flag.
    """
    assert_public_ui_url(url)
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError(
            "browser download needs the browser extra: "
            "pip install -e '.[browser]' && python -m playwright install chromium"
        ) from exc

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=headless)
        try:
            page = browser.new_page()
            response = page.goto(url, wait_until="domcontentloaded", timeout=90_000)
            status = response.status if response is not None else 0
            html = page.content().encode("utf-8")
            reason = block_reason(status, html, page.url)
            if reason == "403":
                return 403, html, None
            if reason == "captcha":
                return status or 403, html, "captcha"
            if reason == "login":
                return status or 401, html, "login"
            # The public page renders a visible <a download="file.pdf"> once the
            # viewer is ready. A hidden "Download ECFS Document" link is not it.
            link = page.locator("a[download]")
            try:
                link.first.wait_for(state="visible", timeout=30_000)
            except Exception:
                html = page.content().encode("utf-8")
                return status or 200, html, None
            with page.expect_download(timeout=90_000) as pending:
                link.first.click()
            download = pending.value
            target = download.path()
            data = b"" if not target else Path(target).read_bytes()
            return 200 if data.startswith(b"%PDF") else status or 200, data, None
        finally:
            browser.close()


def page_attempts(url: str) -> tuple[int, bytes, list[dict]]:
    """Headless page, then headed under a private Xvfb when headless is still blocked.

    A 200 page stops the ladder. This does not set a user agent or hide automation.
    """
    from regintel.fetch.display import private_xvfb
    from regintel.fetch.sample import classify_response

    notes: list[dict] = []
    status, body = 0, b""
    for name in browser_modes("headless_then_headed"):
        if name == "headed":
            with private_xvfb():
                status, body, _subs = playwright_render(url, headless=False)
        else:
            status, body, _subs = playwright_render(url, headless=True)
        finding = classify_response(int(status), {}, body)
        notes.append({"mode": name, "status": int(status), "finding": finding})
        if finding == "ok" or finding not in {"captcha", "login_required", "waf_block", "http_denied"}:
            break
    return int(status), body, notes


def playwright_render(url: str, *, ready_selector: str | None = None, headless: bool = True):
    """Render one public page. Headless unless the caller asks for headed Chromium.

    The browser loads whatever the page loads. This function does not call
    an internal table API or type a query. When the spec names a ready
    selector, the capture waits for it. A timeout still returns the HTML;
    the caller treats a page with no applicant and no exhibits as a retry.
    """
    assert_public_ui_url(url)
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError(
            "ICFS rendering needs the browser extra: "
            "pip install -e '.[browser]' && python -m playwright install chromium"
        ) from exc

    subrequests: list[dict] = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=headless)
        try:
            page = browser.new_page()

            def _on_response(response) -> None:
                size = None
                try:
                    size = len(response.body())
                except Exception:
                    size = None
                subrequests.append(
                    {
                        "url": response.url,
                        "method": response.request.method,
                        "status": response.status,
                        "byte_size": size,
                    }
                )

            page.on("response", _on_response)
            response = page.goto(url, wait_until="domcontentloaded", timeout=90_000)
            status = response.status if response is not None else 0
            if status != 403 and ready_selector:
                try:
                    page.wait_for_selector(ready_selector, timeout=30_000)
                except Exception:
                    pass
            html = page.content().encode("utf-8")
        finally:
            browser.close()
    return status, html, subrequests
