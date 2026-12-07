"""Regressions from the live FCC run after the connector PR merged.

The 400 body and the ICFS home document were captured from the public endpoints.
The 429 header names match that API; Retry-After is the value the client must honor.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from sqlalchemy import text

from regintel.config import load_settings, repo_root
from regintel.connectors.ecfs_paging import (
    EcfsPageError,
    backoff_seconds,
    date_window_param,
    decode_ecfs_response,
    parse_retry_after,
)
from regintel.connectors.icfs_page import (
    looks_like_js_shell,
    parse_icfs_page,
    received_from_file_number,
    select_file_numbers,
)
from regintel.connectors.spec_loader import find_spec, load_specs
from regintel.fetch.browser import BrowserBlocked, PublicUiBrowser, icfs_limiter
from regintel.fetch.guard import VirtualClock
from regintel.fetch.http import FetchResponse, payload_byte_count
from regintel.fetch.store import ObjectStore
from regintel.ingest.canonical import (
    ensure_raw_object,
    insert_provenance,
    insert_source_record,
    insert_source_record_ex,
)
from regintel.runtime.onboard import onboard_target
from regintel.runtime.pipelines import _ingest_run, _proceeding, ecfs_fetch_policy, ingest_ecfs_live
from regintel.runtime.platform import seed_platform
from regintel.workflow.engine import create_request, create_run

ROOT = repo_root()
FIXTURES = ROOT / "tests" / "fixtures"
SHELL = (FIXTURES / "icfs_home_shell.html").read_bytes()
FORMAT_ERROR = (FIXTURES / "ecfs_400_failed_to_get_filing.txt").read_bytes()
RATE_LIMIT = json.loads((FIXTURES / "ecfs_429_headers.json").read_text(encoding="utf-8"))


def _live_settings(**overrides):
    base = dict(live_http=True, history_mode="sample", allow_demo_key=True, ecfs_min_interval_s=0)
    base.update(overrides)
    return replace(load_settings(), **base)


def _filing(submission_id: str) -> dict:
    return {
        "id_submission": submission_id,
        "express_comment": 0,
        "submissiontype": {"short": "COMMENT"},
        "date_disseminated": "2024-02-01T00:00:00.000Z",
        "date_received": "2024-02-01T00:00:00.000Z",
        "filers": [{"name": "Example Civic Group"}],
        "proceedings": [{"name": "23-320", "id_proceeding": 1, "description": "Open Internet"}],
        "documents": [],
    }


def _page(total: str, submission_id: str) -> FetchResponse:
    body = json.dumps({"filing": [_filing(submission_id)]}).encode()
    return FetchResponse(200, {"total": total, "content-type": "application/json"}, body, "")


def test_ecfs_date_window_is_millisecond_utc_and_400_is_not_retried(db, monkeypatch):
    monkeypatch.setenv("FCC_API_DATA_GOV_KEY", "test-key-not-demo")
    start = datetime(2023, 9, 1, tzinfo=UTC)
    end = datetime(2023, 9, 2, tzinfo=UTC)
    assert date_window_param(start, end) == (
        "[gte]2023-09-01T00:00:00.000Z[lt]2023-09-02T00:00:00.000Z"
    )
    assert FORMAT_ERROR == b"Failed to get filing"
    with pytest.raises(EcfsPageError) as caught:
        decode_ecfs_response(400, {"content-type": "text/html; charset=utf-8"}, FORMAT_ERROR)
    assert caught.value.format_error is True
    assert caught.value.retryable is False

    calls: list[str] = []

    def transport(url: str) -> FetchResponse:
        calls.append(url)
        return FetchResponse(400, {"content-type": "text/html; charset=utf-8"}, FORMAT_ERROR, url)

    settings = _live_settings(ecfs_min_interval_s=0)
    with pytest.raises(EcfsPageError) as raised:
        onboard_target(
            db, "ecfs.docket.23-320", settings=settings, confirm_sample_backfill=True, transport=transport
        )
    assert raised.value.format_error is True
    assert len(calls) == 1
    assert ".000Z" in calls[0]
    assert "T00:00:00[lt]" not in calls[0]
    frozen = db.execute(
        text("SELECT cursor->>'frozen_end' FROM workflow.backfill_checkpoint")
    ).scalar_one()
    with pytest.raises(EcfsPageError):
        onboard_target(
            db, "ecfs.docket.23-320", settings=settings, confirm_sample_backfill=True, transport=transport
        )
    assert len(calls) == 2
    again = db.execute(
        text("SELECT cursor->>'frozen_end' FROM workflow.backfill_checkpoint")
    ).scalar_one()
    assert again == frozen


def test_ecfs_429_honors_retry_after_and_logs_backoff(db, monkeypatch):
    monkeypatch.setenv("FCC_API_DATA_GOV_KEY", "test-key-not-demo")
    headers = RATE_LIMIT["headers"]
    assert headers["x-ratelimit-limit"] == "500"
    assert parse_retry_after(headers) == 12
    assert backoff_seconds(0, None) == 7.2
    assert backoff_seconds(1, None) == 14.4
    assert backoff_seconds(2, 12) == 12
    waited: list[float] = []
    state = {"n": 0}

    def transport(url: str) -> FetchResponse:
        state["n"] += 1
        if state["n"] == 1:
            return FetchResponse(429, dict(headers), b"", url)
        return _page("1", "live-429")

    def sleep(seconds: float) -> None:
        waited.append(seconds)

    settings = _live_settings(ecfs_min_interval_s=8.5)
    specs = load_specs(settings.specs_dir)
    spec = find_spec("ecfs.docket.23-320", specs)
    platform = seed_platform(db, specs)
    request_id = create_request(
        db,
        target_ref="fcc.ecfs/ecfs.docket.23-320",
        idempotency_key="onboard:ecfs-429",
        history_mode="sample",
        requested_by="test",
    )
    run_id = create_run(
        db,
        request_id=request_id,
        source_id=platform.sources["fcc.ecfs"],
        scope_key="ecfs.docket.23-320",
        idempotency_key="run:ecfs-429",
    )
    detail = ingest_ecfs_live(
        db,
        settings,
        platform,
        spec,
        ObjectStore("file:///tmp/regintel-objects"),
        run_id,
        ecfs_fetch_policy(spec),
        transport,
        sleep=sleep,
        now=lambda: datetime(2024, 1, 2, tzinfo=UTC),
    )
    assert detail["filings"] == 1
    assert waited
    assert waited[0] == pytest.approx(12, abs=0.5)
    logged = db.execute(
        text(
            """
            SELECT detail FROM audit.event
             WHERE action = 'fetch.backoff'
             ORDER BY audit_id
            """
        )
    ).scalar_one()
    assert logged["seconds"] == 12
    assert logged["status"] == 429
    assert logged["retry_after"] == 12


def _query(url: str) -> dict[str, str]:
    from urllib.parse import parse_qs, urlparse

    return {key: values[0] for key, values in parse_qs(urlparse(url).query).items()}


def test_ecfs_windows_resume_from_checkpoint_and_commit_per_page(db, monkeypatch):
    monkeypatch.setenv("FCC_API_DATA_GOV_KEY", "test-key-not-demo")
    calls: list[str] = []
    crashed = {"done": False}

    def transport(url: str) -> FetchResponse:
        calls.append(url)
        query = _query(url)
        if query.get("limit") == "1":
            return FetchResponse(200, {"total": "150"}, b'{"filing":[]}', url)
        if query.get("offset") == "100":
            if not crashed["done"]:
                crashed["done"] = True
                raise RuntimeError("crash after the first page")
            return _page("150", "page-2")
        return _page("150", "page-1")

    settings = _live_settings()
    frozen_at = datetime(2024, 6, 1, tzinfo=UTC)
    with pytest.raises(RuntimeError, match="crash after the first page"):
        specs = load_specs(settings.specs_dir)
        spec = find_spec("ecfs.docket.23-320", specs)
        platform = seed_platform(db, specs)
        request_id = create_request(
            db,
            target_ref="fcc.ecfs/ecfs.docket.23-320",
            idempotency_key="onboard:ecfs-resume",
            history_mode="sample",
            requested_by="test",
        )
        run_id = create_run(
            db,
            request_id=request_id,
            source_id=platform.sources["fcc.ecfs"],
            scope_key="ecfs.docket.23-320",
            idempotency_key="run:ecfs-resume",
        )
        ingest_ecfs_live(
            db,
            settings,
            platform,
            spec,
            ObjectStore("file:///tmp/regintel-objects"),
            run_id,
            ecfs_fetch_policy(spec),
            transport,
            now=lambda: frozen_at,
        )

    cursor = db.execute(
        text("SELECT cursor, records_done, status FROM workflow.backfill_checkpoint")
    ).mappings().one()
    saved = cursor["cursor"]
    assert saved["frozen_end"] == "2024-06-01T00:00:00.000Z"
    assert saved["windows"][0]["next_offset"] == 100
    assert cursor["records_done"] == 1
    assert cursor["status"] == "running"
    assert len([url for url in calls if _query(url).get("limit") == "100" and _query(url).get("offset") == "0"]) == 1
    raw_after_first = db.execute(text("SELECT count(*) FROM raw.raw_object")).scalar_one()
    assert raw_after_first >= 1

    later = datetime(2026, 12, 6, tzinfo=UTC)
    specs = load_specs(settings.specs_dir)
    spec = find_spec("ecfs.docket.23-320", specs)
    platform = seed_platform(db, specs)
    run_id = db.execute(text("SELECT run_id FROM workflow.workflow_run")).scalar_one()
    detail = ingest_ecfs_live(
        db,
        settings,
        platform,
        spec,
        ObjectStore("file:///tmp/regintel-objects"),
        run_id,
        ecfs_fetch_policy(spec),
        transport,
        now=lambda: later,
    )
    assert detail["frozen_end"] == "2024-06-01T00:00:00.000Z"
    assert detail["filings"] == 2
    page_urls = [url for url in calls if _query(url).get("limit") == "100"]
    assert len([url for url in page_urls if _query(url).get("offset") == "0"]) == 1
    assert any(_query(url).get("offset") == "100" for url in page_urls)
    assert db.execute(text("SELECT count(*) FROM raw.raw_object")).scalar_one() >= raw_after_first + 1


def test_completed_live_onboard_still_fetches_a_delta(db, monkeypatch):
    monkeypatch.setenv("FCC_API_DATA_GOV_KEY", "test-key-not-demo")
    calls: list[str] = []

    def transport(url: str) -> FetchResponse:
        calls.append(url)
        if "publicapi.fcc.gov" in url:
            return _page("1", "delta-filing")
        raise AssertionError(url)

    settings = _live_settings()
    first = onboard_target(
        db, "ecfs.docket.23-320", settings=settings, confirm_sample_backfill=True, transport=transport
    )
    assert first.status == "completed"
    assert first.detail.get("resumed") != "already_completed"
    after_first = len(calls)
    assert after_first >= 1
    second = onboard_target(
        db, "ecfs.docket.23-320", settings=settings, confirm_sample_backfill=True, transport=transport
    )
    assert second.status == "completed"
    assert second.detail.get("resumed") != "already_completed"
    assert second.detail.get("delta") is True
    assert len(calls) > after_first


def test_fixture_completed_run_stays_idempotent(db):
    settings = load_settings()
    assert settings.live_http is False
    first = onboard_target(db, "ecfs.docket.23-320", settings=settings, confirm_sample_backfill=True)
    assert first.status == "completed"
    second = onboard_target(db, "ecfs.docket.23-320", settings=settings, confirm_sample_backfill=True)
    assert second.detail.get("resumed") == "already_completed"


def test_icfs_recorded_shell_has_no_file_numbers_until_the_ui_renders(db):
    assert len(SHELL) > 180_000
    shell_text = SHELL.decode("utf-8", "replace")
    assert "SAT-" not in shell_text
    assert looks_like_js_shell(shell_text) is True
    assert parse_icfs_page(shell_text)["file_numbers"] == []

    urls: list[str] = []

    def transport(url: str) -> FetchResponse:
        urls.append(url)
        return FetchResponse(200, {"content-type": "text/html"}, SHELL, url)

    result = onboard_target(
        db,
        "icfs.sat",
        settings=_live_settings(),
        confirm_sample_backfill=True,
        transport=transport,
    )
    assert result.detail["shell"] is True
    assert result.detail["applications"] == []
    assert urls
    assert all("/api/now/table" not in url and "list.do" not in url for url in urls)
    logged = db.execute(
        text("SELECT count(*) FROM audit.event WHERE action = 'fetch.logged'")
    ).scalar_one()
    assert logged >= 1


def test_icfs_browser_paces_logs_and_stops_on_captcha_or_403():
    clock = VirtualClock()
    logs: list[dict] = []

    def render(url: str):
        return (
            200,
            b"<html>SAT-LOA-20260101-00001</html>",
            [{"url": url + "&asset=app.js", "method": "GET", "status": 200, "byte_size": 12}],
        )

    browser = PublicUiBrowser(render=render, limiter=icfs_limiter(clock), log=logs.append)
    for index in range(7):
        browser.open(f"https://fccprod.servicenowservices.com/icfs?id=ibfs_home&n={index}")
    assert clock.t >= 60
    assert len(browser.navigations) == 7
    assert len(logs) == 14
    assert all(entry["method"] == "GET" for entry in logs)

    captcha_calls = {"n": 0}

    def captcha(url: str):
        captcha_calls["n"] += 1
        return 200, b"<div class='g-recaptcha'></div>", []

    blocked = PublicUiBrowser(render=captcha, limiter=icfs_limiter(VirtualClock()), log=lambda _req: None)
    with pytest.raises(BrowserBlocked) as captcha_error:
        blocked.open("https://fccprod.servicenowservices.com/icfs?id=ibfs_home")
    assert captcha_error.value.reason == "captcha"
    assert captcha_calls["n"] == 1

    def forbidden(url: str):
        return 403, b"no", []

    denied = PublicUiBrowser(render=forbidden, limiter=icfs_limiter(VirtualClock()), log=lambda _req: None)
    with pytest.raises(BrowserBlocked) as forbidden_error:
        denied.open("https://fccprod.servicenowservices.com/icfs?id=ibfs_application_summary&number=SAT-LOA-20260101-00001")
    assert forbidden_error.value.reason == "403"

    def unused(url: str):
        raise AssertionError(url)

    crafted = PublicUiBrowser(render=unused, limiter=icfs_limiter(VirtualClock()), log=lambda _req: None)
    with pytest.raises(BrowserBlocked) as crafted_error:
        crafted.open("https://fccprod.servicenowservices.com/api/now/table/sys_user")
    assert crafted_error.value.reason == "crafted_query"


def test_exhibit_download_logs_actual_byte_count(db):
    body = b"exhibit-bytes-not-empty-0123456789"
    assert payload_byte_count(body, {"content-length": "0"}) == len(body)
    assert payload_byte_count(body, {"content-length": "0"}) != 0
    home = (
        '<a href="?id=ibfs_application_summary&amp;number=SAT-STA-20260101-00001">'
        "SAT-STA-20260101-00001</a>\n"
        "Applicant: Example Civic Group\n"
    )
    summary = home + "https://api-prod.fcc.gov/icfs-attachment/exp/api/v1/abc123\n"

    def transport(url: str) -> FetchResponse:
        if "icfs-attachment" in url:
            return FetchResponse(200, {"content-length": "0"}, body, url)
        if "ibfs_application_summary" in url:
            return FetchResponse(200, {"content-type": "text/html"}, summary.encode(), url)
        return FetchResponse(200, {"content-type": "text/html"}, home.encode(), url)

    result = onboard_target(
        db, "icfs.sat", settings=_live_settings(), confirm_sample_backfill=True, transport=transport
    )
    assert result.detail["applications"] == ["SAT-STA-20260101-00001"]
    stored = db.execute(
        text(
            """
            SELECT response_headers FROM raw.fetch
             WHERE url LIKE '%icfs-attachment%'
            """
        )
    ).scalar_one()
    assert stored["byte_size"] == len(body)
    detail = db.execute(
        text(
            """
            SELECT detail FROM audit.event
             WHERE action = 'fetch.logged' AND subject LIKE '%icfs-attachment%'
            """
        )
    ).scalar_one()
    assert detail["bytes"] == len(body)


RENDERED_APPLICANT = """
<dt>Applicant Info</dt>
<dd>
<div ng-repeat="info in c.data.summary.applicant_info track by $index" class="ng-binding">
 Astranis Projects USA LLC<br>
</div>
<a href="?id=ibfs_frn_summary&amp;number=0032990756">0032990756</a>
</dd>
"""


def test_icfs_sat_scope_legacy_numbers_and_rendered_applicant():
    def linked(number: str) -> str:
        return f'<a href="?id=ibfs_application_summary&amp;number={number}">{number}</a>'

    page = " ".join(
        linked(number)
        for number in (
            "SES-STA-20261130-03136",
            "SAT-LOA-20261119-00459",
            "ITC-STA-20260101-00011",
            "SCL-STA-20260102-00003",
            "SAT-STA-INTR2001-00695",
        )
    )
    page += " The narrative mentions SAT-LOC-20260108-00016, which is not a link."
    numbers = parse_icfs_page(page)["file_numbers"]
    assert "SAT-LOC-20260108-00016" not in numbers
    sat, counts = select_file_numbers(numbers, "SAT")
    assert counts == {"SES": 1, "SAT": 2, "ITC": 1, "SCL": 1}
    assert sat == ["SAT-LOA-20261119-00459", "SAT-STA-INTR2001-00695"]
    legacy = "SAT-STA-INTR2001-00695"
    assert legacy in parse_icfs_page(linked(legacy))["file_numbers"]
    assert received_from_file_number(legacy) == datetime(2001, 1, 1, tzinfo=UTC)
    assert received_from_file_number("SAT-LOA-20261119-00459") == datetime(2026, 11, 19, tzinfo=UTC)
    parsed = parse_icfs_page(RENDERED_APPLICANT)
    assert parsed["applicant_name"] == "Astranis Projects USA LLC"
    assert parsed["frn"] == "0032990756"


def test_portal_crawl_does_not_reopen_a_stored_file_number(db):
    seen: list[str] = []
    home = (
        '<a href="?id=ibfs_application_summary&amp;number=SAT-STA-20260101-00001">'
        "SAT-STA-20260101-00001</a>\nApplicant: Example Civic Group\n"
    )

    def transport(url: str) -> FetchResponse:
        seen.append(url)
        return FetchResponse(200, {"content-type": "text/html"}, home.encode(), url)

    first = onboard_target(
        db, "icfs.sat", settings=_live_settings(), confirm_sample_backfill=True, transport=transport
    )
    assert first.detail["applications"] == ["SAT-STA-20260101-00001"]
    assert sum("ibfs_application_summary" in url for url in seen) == 1
    second = onboard_target(
        db, "icfs.sat", settings=_live_settings(), confirm_sample_backfill=True, transport=transport
    )
    assert second.detail["applications"] == []
    assert second.detail["skipped"] == ["SAT-STA-20260101-00001"]
    assert sum("ibfs_application_summary" in url for url in seen) == 1
    assert all("/api/now/table" not in url and "list.do" not in url for url in seen)


def test_live_icfs_stores_sat_only_and_leaves_a_blank_applicant_blank(db):
    home = " ".join(
        f'<a href="?id=ibfs_application_summary&amp;number={number}">{number}</a>'
        for number in (
            "SES-STA-20261130-03136",
            "SAT-STA-INTR2001-00695",
            "ITC-STA-20260101-00011",
            "SCL-STA-20260102-00003",
        )
    )
    seen: list[str] = []

    def transport(url: str) -> FetchResponse:
        seen.append(url)
        if "ibfs_application_summary" in url:
            return FetchResponse(200, {"content-type": "text/html"}, RENDERED_APPLICANT.encode(), url)
        return FetchResponse(200, {"content-type": "text/html"}, home.encode(), url)

    result = onboard_target(
        db, "icfs.sat", settings=_live_settings(), confirm_sample_backfill=True, transport=transport
    )
    assert result.detail["applications"] == ["SAT-STA-INTR2001-00695"]
    assert all("SES-" not in url and "ITC-" not in url and "SCL-" not in url for url in seen)
    name = db.execute(
        text("SELECT display_name FROM canonical.party_v WHERE superseded_at IS NULL")
    ).scalar_one()
    assert name == "Astranis Projects USA LLC"
    gaps = db.execute(text("SELECT gaps::text FROM quality.coverage_report")).scalars().all()
    assert any("SES 1" in gap and "ITC 1" in gap and "SCL 1" in gap for gap in gaps)

    # A second scope run is a new live delta. This page has a file number and no applicant.
    blank = (
        '<a href="?id=ibfs_application_summary&amp;number=SAT-LOA-20261119-00459">'
        "SAT-LOA-20261119-00459</a>"
    )

    def blank_transport(url: str) -> FetchResponse:
        if "ibfs_application_summary" in url:
            return FetchResponse(
                200,
                {"content-type": "text/html"},
                b"<html>Related Filings SAT-LOA-20261119-00459</html>",
                url,
            )
        return FetchResponse(200, {"content-type": "text/html"}, blank.encode(), url)

    second = onboard_target(
        db, "icfs.sat", settings=_live_settings(), confirm_sample_backfill=True, transport=blank_transport
    )
    assert second.detail["applications"] == ["SAT-LOA-20261119-00459"]
    unknown = db.execute(
        text("SELECT count(*) FROM canonical.party_v WHERE display_name = 'unknown'")
    ).scalar_one()
    assert unknown == 0
    notes = db.execute(text("SELECT gaps::text FROM quality.coverage_report")).scalars().all()
    assert any("applicant name missing" in note for note in notes)


def test_resume_provenance_uses_the_existing_source_record(db):
    platform = seed_platform(db)
    request_id = create_request(
        db,
        target_ref="fcc.ecfs/ecfs.docket.23-320",
        idempotency_key="onboard:provenance",
        history_mode="sample",
        requested_by="test",
    )
    run_id = create_run(
        db,
        request_id=request_id,
        source_id=platform.sources["fcc.ecfs"],
        scope_key="ecfs.docket.23-320",
        idempotency_key="run:provenance",
    )
    ingest_id = _ingest_run(db, platform.versions["ecfs.docket.23-320"], run_id)
    raw = json.dumps({"name": "23-320"})
    ensure_raw_object(db, "c" * 64, "memory://provenance", 2, "application/json")
    record_id, created = insert_source_record_ex(
        db,
        source_id=platform.sources["fcc.ecfs"],
        ingest_run_id=ingest_id,
        raw_sha="c" * 64,
        locator={"json_pointer": "/proceeding/23-320"},
        record_type="proceeding",
        natural_key="docket:23-320",
        raw=raw,
    )
    assert created is True
    again, created_again = insert_source_record_ex(
        db,
        source_id=platform.sources["fcc.ecfs"],
        ingest_run_id=ingest_id,
        raw_sha="c" * 64,
        locator={"json_pointer": "/proceeding/23-320"},
        record_type="proceeding",
        natural_key="docket:23-320",
        raw=raw,
    )
    assert created_again is False
    assert again == record_id
    assert (
        insert_source_record(
            db,
            source_id=platform.sources["fcc.ecfs"],
            ingest_run_id=ingest_id,
            raw_sha="c" * 64,
            locator={"json_pointer": "/proceeding/23-320"},
            record_type="proceeding",
            natural_key="docket:23-320",
            raw=raw,
        )
        is None
    )
    # The source row exists and the canonical proceeding does not. Provenance must
    # reuse that id instead of writing NULL.
    _proceeding(
        db,
        platform,
        {"name": "23-320", "id_proceeding": 1, "description": "Open Internet"},
        "c" * 64,
        ingest_id,
    )
    stored = db.execute(
        text(
            """
            SELECT source_record_id FROM evidence.provenance
             WHERE source_identifier = 'docket:23-320'
            """
        )
    ).scalar_one()
    assert stored == record_id
    insert_provenance(
        db,
        source_id=platform.sources["fcc.ecfs"],
        source_record_id=again,
        method="template_rest",
        source_identifier="ecfs:resume-check",
        integration_version_id=platform.versions["ecfs.docket.23-320"],
    )


def test_ecfs_commit_every_keeps_rows_written_before_a_crash(db, monkeypatch):
    monkeypatch.setenv("FCC_API_DATA_GOV_KEY", "test-key-not-demo")
    assert load_settings().ecfs_commit_every == 2000

    def transport(url: str) -> FetchResponse:
        query = _query(url)
        if query.get("limit") == "1":
            return FetchResponse(200, {"total": "2"}, b'{"filing":[]}', url)
        body = json.dumps(
            {
                "filing": [
                    _filing("kept-1"),
                    {
                        "express_comment": 0,
                        "proceedings": [{"name": "23-320", "id_proceeding": 1, "description": "Open Internet"}],
                    },
                ]
            }
        ).encode()
        return FetchResponse(200, {"total": "2", "content-type": "application/json"}, body, url)

    settings = _live_settings(ecfs_commit_every=1)
    specs = load_specs(settings.specs_dir)
    spec = find_spec("ecfs.docket.23-320", specs)
    platform = seed_platform(db, specs)
    request_id = create_request(
        db,
        target_ref="fcc.ecfs/ecfs.docket.23-320",
        idempotency_key="onboard:commit-every",
        history_mode="sample",
        requested_by="test",
    )
    run_id = create_run(
        db,
        request_id=request_id,
        source_id=platform.sources["fcc.ecfs"],
        scope_key="ecfs.docket.23-320",
        idempotency_key="run:commit-every",
    )
    with pytest.raises(KeyError):
        ingest_ecfs_live(
            db,
            settings,
            platform,
            spec,
            ObjectStore("file:///tmp/regintel-objects"),
            run_id,
            ecfs_fetch_policy(spec),
            transport,
            now=lambda: datetime(2024, 6, 1, tzinfo=UTC),
        )
    from sqlalchemy.orm import Session

    other = Session(db.get_bind())
    try:
        kept = other.execute(
            text("SELECT count(*) FROM canonical.identifier WHERE value = 'kept-1'")
        ).scalar_one()
    finally:
        other.close()
    assert kept == 1


def test_admin_dsn_defaults_to_port_5432_and_reads_env(monkeypatch):
    import conftest

    monkeypatch.delenv("REGINTEL_ADMIN_DSN", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert conftest.admin_dsn() == "postgresql://regintel:regintel@127.0.0.1:5432/regintel"
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql+psycopg://regintel:regintel@127.0.0.1:5433/regintel_test",
    )
    assert conftest.admin_dsn() == "postgresql://regintel:regintel@127.0.0.1:5433/regintel"
    assert conftest.psql_dsn().endswith("@127.0.0.1:5433/regintel_test")
    monkeypatch.setenv("REGINTEL_ADMIN_DSN", "postgresql://regintel:regintel@127.0.0.1:5433/regintel")
    assert conftest.admin_dsn() == "postgresql://regintel:regintel@127.0.0.1:5433/regintel"
