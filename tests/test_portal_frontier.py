"""Skipped portal records do not consume --limit and still grow the frontier."""

from __future__ import annotations

import json

from regintel.config import load_settings
from regintel.connectors.icfs_page import parse_icfs_record
from regintel.connectors.spec_loader import find_spec, load_specs
from regintel.connectors.templates.portal_crawl import crawl_portal, profile_from_spec
from regintel.fetch.http import FetchResponse
from regintel.fetch.store import store_for
from regintel.ingest.canonical import ensure_raw_object, insert_source_record_ex, sha256_text
from regintel.runtime.icfs_ingest import _persist_icfs, icfs_fetch_policy
from regintel.runtime.ingest_shared import _ingest_run
from regintel.runtime.platform import ensure_scope, seed_platform
from regintel.workflow.engine import create_request, create_run

_STORED = (
    "SAT-LOA-20260101-00011",
    "SAT-LOA-20260101-00012",
    "SAT-LOA-20260101-00013",
)
_NEW = "SAT-LOA-20260101-00014"
_UNMAPPED = "SAT-LOA-20260101-00015"


def _capture(number: str, links: list[str]) -> dict:
    pairs = [
        [number, f"https://fccprod.servicenowservices.com/icfs?id=ibfs_application_summary&number={number}"],
        ["0032990756", "https://fccprod.servicenowservices.com/icfs?id=ibfs_frn_summary&number=0032990756"],
    ]
    for other in links:
        href = f"https://fccprod.servicenowservices.com/icfs?id=ibfs_application_summary&number={other}"
        pairs.append([other, href])
    return {
        "url": pairs[0][1],
        "applicant_name": "Example Carrier",
        "links": pairs,
        "exhibits": {"narrative.pdf": "https://api-prod.fcc.gov/icfs-attachment/exp/api/v1/abc123def"},
    }


def _run(db, scope: str, source_id, key: str):
    return create_run(
        db,
        request_id=create_request(
            db,
            target_ref=f"fcc.icfs/{scope}",
            idempotency_key=f"portal-{key}",
            history_mode="full_history",
            requested_by="test",
        ),
        source_id=source_id,
        scope_key=scope,
        idempotency_key=f"portal-run-{key}",
    )


def _prepare(db):
    settings = load_settings()
    spec = find_spec("fcc.icfs:service=sat", load_specs(settings.specs_dir))
    platform = ensure_scope(db, seed_platform(db, load_specs(settings.specs_dir)), spec)
    store = store_for(settings)
    source_id = platform.sources[spec["source"]["key"]]
    run_id = _run(db, spec["scope"]["key"], source_id, "frontier")
    ingest_id = _ingest_run(db, platform.versions[spec["scope"]["key"]], run_id)
    return settings, spec, platform, store, source_id, run_id, ingest_id


def test_json_capture_keeps_applicant_frn_and_links():
    parsed = parse_icfs_record(json.dumps(_capture(_STORED[2], [_NEW])), "")
    assert parsed["file_number"] == _STORED[2]
    assert parsed["applicant_name"] == "Example Carrier"
    assert parsed["frn"] == "0032990756"
    assert _NEW in parsed["file_numbers"]
    assert parsed["exhibits"][0]["url"].endswith("abc123def")


def test_skips_do_not_consume_limit_and_expand_from_stored_captures(db):
    settings, spec, platform, store, source_id, run_id, ingest_id = _prepare(db)
    links = {number: [] for number in _STORED}
    links[_STORED[2]] = [_NEW]
    for number in _STORED:
        payload = _capture(number, links[number])
        raw = json.dumps(payload).encode()
        parsed = parse_icfs_record(raw.decode(), payload["url"])
        parsed["file_number"] = number
        _persist_icfs(db, platform, spec, ingest_id, parsed, raw, store=store)

    opened: list[str] = []

    def transport(url: str) -> FetchResponse:
        opened.append(url)
        if "ibfs_home" in url:
            body = "\n".join(
                f'<a href="?id=ibfs_application_summary&amp;number={number}">{number}</a>'
                for number in _STORED
            ).encode()
            return FetchResponse(200, {"content-type": "text/html"}, body, url)
        assert _NEW in url, url
        page = f"Applicant: New Carrier\n{_NEW}\n".encode()
        return FetchResponse(200, {"content-type": "text/html"}, page, url)

    result = crawl_portal(
        db,
        settings,
        platform,
        store,
        run_id,
        icfs_fetch_policy(spec, (), True),
        transport,
        profile=profile_from_spec(spec),
        persist=lambda ingest_id, parsed, raw: _persist_icfs(
            db, platform, spec, ingest_id, parsed, raw, store=store
        ),
        limit=1,
    )
    assert result["skipped"] == list(_STORED)
    assert result["applications"] == [_NEW]
    assert not any(number in url for url in opened for number in _STORED)
    assert any(_NEW in url for url in opened)


def test_unmapped_raw_row_is_not_skipped(db):
    settings, spec, platform, store, source_id, run_id, ingest_id = _prepare(db)
    digest = sha256_text(_UNMAPPED)
    ensure_raw_object(db, digest, f"memory://{digest}", len(_UNMAPPED), "text/plain")
    insert_source_record_ex(
        db,
        source_id=source_id,
        ingest_run_id=ingest_id,
        raw_sha=digest,
        locator={"url": _UNMAPPED},
        record_type="application",
        natural_key=f"icfs:{_UNMAPPED}",
        raw=_UNMAPPED,
    )
    opened: list[str] = []

    def transport(url: str) -> FetchResponse:
        opened.append(url)
        if "ibfs_home" in url:
            body = (
                f'<a href="?id=ibfs_application_summary&amp;number={_UNMAPPED}">{_UNMAPPED}</a>'
            ).encode()
            return FetchResponse(200, {"content-type": "text/html"}, body, url)
        assert _UNMAPPED in url
        page = f"Applicant: Mapped Later\n{_UNMAPPED}\n".encode()
        return FetchResponse(200, {"content-type": "text/html"}, page, url)

    result = crawl_portal(
        db,
        settings,
        platform,
        store,
        run_id,
        icfs_fetch_policy(spec, (), True),
        transport,
        profile=profile_from_spec(spec),
        persist=lambda ingest_id, parsed, raw: _persist_icfs(
            db, platform, spec, ingest_id, parsed, raw, store=store
        ),
        limit=1,
    )
    assert result["skipped"] == []
    assert result["applications"] == [_UNMAPPED]
    assert any(_UNMAPPED in url for url in opened)


def test_incomplete_capture_is_not_stored_and_can_be_retried(db):
    from sqlalchemy import text

    settings, spec, platform, store, source_id, run_id, ingest_id = _prepare(db)
    number = "SAT-LOA-20260101-00021"
    assert profile_from_spec(spec).ready_selector == "text=Related Filings"
    state = {"shell": True}

    def transport(url: str) -> FetchResponse:
        if "ibfs_home" in url:
            body = f'<a href="?id=ibfs_application_summary&amp;number={number}">{number}</a>'.encode()
            return FetchResponse(200, {"content-type": "text/html"}, body, url)
        if state["shell"]:
            body = f"<html><script>servicenow</script>{number}</html>".encode()
        else:
            body = f"Applicant: Example Carrier\n{number}\n".encode()
        return FetchResponse(200, {"content-type": "text/html"}, body, url)

    def persist(ingest_id, parsed, raw):
        return _persist_icfs(db, platform, spec, ingest_id, parsed, raw, store=store)

    policy = icfs_fetch_policy(spec, (), True)
    first = crawl_portal(
        db, settings, platform, store, run_id, policy, transport,
        profile=profile_from_spec(spec), persist=persist, limit=1,
    )
    assert first["applications"] == []
    stored = db.execute(
        text("SELECT count(*) FROM raw.source_record WHERE natural_key = :key"),
        {"key": f"icfs:{number}"},
    ).scalar_one()
    assert stored == 0
    state["shell"] = False
    second = crawl_portal(
        db, settings, platform, store, run_id, policy, transport,
        profile=profile_from_spec(spec), persist=persist, limit=1,
    )
    assert second["applications"] == [number]


def test_a_missing_portal_number_is_not_opened_again(db):
    from sqlalchemy import text

    from regintel.connectors.icfs_page import portal_record_missing

    assert portal_record_missing("No records found", {"applicant_name": "", "exhibits": []})
    assert not portal_record_missing(
        "No records found", {"applicant_name": "Example Carrier", "exhibits": []}
    )
    settings, spec, platform, store, _source_id, run_id, _ingest_id = _prepare(db)
    number = "SAT-LOA-20260101-00099"
    opened: list[str] = []

    def transport(url: str) -> FetchResponse:
        opened.append(url)
        if "ibfs_home" in url:
            body = f'<a href="?id=ibfs_application_summary&amp;number={number}">{number}</a>'
            return FetchResponse(200, {"content-type": "text/html"}, body.encode(), url)
        return FetchResponse(200, {"content-type": "text/html"}, f"No records found for {number}".encode(), url)

    def persist(ingest_id, parsed, raw):
        raise AssertionError("a missing number is not stored as a filing")

    policy = icfs_fetch_policy(spec, (), True)
    profile = profile_from_spec(spec)
    first = crawl_portal(
        db, settings, platform, store, run_id, policy, transport,
        profile=profile, persist=persist, limit=1,
    )
    assert first["applications"] == []
    assert any(number in url for url in opened)
    outcome = db.execute(
        text("SELECT locator->>'outcome' FROM raw.source_record WHERE natural_key = :key"),
        {"key": f"icfs:{number}"},
    ).scalar_one()
    assert outcome == "not_found"
    opened.clear()
    second = crawl_portal(
        db, settings, platform, store, run_id, policy, transport,
        profile=profile, persist=persist, limit=1,
    )
    assert second["skipped"] == [number]
    assert not any(number in url for url in opened)


def test_an_empty_capture_is_opened_again_from_the_recapture_list(db):
    settings, spec, platform, store, _source_id, run_id, _ingest_id = _prepare(db)
    number = "SAT-LOA-20260101-00031"
    phase = {"home": "link"}
    opened: list[str] = []

    def transport(url: str) -> FetchResponse:
        opened.append(url)
        if "ibfs_home" in url:
            if phase["home"] == "link":
                body = f'<a href="?id=ibfs_application_summary&amp;number={number}">{number}</a>'
            else:
                body = "Home"
            return FetchResponse(200, {"content-type": "text/html"}, body.encode(), url)
        return FetchResponse(200, {"content-type": "text/html"}, b"<html>Related Filings</html>", url)

    policy = icfs_fetch_policy(spec, (), True)
    profile = profile_from_spec(spec)

    def persist(ingest_id, parsed, raw):
        return _persist_icfs(db, platform, spec, ingest_id, parsed, raw, store=store)

    first = crawl_portal(
        db, settings, platform, store, run_id, policy, transport,
        profile=profile, persist=persist, limit=2,
    )
    assert first["applications"] == [number]
    assert number not in first["skipped"]
    phase["home"] = "plain"
    opened.clear()
    second = crawl_portal(
        db, settings, platform, store, run_id, policy, transport,
        profile=profile, persist=persist, limit=2, recapture=[number],
    )
    assert second["applications"] == [number]
    assert any(number in url for url in opened)
    assert number not in second["skipped"]


def test_captcha_with_a_stored_record_leaves_the_run_waiting(db, monkeypatch):
    from dataclasses import replace

    from sqlalchemy import text

    from regintel.runtime.onboard import onboard_target

    settings = replace(load_settings(), live_http=True)
    monkeypatch.setattr(
        "regintel.runtime.icfs_ingest.ingest_icfs_live",
        lambda *args, **kwargs: {"blocked": "captcha", "applications": ["SAT-LOA-20260101-00021"]},
    )
    result = onboard_target(db, "fcc.icfs:service=sat", settings=settings, confirm_sample_backfill=True)
    assert result.status == "waiting_approval", result
    assert result.detail["gate"] == "access_block"
    assert result.detail["applications"] == ["SAT-LOA-20260101-00021"]
    run = db.execute(text("SELECT status, state FROM workflow.workflow_run")).one()
    assert run.status == "waiting"
    assert run.state == "BLOCKED_NEEDS_HUMAN"
