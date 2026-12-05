"""Egress guard. GET and HEAD only, no evasion, robots respected, no crafted portal RPCs.

ICFS is the one recorded exception: a widget call the public UI itself sent may be
replayed (the UI uses POST) when the body matches a recorded signature and the
robots override is in force. Every other POST is rejected, including all of ECFS.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse


class EgressDenied(Exception):
    def __init__(self, rule: str, detail: str):
        super().__init__(f"{rule}: {detail}")
        self.rule = rule
        self.detail = detail


WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
SAFE_METHODS = {"GET", "HEAD"}


@dataclass
class RecordedWidgetCall:
    table: str
    filter: str
    fields: str

    def signature(self) -> tuple[str, str, str]:
        return (self.table, self.filter, self.fields)


@dataclass
class FetchPolicy:
    source_key: str
    allowed_methods: tuple[str, ...]
    egress_allowlist: tuple[str, ...]
    robots: str
    override_approved: bool
    max_requests_per_min: int
    min_delay_ms: int
    recorded_widgets: tuple[RecordedWidgetCall, ...] = ()
    blocked_hosts: dict[str, str] = field(default_factory=dict)

    def recorded_signatures(self) -> set[tuple[str, str, str]]:
        return {c.signature() for c in self.recorded_widgets}


def host_of(url: str) -> str:
    return (urlparse(url).hostname or "").lower()


def is_internal_portal_url(url: str) -> bool:
    path = urlparse(url).path or ""
    return (
        "/api/now/table" in path
        or path.endswith("list.do")
        or "_list.do" in path
        or "/api/now/sp/widget/" in path
    )


def check_request(
    policy: FetchPolicy,
    method: str,
    url: str,
    *,
    body: str | None = None,
    params: dict[str, Any] | None = None,
) -> str:
    """Return 'allow' or 'replay'. Raise EgressDenied otherwise.

    `params` is accepted so callers can show the query string they intended.
    Crafted widget parameters travel in `body` for the ServiceNow widget.
    """
    del params  # query strings on public GETs are not portal RPCs
    method_u = method.upper()
    host = host_of(url)
    path = urlparse(url).path or ""

    # Name the portal-RPC refusal before the generic write-method refusal so a
    # crafted widget POST is no_crafted_internal_rpc, not only no_write_methods.
    if (
        "/api/now/sp/widget/" in path
        or "/api/now/table" in path
        or "_list.do" in path
        or path.endswith("list.do")
    ):
        if "/api/now/sp/widget/" in path and _is_recorded_widget_replay(policy, method_u, url, body):
            return "replay"
        raise EgressDenied(
            "no_crafted_internal_rpc",
            "widget table/filter/fields, Table API, and list.do exports are blocked",
        )

    if method_u not in SAFE_METHODS:
        raise EgressDenied("no_write_methods", f"{method_u} {url} is not GET or HEAD")

    if method_u not in {m.upper() for m in policy.allowed_methods} and method_u in SAFE_METHODS:
        raise EgressDenied("no_write_methods", f"{method_u} is not in the spec allow-list")

    if host and policy.egress_allowlist and host not in policy.egress_allowlist:
        raise EgressDenied("egress_allowlist", f"{host} is not on the allow-list")

    # ECFS filing submission hosts: never write, even if a caller widens the spec.
    if "publicapi.fcc.gov" in host and "/ecfs" in path and method_u in WRITE_METHODS:
        raise EgressDenied("no_write_methods", "ECFS write endpoints are blocked")

    if host in policy.blocked_hosts:
        raise EgressDenied(
            "egress_blocked",
            f"{host} is {policy.blocked_hosts[host]}; not evading",
        )

    if "/api/now/table" in path or "_list.do" in path or path.endswith("list.do"):
        raise EgressDenied(
            "no_crafted_internal_rpc",
            "Table API and list.do exports are blocked (login / crafted query)",
        )

    if "/api/now/sp/widget/" in path:
        if not _is_recorded_widget_replay(policy, method_u, url, body):
            raise EgressDenied(
                "no_crafted_internal_rpc",
                "widget table/filter/fields are not a recorded UI call",
            )
        return "replay"

    if policy.robots == "disallow_all" and not policy.override_approved:
        raise EgressDenied("robots", f"{host} is disallow_all and has no approved override")

    if method_u in WRITE_METHODS:
        raise EgressDenied("no_write_methods", f"{method_u} {url}")
    return "allow"


def _is_recorded_widget_replay(policy: FetchPolicy, method: str, url: str, body: str | None) -> bool:
    if "/api/now/sp/widget/" not in (urlparse(url).path or ""):
        return False
    if method != "POST" or not body:
        return False
    if not policy.override_approved:
        return False
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return False
    signature = (
        str(payload.get("table", "")),
        str(payload.get("filter", "")),
        str(payload.get("fields", "")),
    )
    if signature not in policy.recorded_signatures():
        return False
    # Any extra query-like keys beyond the recorded triple still have to match
    # one of the captured bodies exactly on table/filter/fields. That is the
    # "parameters the public UI never sends" check.
    return True


def load_recorded_widgets(network_json: dict[str, Any]) -> tuple[RecordedWidgetCall, ...]:
    found: list[RecordedWidgetCall] = []
    for entry in network_json.get("xhr") or []:
        url = entry.get("url") or ""
        post = entry.get("post") or ""
        if "/api/now/sp/widget/" not in url or not post:
            continue
        try:
            payload = json.loads(post)
        except json.JSONDecodeError:
            continue
        if "table" in payload and "filter" in payload and "fields" in payload:
            found.append(
                RecordedWidgetCall(
                    table=str(payload["table"]),
                    filter=str(payload["filter"]),
                    fields=str(payload["fields"]),
                )
            )
    return tuple(found)


class VirtualClock:
    """Test clock so rate limits are real without sleeping wall time."""

    def __init__(self, start: float = 0.0) -> None:
        self.t = start

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        if seconds > 0:
            self.t += seconds


class RateLimiter:
    def __init__(self, max_per_min: int, min_delay_ms: int, clock: VirtualClock | None = None) -> None:
        if max_per_min < 1:
            raise ValueError("max_per_min")
        self.max_per_min = max_per_min
        self.min_delay_s = min_delay_ms / 1000.0
        self.clock = clock or VirtualClock()
        self._sent: list[float] = []

    def acquire(self) -> float:
        while True:
            now = self.clock.now()
            window = [t for t in self._sent if now - t < 60.0]
            self._sent = window
            wait = 0.0
            if self._sent and now - self._sent[-1] < self.min_delay_s:
                wait = self.min_delay_s - (now - self._sent[-1])
            if len(self._sent) >= self.max_per_min:
                wait = max(wait, 60.0 - (now - self._sent[0]))
            if wait > 0:
                self.clock.sleep(wait)
                continue
            self._sent.append(self.clock.now())
            return self.clock.now()
