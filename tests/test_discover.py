"""Discovery writes the existing artifact, fetch, and coverage rows."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import text

from regintel.agents.runtime import AgentCompletion
from regintel.cli.main import main
from regintel.config import load_settings
from regintel.fetch.http import FetchResponse
from regintel.fetch.sample import take_sample
from regintel.fetch.store import ObjectStore
from regintel.runtime.worker import Worker
from regintel.workflow.discover import (
    assert_phase1_payload,
    execute_discover,
    prepare_discover,
)

os.environ["PGTZ"] = "UTC"


def _seed(
    url: str,
    *,
    source_key: str = "example.spectrum",
    role: str = "index_item",
    basis: str = "inferred",
    template: str | None = None,
    key_env: str | None = None,
) -> dict:
    item = {
        "basis": basis,
        "label": url,
        "name": "Example spectrum",
        "role": role,
        "source_key": source_key,
        "url": url,
    }
    if template:
        item["template"] = template
    if key_env:
        item["key_env"] = key_env
    return item


def _raw(seeds: list[dict], **extra) -> dict:
    body = {
        "authority_name": "Example Authority",
        "jurisdiction_code": "JP",
        "jurisdiction_name": "Japan",
        "queries": ["example spectrum licences"],
        "seeds": seeds,
    }
    body.update(extra)
    return body


def _ok(url: str, body: bytes = b"<html>listed</html>", media: str = "text/html") -> FetchResponse:
    return FetchResponse(status=200, headers={"content-type": media}, body=body, url=url)


def _run(db, tmp_path: Path, raw: dict, transport, *, max_sources: int = 25, browser=None, agent=None):
    db.execute(text("SET TIME ZONE 'UTC'"))
    prepared = prepare_discover(db, "jp.mic", raw, operator="test", max_sources=max_sources)
    db.commit()
    result = execute_discover(
        db,
        prepared["run_id"],
        transport=transport,
        store=ObjectStore(f"file://{tmp_path}/objects"),
        egress="vm",
        operator="test",
        browser=browser,
        host_delay_s=0,
        agent=agent,
    )
    return prepared, result


def test_fetched_url_is_observed_and_a_lead_is_not(db, tmp_path: Path):
    calls: list[str] = []

    def transport(url: str) -> FetchResponse:
        calls.append(url)
        return _ok(url)

    raw = _raw(
        [
            _seed("https://example.test/index", role="index", basis="documented"),
            _seed("https://example.test/later", source_key="example.later", basis="documented"),
        ]
    )
    _prepared, result = _run(db, tmp_path, raw, transport, max_sources=1)
    assert calls == ["https://example.test/index"]
    assert result["ok"] is True
    later = (
        db.execute(
            text(
                """
            SELECT a.status, a.version, a.payload
              FROM artifact.artifact a
              JOIN registry.source s ON s.current_discovery_artifact_id = a.artifact_id
             WHERE s.source_key = 'example.later'
            """
            )
        )
        .mappings()
        .one()
    )
    assert later["status"] == "submitted"
    assert int(later["version"]) == 1
    payload = later["payload"]
    seed = next(item for item in payload["seeds"] if item["url"].endswith("/later"))
    assert seed["basis"] == "documented"
    assert all(claim["basis"] != "observed" for claim in payload["known_limitations"])
    assert any(claim["basis"] == "inferred" for claim in payload["known_limitations"])
    observed = (
        db.execute(
            text(
                """
            SELECT f.http_status, o.media_type, o.sha256
              FROM raw.fetch f
              JOIN raw.raw_object o ON o.sha256 = f.sha256
             WHERE f.url = 'https://example.test/index'
            """
            )
        )
        .mappings()
        .one()
    )
    assert int(observed["http_status"]) == 200
    assert observed["media_type"] == "text/html"
    assert observed["sha256"]
    regime = db.execute(
        text("SELECT data_protection_regime FROM registry.jurisdiction WHERE jurisdiction_code = 'JP'")
    ).scalar()
    assert regime == "unknown"


def test_second_discover_adds_no_artifact_version(db, tmp_path: Path):
    def transport(url: str) -> FetchResponse:
        return _ok(url, b"name,fee\nA,1\n", "text/csv")

    raw = _raw([_seed("https://example.test/awards.csv", template="tabular_file")])
    prepared, first = _run(db, tmp_path, raw, transport)
    assert "template tabular_file basis inferred" in first["inventory"]
    second = execute_discover(
        db,
        prepared["run_id"],
        transport=lambda url: pytest.fail(f"fetched again {url}"),
        store=ObjectStore(f"file://{tmp_path}/objects"),
        egress="vm",
        operator="test",
        host_delay_s=0,
    )
    versions = (
        db.execute(text("SELECT version FROM artifact.artifact WHERE artifact_type = 'SourceDiscoverySpec'"))
        .scalars()
        .all()
    )
    assert versions == [1]
    assert second["status"] == "completed"
    guess = db.execute(
        text(
            "SELECT payload->'template_guess' FROM artifact.artifact WHERE artifact_type = 'SourceDiscoverySpec'"
        )
    ).scalar()
    assert guess["basis"] == "inferred"
    assert guess["template"] == "tabular_file"


def test_block_is_recorded_once_and_the_run_waits(db, tmp_path: Path):
    calls: list[tuple[str, str]] = []

    def transport(url: str) -> FetchResponse:
        calls.append(("http", url))
        return FetchResponse(
            status=403, headers={"content-type": "text/html"}, body=b"Just a moment", url=url
        )

    def browser(url: str) -> FetchResponse:
        calls.append(("browser", url))
        return FetchResponse(
            status=403, headers={"content-type": "text/html"}, body=b"Just a moment", url=url
        )

    raw = _raw([_seed("https://example.test/blocked", role="index")])
    prepared, result = _run(db, tmp_path, raw, transport, browser=browser)
    assert result["ok"] is False
    assert result["reason"] == "needs_desktop_browser"
    assert result["status"] == "waiting"
    assert result["state"] == "BLOCKED_NEEDS_HUMAN"
    execute_discover(
        db,
        prepared["run_id"],
        transport=transport,
        store=ObjectStore(f"file://{tmp_path}/objects"),
        egress="vm",
        operator="test",
        browser=browser,
        host_delay_s=0,
    )
    blocked = "https://example.test/blocked"
    assert calls == [("http", blocked), ("browser", blocked)]
    observations = (
        db.execute(
            text(
                "SELECT outcome, egress FROM registry.access_observation WHERE url = 'https://example.test/blocked'"
            )
        )
        .mappings()
        .all()
    )
    assert len(observations) == 2
    assert {row["outcome"] for row in observations} == {"captcha"}
    assert {row["egress"] for row in observations} == {"vm"}
    lifecycle = db.execute(
        text("SELECT lifecycle_state FROM registry.source WHERE source_key = 'example.spectrum'")
    ).scalar()
    assert lifecycle == "blocked_needs_human"
    gate = db.execute(
        text("SELECT status FROM workflow.workflow_step WHERE step_name = 'gate:access_block'")
    ).scalar()
    assert gate == "waiting_approval"
    assert "needs_desktop_browser" in result["inventory"]


def test_index_items_are_a_row_or_a_gap(db, tmp_path: Path):
    def transport(url: str) -> FetchResponse:
        if url.endswith("/missing"):
            return FetchResponse(status=404, headers={}, body=b"missing", url=url)
        return _ok(url)

    def browser(url: str) -> FetchResponse:
        raise AssertionError(url)

    raw = _raw(
        [
            _seed("https://example.test/index", role="index"),
            _seed("https://example.test/kept"),
            _seed("https://example.test/missing"),
        ]
    )
    _prepared, result = _run(db, tmp_path, raw, transport, browser=browser)
    gaps = db.execute(text("SELECT gaps FROM quality.coverage_report")).scalars().all()
    flat = []
    for group in gaps:
        flat.extend(group)
    reasons = {(gap["what"], gap["why"]) for gap in flat}
    assert ("https://example.test/missing", "not_found") in reasons
    assert result["status"] == "completed"
    assert result["reason"] is None
    observed = db.execute(text("SELECT count(*) FROM raw.fetch WHERE http_status = 200")).scalar()
    assert int(observed) == 2


def test_writer_rejects_an_observed_claim_without_a_stored_object(db):
    sha = "ab" * 32
    with pytest.raises(ValueError, match="raw.raw_object"):
        assert_phase1_payload(
            db,
            {"known_limitations": [{"basis": "observed", "evidence": [{"object_sha256": sha}]}]},
        )
    with pytest.raises(ValueError, match="verified"):
        assert_phase1_payload(db, {"known_limitations": [{"basis": "verified", "evidence": []}]})


def test_worker_resumes_from_the_checkpoint(db, tmp_path: Path, monkeypatch):
    monkeypatch.setenv("OBJECT_STORE_URL", f"file://{tmp_path}/objects")
    calls: list[str] = []

    def transport(url: str) -> FetchResponse:
        calls.append(url)
        if url.endswith("/b") and calls.count(url) == 1:
            raise RuntimeError("boom")
        return _ok(url)

    raw = _raw(
        [
            _seed("https://example.test/a"),
            _seed("https://example.test/b"),
        ]
    )
    db.execute(text("SET TIME ZONE 'UTC'"))
    prepare_discover(db, "jp.mic", raw, operator="test")
    db.commit()
    settings = load_settings()
    settings = settings.__class__(
        **{**settings.__dict__, "worker_retry_s": 0.0, "object_store_url": f"file://{tmp_path}/objects"}
    )
    worker = Worker(settings, transport=transport, lease_s=30)
    first = worker.run_once(db)
    assert first == "ready"
    assert calls == ["https://example.test/a", "https://example.test/b"]
    second = worker.run_once(db)
    assert second == "ok"
    assert calls.count("https://example.test/a") == 1
    assert calls.count("https://example.test/b") == 2
    run = db.execute(text("SELECT workflow_type, status FROM workflow.workflow_run")).mappings().one()
    assert run["workflow_type"] == "discover"
    assert run["status"] == "completed"


def test_cli_prepares_a_discover_run_without_live_http(db, tmp_path: Path):
    path = tmp_path / "seeds.json"
    path.write_text(json.dumps(_raw([_seed("https://example.test/index", role="index")])), encoding="utf-8")
    code = main(["source", "discover", "jp.mic", "--input", str(path)])
    assert code == 1
    row = db.execute(text("SELECT workflow_type, status FROM workflow.workflow_run")).mappings().one()
    assert row["workflow_type"] == "discover"
    assert row["status"] == "running"
    dry = main(["source", "discover", "jp.mic", "--input", str(path), "--dry-run"])
    assert dry == 0
    fetch = main(["fetch", "get", "https://example.test/index", "--source", "example.spectrum", "--dry-run"])
    assert fetch == 0


def _gap_groups(db) -> list[dict]:
    groups = db.execute(text("SELECT gaps FROM quality.coverage_report")).scalars().all()
    found: list[dict] = []
    for group in groups:
        if isinstance(group, str):
            group = json.loads(group)
        found.extend(group or [])
    return found


def _gap_reasons(db) -> set[tuple[str, str]]:
    return {(gap.get("what"), gap.get("why")) for gap in _gap_groups(db)}


def _gap_detail(db, what: str, why: str) -> str | None:
    for gap in _gap_groups(db):
        if gap.get("what") == what and gap.get("why") == why:
            return gap.get("detail")
    return None


def _worker(db, tmp_path: Path, transport):
    settings = load_settings()
    settings = settings.__class__(
        **{**settings.__dict__, "worker_retry_s": 0.0, "object_store_url": f"file://{tmp_path}/objects"}
    )
    worker = Worker(settings, transport=transport, lease_s=30)
    worker.discover_host_delay_s = 0
    return worker


def test_worker_tries_the_browser_after_a_plain_403(db, tmp_path: Path, monkeypatch):
    monkeypatch.setenv("OBJECT_STORE_URL", f"file://{tmp_path}/objects")
    calls: list[str] = []

    def transport(url: str) -> FetchResponse:
        calls.append("http")
        return FetchResponse(status=403, headers={}, body=b"Forbidden", url=url)

    def browser(url: str) -> FetchResponse:
        calls.append("browser")
        return _ok(url, b"<html>real page</html>")

    db.execute(text("SET TIME ZONE 'UTC'"))
    prepare_discover(
        db, "jp.mic", _raw([_seed("https://www.example.test/home", role="home")]), operator="test"
    )
    db.commit()
    worker = _worker(db, tmp_path, transport)
    worker.discover_browser = browser
    assert worker.run_once(db) == "ok"
    assert calls == ["http", "browser"]
    stored = db.execute(text("SELECT fetch_mode, http_status FROM raw.fetch")).mappings().one()
    assert stored["fetch_mode"] == "browser"
    assert int(stored["http_status"]) == 200
    run = db.execute(text("SELECT status, state FROM workflow.workflow_run")).mappings().one()
    assert run["status"] == "completed"
    assert run["state"] == "DISCOVERED"


def test_same_rung_does_not_block_a_later_rung(db, tmp_path: Path):
    calls: list[str] = []
    url = "https://example.test/file.csv"

    def transport(url: str) -> FetchResponse:
        calls.append("http")
        return FetchResponse(status=403, headers={"cf-ray": "abc"}, body=b"Request blocked", url=url)

    _prepared, result = _run(db, tmp_path, _raw([_seed(url, role="index")]), transport)
    assert calls == ["http"]
    assert result["status"] == "completed"
    assert ("https://example.test/file.csv", "waf_block") in _gap_reasons(db)
    source_id = db.execute(text("SELECT source_id FROM registry.source")).scalar()
    store = ObjectStore(f"file://{tmp_path}/objects")
    fetched_at = datetime.now(UTC).replace(microsecond=0)
    again = take_sample(
        db,
        source_id=source_id,
        source_key="example.spectrum",
        url=url,
        transport=transport,
        store=store,
        egress="vm",
        fetched_at=fetched_at,
        browser=None,
    )
    assert calls == ["http"]
    assert again.outcome == "skipped_blocked"

    def browser_transport(page: str) -> FetchResponse:
        calls.append("browser")
        return FetchResponse(
            status=200, headers={"content-type": "text/html"}, body=b"name,fee\nA,1\n", url=page
        )

    saved = take_sample(
        db,
        source_id=source_id,
        source_key="example.spectrum",
        url=url,
        transport=browser_transport,
        store=store,
        egress="vm",
        fetched_at=datetime.now(UTC).replace(microsecond=0),
        browser=None,
        rung="browser",
    )
    assert calls == ["http", "browser"]
    assert saved.media_type == "text/csv"
    assert saved.fetch_mode == "browser"
    db.commit()


def test_network_error_is_a_gap_and_other_seeds_continue(db, tmp_path: Path, monkeypatch):
    monkeypatch.setenv("OBJECT_STORE_URL", f"file://{tmp_path}/objects")
    calls: list[str] = []

    def transport(url: str) -> FetchResponse:
        calls.append(url)
        if url.endswith("/bad"):
            raise ConnectionError("name or service not known")
        return _ok(url)

    db.execute(text("SET TIME ZONE 'UTC'"))
    prepare_discover(
        db,
        "jp.mic",
        _raw(
            [
                _seed("https://example.test/bad", role="index"),
                _seed("https://example.test/good", role="index_item"),
            ]
        ),
        operator="test",
    )
    db.commit()
    worker = _worker(db, tmp_path, transport)
    assert worker.run_once(db) == "ok"
    assert calls == ["https://example.test/bad", "https://example.test/good"]
    assert worker.run_once(db) == "idle"
    assert ("https://example.test/bad", "network_error") in _gap_reasons(db)
    note = (
        db.execute(text("SELECT outcome, note FROM registry.access_observation WHERE url LIKE '%/bad'"))
        .mappings()
        .one()
    )
    assert note["outcome"] == "error"
    assert "finding=network_error" in note["note"]
    fetched = db.execute(text("SELECT url FROM raw.fetch WHERE http_status = 200")).scalar()
    assert fetched == "https://example.test/good"
    run = db.execute(text("SELECT status FROM workflow.workflow_run")).scalar()
    assert run == "completed"
    job = db.execute(text("SELECT status FROM workflow.job WHERE status = 'succeeded'")).scalar()
    assert job == "succeeded"


def test_dead_discover_job_closes_the_run(db, tmp_path: Path, monkeypatch):
    monkeypatch.setenv("OBJECT_STORE_URL", f"file://{tmp_path}/objects")

    def transport(url: str) -> FetchResponse:
        raise RuntimeError("boom")

    db.execute(text("SET TIME ZONE 'UTC'"))
    prepare_discover(db, "jp.mic", _raw([_seed("https://example.test/a", role="index")]), operator="test")
    db.execute(text("UPDATE workflow.job SET max_attempts = 1"))
    db.commit()
    worker = _worker(db, tmp_path, transport)
    assert worker.run_once(db) == "dead"
    run = db.execute(text("SELECT status, state FROM workflow.workflow_run")).mappings().one()
    assert run["status"] == "failed"
    assert run["state"] == "FAILED"
    assert ("jp.mic", "job_failed") in _gap_reasons(db)
    artifact = db.execute(text("SELECT count(*) FROM artifact.artifact")).scalar()
    assert int(artifact) == 0


def test_api_key_refusal_is_not_a_desktop_block(db, tmp_path: Path):
    os.environ["FCC_API_DATA_GOV_KEY"] = "sentinel-secret-value"
    calls: list[str] = []

    def transport(url: str) -> FetchResponse:
        calls.append(url)
        return FetchResponse(status=403, headers={}, body=b'{"error":{"code":"API_KEY_MISSING"}}', url=url)

    def browser(url: str) -> FetchResponse:
        raise AssertionError(url)

    try:
        raw = _raw(
            [
                _seed(
                    "https://api.example.test/auctions",
                    role="api_docs",
                    key_env="FCC_API_DATA_GOV_KEY",
                )
            ]
        )
        _prepared, result = _run(db, tmp_path, raw, transport, browser=browser)
    finally:
        os.environ.pop("FCC_API_DATA_GOV_KEY", None)
    assert calls
    assert len(calls) == 1
    assert result["status"] == "completed"
    assert result["reason"] is None
    assert ("https://api.example.test/auctions", "needs_api_key") in _gap_reasons(db)
    payload = db.execute(text("SELECT payload FROM artifact.artifact")).scalar()
    encoded = json.dumps(payload)
    assert "FCC_API_DATA_GOV_KEY" in encoded
    assert "sentinel-secret-value" not in encoded
    assert "sentinel-secret-value" not in result["inventory"]
    lifecycle = db.execute(text("SELECT lifecycle_state FROM registry.source")).scalar()
    assert lifecycle == "investigating"


def test_secondary_block_does_not_block_a_fetched_primary(db, tmp_path: Path):
    def transport(url: str) -> FetchResponse:
        if url.endswith("/item"):
            return FetchResponse(status=403, headers={"cf-ray": "abc"}, body=b"Just a moment", url=url)
        return _ok(url)

    def browser(url: str) -> FetchResponse:
        return FetchResponse(status=403, headers={}, body=b"Just a moment", url=url)

    raw = _raw(
        [
            _seed("https://example.test/index", role="index"),
            _seed("https://example.test/item", role="index_item"),
        ]
    )
    _prepared, result = _run(db, tmp_path, raw, transport, browser=browser)
    assert result["status"] == "completed"
    assert result["reason"] is None
    assert result["state"] == "DISCOVERED"
    assert ("https://example.test/item", "needs_desktop_browser") in _gap_reasons(db)
    lifecycle = db.execute(text("SELECT lifecycle_state FROM registry.source")).scalar()
    assert lifecycle == "investigating"
    gate = db.execute(
        text("SELECT count(*) FROM workflow.workflow_step WHERE step_name = 'gate:access_block'")
    ).scalar()
    assert int(gate) == 0
    fetched = db.execute(text("SELECT count(*) FROM raw.fetch WHERE http_status = 200")).scalar()
    assert int(fetched) == 1


def test_template_uses_every_fetched_page(db, tmp_path: Path):
    def transport(url: str) -> FetchResponse:
        if url.endswith(".csv"):
            return _ok(url, b"name,fee\nA,1\n", "text/csv")
        return _ok(url, b"<html>index</html>", "text/html")

    raw = _raw(
        [
            _seed("https://example.test/index", role="index"),
            _seed("https://example.test/awards.csv", role="index_item"),
        ]
    )
    _prepared, result = _run(db, tmp_path, raw, transport)
    assert "template tabular_file basis inferred" in result["inventory"]
    for line in result["inventory"].splitlines():
        if not line.startswith("  observed"):
            continue
        if "awards.csv" in line:
            assert "media text/csv" in line
        if "/index " in line:
            assert "media text/html" in line
    guess = db.execute(text("SELECT payload->'template_guess'->>'template' FROM artifact.artifact")).scalar()
    assert guess == "tabular_file"


def test_retryable_statuses_do_not_ask_for_a_browser(db, tmp_path: Path):
    calls: dict[str, int] = {}

    def transport(url: str) -> FetchResponse:
        calls[url] = calls.get(url, 0) + 1
        if url.endswith("/slow"):
            return FetchResponse(status=429, headers={}, body=b"slow", url=url)
        return FetchResponse(status=503, headers={}, body=b"down", url=url)

    def browser(url: str) -> FetchResponse:
        raise AssertionError(url)

    raw = _raw(
        [
            _seed("https://example.test/down", role="index"),
            _seed("https://example.test/slow", role="index_item"),
        ]
    )
    _prepared, result = _run(db, tmp_path, raw, transport, browser=browser)
    assert calls == {"https://example.test/down": 3, "https://example.test/slow": 3}
    assert result["status"] == "completed"
    assert result["reason"] is None
    reasons = _gap_reasons(db)
    assert ("https://example.test/down", "retryable") in reasons
    assert ("https://example.test/slow", "rate_limited") in reasons


def test_api_key_is_sent_as_a_header_and_not_stored(db, tmp_path: Path):
    secret = "unit-test-key-value-not-for-logs"
    os.environ["FCC_API_DATA_GOV_KEY"] = secret
    seen: list[dict | None] = []

    def transport(url: str, headers: dict | None = None) -> FetchResponse:
        seen.append(headers)
        return FetchResponse(
            status=200,
            headers={"content-type": "application/json", "x-echo": secret},
            body=f'{{"echo":"{secret}"}}'.encode(),
            url=url + "?api_key=" + secret,
        )

    raw = _raw([_seed("https://api.example.test/auctions", role="api_docs", key_env="FCC_API_DATA_GOV_KEY")])
    try:
        _prepared, result = _run(db, tmp_path, raw, transport)
    finally:
        os.environ.pop("FCC_API_DATA_GOV_KEY", None)
    assert seen == [{"X-Api-Key": secret}]
    assert result["status"] == "completed"
    stored = db.execute(text("SELECT url, response_headers::text AS headers FROM raw.fetch")).mappings().one()
    assert stored["url"] == "https://api.example.test/auctions"
    assert "api_key=" not in stored["url"]
    blob = db.execute(text("SELECT storage_uri FROM raw.raw_object")).scalar()
    body = Path(str(blob).removeprefix("file://")).read_bytes()
    text_dump = "\n".join(
        [
            result["inventory"],
            stored["headers"],
            body.decode(),
            json.dumps(db.execute(text("SELECT payload FROM artifact.artifact")).scalar()),
            "\n".join(db.execute(text("SELECT url FROM registry.access_observation")).scalars().all()),
            "\n".join(
                note or ""
                for note in db.execute(text("SELECT note FROM registry.access_observation")).scalars().all()
            ),
        ]
    )
    assert secret not in text_dump


def test_a_challenged_host_is_not_requested_again(db, tmp_path: Path):
    calls: list[str] = []

    def transport(url: str) -> FetchResponse:
        calls.append(url)
        if "example.test" in url:
            return FetchResponse(status=403, headers={"cf-ray": "abc"}, body=b"Just a moment", url=url)
        return _ok(url)

    def browser(url: str) -> FetchResponse:
        calls.append("browser:" + url)
        return FetchResponse(
            status=403,
            headers={},
            body=b"Just a moment",
            url=url,
            rung="headed",
            ladder=(
                {"mode": "headless", "status": 403, "finding": "captcha"},
                {"mode": "headed", "status": 403, "finding": "captcha"},
            ),
        )

    raw = _raw(
        [
            _seed("https://example.test/first", role="index"),
            _seed("https://example.test/second", role="index_item"),
            _seed("https://other.test/page", role="index_item"),
        ]
    )
    _prepared, result = _run(db, tmp_path, raw, transport, browser=browser)
    assert calls == [
        "https://example.test/first",
        "browser:https://example.test/first",
        "https://other.test/page",
    ]
    reasons = _gap_reasons(db)
    assert ("https://example.test/first", "needs_desktop_browser") in reasons
    assert ("https://example.test/second", "host_challenged") in reasons
    notes = db.execute(
        text("SELECT note FROM registry.access_observation WHERE url = 'https://example.test/first'")
    ).scalars().all()
    assert any("rung=headless" in note for note in notes)
    assert any("rung=headed" in note for note in notes)
    assert result["status"] == "waiting"


def test_requests_to_one_host_are_spaced(db, tmp_path: Path):
    slept: list[float] = []
    db.execute(text("SET TIME ZONE 'UTC'"))
    prepared = prepare_discover(
        db,
        "jp.mic",
        _raw(
            [
                _seed("https://example.test/one", role="index"),
                _seed("https://example.test/two", role="index_item"),
                _seed("https://other.test/three", role="index_item"),
            ]
        ),
        operator="test",
    )
    db.commit()
    execute_discover(
        db,
        prepared["run_id"],
        transport=lambda url: _ok(url),
        store=ObjectStore(f"file://{tmp_path}/objects"),
        egress="vm",
        operator="test",
        host_delay_s=2.0,
        sleep=slept.append,
    )
    assert len(slept) == 1
    assert abs(slept[0] - 2.0) < 0.5


def test_headed_success_records_both_browser_rungs(db, tmp_path: Path):
    def transport(url: str) -> FetchResponse:
        return FetchResponse(status=403, headers={}, body=b"Forbidden", url=url)

    def browser(url: str) -> FetchResponse:
        return FetchResponse(
            status=200,
            headers={"content-type": "text/html"},
            body=b"<html>real</html>",
            url=url,
            rung="headed",
            ladder=(
                {"mode": "headless", "status": 403, "finding": "http_denied"},
                {"mode": "headed", "status": 200, "finding": "ok"},
            ),
        )

    _prepared, result = _run(
        db, tmp_path, _raw([_seed("https://www.example.test/home", role="home")]), transport, browser=browser
    )
    assert result["status"] == "completed"
    notes = db.execute(
        text("SELECT note, outcome, obtained_via FROM registry.access_observation")
    ).mappings().all()
    assert any(row["outcome"] == "http_block" and "rung=headless" in row["note"] for row in notes)
    assert any(
        row["outcome"] == "ok" and "rung=headed" in row["note"] and row["obtained_via"] == "browser_automation"
        for row in notes
    )
    mode = db.execute(text("SELECT fetch_mode FROM raw.fetch")).scalar()
    assert mode == "browser"


def test_fetched_primary_host_is_not_blocked_by_another_seed(db, tmp_path: Path):
    def transport(url: str) -> FetchResponse:
        if url.endswith("/home"):
            return FetchResponse(status=403, headers={"cf-ray": "abc"}, body=b"Just a moment", url=url)
        return _ok(url)

    def browser(url: str) -> FetchResponse:
        return FetchResponse(status=403, headers={}, body=b"Just a moment", url=url, rung="headed")

    raw = _raw(
        [
            _seed("https://example.test/index", role="index"),
            _seed("https://example.test/home", role="home"),
        ]
    )
    _prepared, result = _run(db, tmp_path, raw, transport, browser=browser)
    assert result["status"] == "completed"
    assert result["reason"] is None
    assert "role index" in result["inventory"]
    assert "role home" in result["inventory"]
    lifecycle = db.execute(text("SELECT lifecycle_state FROM registry.source")).scalar()
    assert lifecycle == "investigating"
    assert ("https://example.test/home", "needs_desktop_browser") in _gap_reasons(db)


def test_template_ignores_third_party_pages(db, tmp_path: Path):
    def transport(url: str) -> FetchResponse:
        if "legislation.gov.uk" in url or "hansard.parliament.uk" in url:
            return _ok(url, b"name,fee\nA,1\n", "text/csv")
        return _ok(url, b"<html>index</html>", "text/html")

    raw = _raw(
        [
            _seed("https://example.test/index", role="index"),
            _seed("https://www.legislation.gov.uk/ukpga/2020/1.csv", role="index_item"),
            _seed("https://hansard.parliament.uk/commons/1.csv", role="other"),
        ]
    )
    _prepared, result = _run(db, tmp_path, raw, transport)
    assert "template html_table basis inferred" in result["inventory"]


_EXEMPT = "These frequencies are licence-exempt and are not sold at auction."
_LATER = "The minister published a later notice and this round was superseded."
_ROUNDED = "The published figure is a rounded total and not each fee."
_FOOTER = "Under the Online Safety Act Ofcom regulates search services and user-to-user services."
_COOKIE = "We use cookies to measure how you use the site. Accept all cookies."
_SHARED = "This notice is repeated on every page of the site and is not about one award."
_SPECTRUM_INDEX = "https://example.test/spectrum/spectrum-awards"
_EXEMPT_URL = "https://example.test/spectrum/spectrum-awards/exempt"
_LEFT_URL = "https://example.test/spectrum/spectrum-awards/left"
_ROUNDED_URL = "https://example.test/spectrum/spectrum-awards/rounded"


def _ofcom(main: str) -> bytes:
    return f"""<!DOCTYPE html>
<html lang="en"><body>
<a class="skip-link" href="#main">Skip to content</a>
<header><nav><a href="/">Home</a><a href="/online-safety">Online safety</a></nav></header>
<div class="cookie-banner">{_COOKIE}</div>
<main id="main">{main}</main>
<aside>Related consultations.</aside>
<footer><h2>Online safety</h2><p>{_FOOTER}</p></footer>
</body></html>
""".encode()


def _spectrum_index(*items: tuple[str, str]) -> bytes:
    rows = "\n".join(f'<li><a href="{href}">{name}</a></li>' for href, name in items)
    return _ofcom(f"<p>{_SHARED}</p><h1>Spectrum awards</h1><ul>{rows}</ul>")


class _ReasonAgent:
    def __init__(self) -> None:
        self.prompts: list[str] = []

    def complete(self, session, task):
        del session
        self.prompts.append(task.prompt)
        if "870-876 MHz" in task.prompt:
            payload = {"label": "licence-exempt", "reason": _EXEMPT, "span": _EXEMPT, "explicit": True}
        elif "1785-1805 MHz" in task.prompt:
            payload = {"label": "superseded", "reason": _LATER, "span": _LATER, "explicit": True}
        elif "412-414 MHz" in task.prompt:
            payload = {"label": "online safety", "reason": "regulated services", "span": _FOOTER}
        else:
            payload = {"label": None, "reason": None, "span": None}
        return AgentCompletion(
            ok=True,
            text=json.dumps(payload),
            error=None,
            exit_code=0,
            duration_ms=1,
            tokens_in=None,
            tokens_out=None,
            prompt_hash="abc",
            output_sha256=None,
        )


def _reconciliation(db):
    return db.execute(
        text(
            """
            SELECT a.payload->'index_reconciliation'
              FROM registry.source s
              JOIN artifact.artifact a ON a.artifact_id = s.current_discovery_artifact_id
            """
        )
    ).scalar()


def test_saved_import_resume_quotes_a_reason_and_closes_the_gate(db, tmp_path: Path):
    from regintel.workflow.saved_import import import_saved

    def transport(url: str) -> FetchResponse:
        raise AssertionError(url)

    def blocked(url: str) -> FetchResponse:
        if "example.test" in url:
            return FetchResponse(status=403, headers={"cf-ray": "abc"}, body=b"Just a moment", url=url)
        return _ok(url)

    def browser(url: str) -> FetchResponse:
        return FetchResponse(status=403, headers={}, body=b"Just a moment", url=url, rung="headed")

    raw = _raw(
        [
            _seed(_SPECTRUM_INDEX, role="index"),
            _seed(_EXEMPT_URL, role="index_item"),
            _seed(_LEFT_URL, role="index_item"),
        ]
    )
    prepared, waiting = _run(db, tmp_path, raw, blocked, browser=browser)
    assert waiting["status"] == "waiting"
    assert (_EXEMPT_URL, "host_challenged") in _gap_reasons(db)
    page = tmp_path / "award.html"
    page.write_bytes(_ofcom(f"<h1>870-876 MHz and 915-921 MHz</h1><p>{_EXEMPT}</p>"))
    store = ObjectStore(f"file://{tmp_path}/objects")
    saved = import_saved(
        db,
        prepared["run_id"],
        file=str(page),
        source_url=_EXEMPT_URL,
        obtained_via="browser_download",
        store=store,
        egress="vm",
        operator="test",
    )
    assert saved["ok"] is True
    assert saved["idempotent"] is False
    assert saved["media_type"] == "text/html"
    again = import_saved(
        db,
        prepared["run_id"],
        file=str(page),
        source_url=_EXEMPT_URL,
        obtained_via="browser_download",
        store=store,
        egress="vm",
        operator="test",
    )
    assert again["idempotent"] is True
    fetches = db.execute(text("SELECT count(*) FROM raw.fetch WHERE url = :url"), {"url": _EXEMPT_URL}).scalar()
    assert int(fetches) == 1
    via = db.execute(
        text(
            """
            SELECT obtained_via FROM registry.access_observation
             WHERE url = :url AND outcome = 'ok'
            """
        ),
        {"url": _EXEMPT_URL},
    ).scalar()
    assert via == "browser_download"
    assert (_EXEMPT_URL, "host_challenged") not in _gap_reasons(db)
    index = tmp_path / "index.html"
    index.write_bytes(
        _spectrum_index(
            ("/spectrum/spectrum-awards/exempt", "870-876 MHz and 915-921 MHz"),
            ("/spectrum/spectrum-awards/left", "1785-1805 MHz Northern Ireland"),
        )
    )
    imported_index = import_saved(
        db,
        "example.spectrum",
        file=str(index),
        source_url=_SPECTRUM_INDEX,
        obtained_via="browser_download",
        store=store,
        egress="vm",
        operator="test",
    )
    assert imported_index["run_id"] == prepared["run_id"]
    agent = _ReasonAgent()
    resumed = execute_discover(
        db,
        prepared["run_id"],
        transport=transport,
        store=store,
        egress="vm",
        operator="test",
        host_delay_s=0,
        finish_stored=True,
        agent=agent,
    )
    assert resumed["status"] == "completed"
    assert (_LEFT_URL, "host_challenged") in _gap_reasons(db)
    assert (_EXEMPT_URL, "host_challenged") not in _gap_reasons(db)
    recon = _reconciliation(db)
    award = next(item for item in recon if item["url"] == _EXEMPT_URL)
    index_row = next(item for item in recon if item["url"] == _SPECTRUM_INDEX)
    assert award["why"] == _EXEMPT
    assert award["evidence_span"] == _EXEMPT
    assert award["reason_basis"] == "documented"
    assert award["award"] == "870-876 MHz and 915-921 MHz"
    assert award["raw_object"]
    assert index_row["why"] is None
    assert f"why {_EXEMPT}" in resumed["inventory"]
    assert _FOOTER not in "\n".join(agent.prompts)
    assert _COOKIE not in "\n".join(agent.prompts)
    left = tmp_path / "left.html"
    left.write_bytes(_ofcom(f"<h1>1785-1805 MHz Northern Ireland</h1><p>{_LATER}</p>"))
    import_saved(
        db,
        prepared["run_id"],
        file=str(left),
        source_url=_LEFT_URL,
        obtained_via="browser_download",
        store=store,
        egress="vm",
        operator="test",
    )
    done = execute_discover(
        db,
        prepared["run_id"],
        transport=transport,
        store=store,
        egress="vm",
        operator="test",
        host_delay_s=0,
        finish_stored=True,
        agent=agent,
    )
    assert done["status"] == "completed"
    assert done["reason"] is None
    gate = db.execute(
        text("SELECT status FROM workflow.workflow_step WHERE step_name = 'gate:access_block'")
    ).scalar()
    assert gate == "succeeded"
    reasons = {item["url"]: item["why"] for item in _reconciliation(db)}
    assert reasons[_LEFT_URL] == _LATER
    assert reasons[_SPECTRUM_INDEX] is None
    assert (_LEFT_URL, "host_challenged") not in _gap_reasons(db)


def test_reasons_attach_to_awards_and_a_bad_span_is_a_gap(db, tmp_path: Path):
    def transport(url: str) -> FetchResponse:
        if url == _SPECTRUM_INDEX:
            return _ok(
                url,
                _spectrum_index(
                    ("/spectrum/spectrum-awards/exempt", "870-876 MHz and 915-921 MHz"),
                    ("/spectrum/spectrum-awards/rounded", "412-414 MHz rounded fee"),
                ),
            )
        if url == _EXEMPT_URL:
            return _ok(url, _ofcom(f"<p>{_SHARED}</p><h1>870-876 MHz and 915-921 MHz</h1><p>{_EXEMPT}</p>"))
        if url == _ROUNDED_URL:
            return _ok(url, _ofcom(f"<p>{_SHARED}</p><h1>412-414 MHz rounded fee</h1><p>{_ROUNDED}</p>"))
        return _ok(url)

    agent = _ReasonAgent()
    raw = _raw(
        [
            _seed(_SPECTRUM_INDEX, role="index"),
            _seed(_EXEMPT_URL, role="index_item"),
            _seed(_ROUNDED_URL, role="index_item"),
        ]
    )
    _prepared, result = _run(db, tmp_path, raw, transport, agent=agent)
    assert result["status"] == "completed"
    assert len(agent.prompts) == 2
    blob = "\n".join(agent.prompts)
    assert _FOOTER not in blob
    assert _COOKIE not in blob
    assert _SHARED not in blob
    assert "Skip to content" not in blob
    assert "Award: 870-876 MHz and 915-921 MHz" in blob
    assert "Award: 412-414 MHz rounded fee" in blob
    reasons = {item["url"]: item for item in _reconciliation(db)}
    assert reasons[_SPECTRUM_INDEX]["why"] is None
    assert reasons[_EXEMPT_URL]["why"] == _EXEMPT
    assert reasons[_EXEMPT_URL]["reason_basis"] == "documented"
    assert reasons[_ROUNDED_URL]["why"] is None
    assert (_ROUNDED_URL, "reason_not_found") in _gap_reasons(db)
    assert _gap_detail(db, _ROUNDED_URL, "reason_not_found") == "span_unverified"
    assert (_EXEMPT_URL, "reason_not_found") not in _gap_reasons(db)
    for line in result["inventory"].splitlines():
        if f"observed {_SPECTRUM_INDEX} role" in line:
            assert " why " not in line
        if f"observed {_EXEMPT_URL} role" in line:
            assert f"why {_EXEMPT}" in line


def test_handoff_asks_once_and_a_missing_award_page_is_a_gap(db, tmp_path: Path):
    from dataclasses import replace

    from regintel.agents.handoff import HandoffRuntime, export_pending, import_answers

    archive = "https://webarchive.nationalarchives.gov.uk/ukgwa/2016/exempt"
    missing = "https://www.ofcom.org.uk/spectrum/frequencies/rounded"
    news = "https://www.ofcom.org.uk/news/2024/sale"

    requested: list[str] = []

    def transport(url: str) -> FetchResponse:
        requested.append(url)
        if url == _SPECTRUM_INDEX:
            return _ok(
                url,
                _ofcom(
                    "<table>"
                    f"<tr><td>870-876 MHz and 915-921 MHz</td><td><a href=\"{archive}\">Completed</a></td></tr>"
                    f"<tr><td>412-414 MHz rounded fee</td><td><a href=\"{missing}\">Completed</a></td></tr>"
                    "</table>"
                    f"<ul><li><a href=\"{news}\">Ofcom announces a sale</a></li></ul>"
                ),
            )
        if url == archive:
            return _ok(url, _ofcom(f"<h1>870-876 MHz and 915-921 MHz</h1><p>{_EXEMPT}</p>"))
        if url == missing:
            return FetchResponse(status=404, headers={}, body=b"missing", url=url)
        raise AssertionError(url)

    settings = replace(
        load_settings(),
        object_store_url=f"file://{tmp_path}/objects",
        agent_runtime="handoff",
    )
    agent = HandoffRuntime(settings)
    raw = _raw(
        [
            _seed(_SPECTRUM_INDEX, role="index"),
            _seed(archive, role="index_item"),
        ]
    )
    prepared, result = _run(db, tmp_path, raw, transport, agent=agent)
    assert result["status"] == "completed"
    assert (archive, "reason_not_found") in _gap_reasons(db)
    assert _gap_detail(db, archive, "reason_not_found") == "pending"
    assert missing in requested
    assert news not in requested
    assert (missing, "award_page_missing") in _gap_reasons(db)
    assert all(news not in str(gap.get("what")) for gap in _gap_groups(db))
    assert "detail pending" in result["inventory"]
    count = db.execute(text("SELECT count(*) FROM audit.agent_run WHERE runtime = 'handoff'")).scalar()
    assert int(count) == 1
    retried = execute_discover(
        db,
        prepared["run_id"],
        transport=transport,
        store=ObjectStore(f"file://{tmp_path}/objects"),
        egress="vm",
        operator="test",
        host_delay_s=0,
        agent=agent,
    )
    assert retried["status"] == "completed"
    assert int(db.execute(text("SELECT count(*) FROM audit.agent_run WHERE runtime = 'handoff'")).scalar()) == 1
    out = tmp_path / "pending.jsonl"
    assert export_pending(db, out, run_id=prepared["run_id"]) == 1
    line = json.loads(out.read_text(encoding="utf-8").splitlines()[0])
    assert line["inputs"]["award_name"] == "870-876 MHz and 915-921 MHz"
    assert _EXEMPT in line["inputs"]["main_text"]
    assert _FOOTER not in line["inputs"]["main_text"]
    assert _COOKIE not in line["inputs"]["main_text"]
    answer = tmp_path / "answer.jsonl"
    answer.write_text(
        json.dumps(
            {
                "request_id": line["request_id"],
                "label": "licence-exempt",
                "reason": _EXEMPT,
                "span": _EXEMPT,
                "explicit": True,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    imported = import_answers(db, settings, answer)
    assert imported["applied"] == 1
    done = execute_discover(
        db,
        prepared["run_id"],
        transport=transport,
        store=ObjectStore(f"file://{tmp_path}/objects"),
        egress="vm",
        operator="test",
        host_delay_s=0,
        agent=agent,
    )
    assert done["status"] == "completed"
    reasons = {item["url"]: item for item in _reconciliation(db)}
    assert reasons[archive]["why"] == _EXEMPT
    assert reasons[archive]["reason_basis"] == "documented"
    assert reasons[_SPECTRUM_INDEX]["why"] is None
    assert (archive, "reason_not_found") not in _gap_reasons(db)
    assert (missing, "award_page_missing") in _gap_reasons(db)
    assert int(db.execute(text("SELECT count(*) FROM audit.agent_run WHERE runtime = 'handoff'")).scalar()) == 1


def test_index_links_are_fetched_and_a_challenge_stays_on_that_host(db, tmp_path: Path):
    ofcom_a = "https://www.ofcom.org.uk/spectrum/spectrum-awards/800mhz"
    ofcom_b = "https://www.ofcom.org.uk/spectrum/spectrum-awards/2600"
    archive = "https://webarchive.nationalarchives.gov.uk/ukgwa/2016/http://stakeholders.ofcom.org.uk/a"
    requested: list[str] = []

    def transport(url: str) -> FetchResponse:
        requested.append(url)
        if url == _SPECTRUM_INDEX:
            return _ok(
                url,
                _ofcom(
                    "<table>"
                    f"<tr><td>800 MHz</td><td><a href=\"{ofcom_a}\">Closed</a></td></tr>"
                    f"<tr><td>2.6 GHz</td><td><a href=\"{ofcom_b}\">Open</a></td></tr>"
                    f"<tr><td>3 GHz</td><td><a href=\"{archive}\">Completed</a></td></tr>"
                    "</table>"
                ),
            )
        if url == archive:
            return _ok(url, _ofcom("<h1>3 GHz</h1><p>The award page was archived.</p>"))
        if "ofcom.org.uk" in url:
            return FetchResponse(status=403, headers={"cf-ray": "abc"}, body=b"Just a moment", url=url)
        raise AssertionError(url)

    def browser(url: str) -> FetchResponse:
        requested.append(url)
        return FetchResponse(status=403, headers={}, body=b"Just a moment", url=url, rung="headed")

    _prepared, result = _run(
        db,
        tmp_path,
        _raw([_seed(_SPECTRUM_INDEX, role="index")]),
        transport,
        browser=browser,
    )
    assert result["status"] in {"completed", "waiting"}
    assert ofcom_a in requested
    assert archive in requested
    assert ofcom_b not in requested
    stored = db.execute(text("SELECT url FROM raw.fetch WHERE sha256 IS NOT NULL")).scalars().all()
    assert archive in stored
    notes = db.execute(
        text("SELECT url, note FROM registry.access_observation WHERE url = :url"),
        {"url": ofcom_b},
    ).mappings().all()
    assert notes
    assert any("host_challenged" in (row["note"] or "") for row in notes)


def test_an_archive_copy_resolves_an_unfetched_lead(db, tmp_path: Path):
    from regintel.workflow.saved_import import import_saved

    live = "https://www.ofcom.org.uk/spectrum/spectrum-awards/800mhz"
    archive = (
        "https://webarchive.nationalarchives.gov.uk/ukgwa/20160702102655/"
        "http://www.ofcom.org.uk/spectrum/spectrum-awards/800mhz"
    )

    def blocked(url: str) -> FetchResponse:
        if url == _SPECTRUM_INDEX:
            return _ok(
                url,
                _ofcom(
                    "<table>"
                    f"<tr><td>800 MHz and 2.6 GHz</td><td><a href=\"{live}\">Closed</a></td></tr>"
                    "</table>"
                ),
            )
        if "ofcom.org.uk" in url and "nationalarchives" not in url:
            return FetchResponse(status=403, headers={"cf-ray": "abc"}, body=b"Just a moment", url=url)
        raise AssertionError(url)

    def browser(url: str) -> FetchResponse:
        return FetchResponse(status=403, headers={}, body=b"Just a moment", url=url, rung="headed")

    prepared, _waiting = _run(
        db,
        tmp_path,
        _raw([_seed(_SPECTRUM_INDEX, role="index"), _seed(live, role="index_item")]),
        blocked,
        browser=browser,
    )
    page = tmp_path / "archive.html"
    page.write_bytes(_ofcom(f"<h1>800 MHz and 2.6 GHz</h1><p>{_EXEMPT}</p>"))
    store = ObjectStore(f"file://{tmp_path}/objects")
    saved = import_saved(
        db,
        prepared["run_id"],
        file=str(page),
        source_url=archive,
        obtained_via="browser_download",
        store=store,
        egress="vm",
        operator="test",
    )
    assert saved["ok"] is True

    def transport(url: str) -> FetchResponse:
        raise AssertionError(url)

    done = execute_discover(
        db,
        prepared["run_id"],
        transport=transport,
        store=store,
        egress="vm",
        operator="test",
        host_delay_s=0,
        agent=_ReasonAgent(),
    )
    assert done["status"] in {"completed", "waiting"}
    claims = db.execute(
        text(
            """
            SELECT a.payload->'known_limitations'
              FROM registry.source s
              JOIN artifact.artifact a ON a.artifact_id = s.current_discovery_artifact_id
            """
        )
    ).scalar()
    statements = [claim.get("statement") for claim in claims]
    assert f"Fetched {archive}" in statements
    assert f"archive copy of {live}" in statements
    assert f"Unfetched lead {live}" not in statements
    assert f"Obtained {live} via archive copy" not in statements
    observed = next(claim for claim in claims if claim.get("statement") == f"Fetched {archive}")
    derived = next(claim for claim in claims if claim.get("statement") == f"archive copy of {live}")
    assert observed["basis"] == "observed"
    assert observed["evidence"][0]["url"] == archive
    assert observed["evidence"][0]["locator"]["obtained_via"] == "archive_copy"
    assert derived["basis"] == "inferred"
    assert not derived.get("evidence")
    notes = db.execute(
        text("SELECT outcome, note FROM registry.access_observation WHERE url = :url"),
        {"url": live},
    ).mappings().all()
    assert notes
    assert any(row["outcome"] != "ok" for row in notes)
    assert (live, "award_page_missing") not in _gap_reasons(db)


def test_a_waf_captcha_stops_the_host_without_another_rung(db, tmp_path: Path):
    first = "https://webarchive.nationalarchives.gov.uk/ukgwa/1/http://example.test/a"
    second = "https://webarchive.nationalarchives.gov.uk/ukgwa/1/http://example.test/b"
    calls: list[str] = []

    def transport(url: str) -> FetchResponse:
        calls.append(url)
        if "nationalarchives" in url:
            return FetchResponse(
                status=405,
                headers={"x-amzn-waf-action": "captcha", "content-type": "text/html"},
                body=b"<html>aws waf</html>",
                url=url,
            )
        return _ok(url, b"<html><h1>Index</h1></html>")

    def browser(url: str) -> FetchResponse:
        raise AssertionError(url)

    _prepared, result = _run(
        db,
        tmp_path,
        _raw(
            [
                _seed("https://example.test/start", role="index"),
                _seed(first, role="index_item"),
                _seed(second, role="index_item"),
            ]
        ),
        transport,
        browser=browser,
    )
    assert result["status"] in {"completed", "waiting"}
    assert calls == ["https://example.test/start", first]
    assert (first, "captcha") in _gap_reasons(db)
    assert (second, "host_challenged") in _gap_reasons(db)


def test_archive_hosts_try_https_before_http(db, tmp_path: Path):
    http_url = "http://webarchive.nationalarchives.gov.uk/ukgwa/1/http://example.test/a"
    https_url = "https://webarchive.nationalarchives.gov.uk/ukgwa/1/http://example.test/a"
    calls: list[str] = []

    def transport(url: str) -> FetchResponse:
        calls.append(url)
        if url == "https://example.test/start":
            return _ok(url, b"<html><h1>Index</h1></html>")
        if url == https_url:
            return _ok(url, b"<html><h1>Archived award</h1><p>The fee is published.</p>")
        raise AssertionError(url)

    def browser(url: str) -> FetchResponse:
        raise AssertionError(url)

    _prepared, result = _run(
        db,
        tmp_path,
        _raw(
            [
                _seed("https://example.test/start", role="index"),
                _seed(http_url, role="index_item"),
            ]
        ),
        transport,
        browser=browser,
    )
    assert result["status"] == "completed"
    assert calls == ["https://example.test/start", https_url]
    stored = db.execute(text("SELECT url FROM raw.fetch WHERE sha256 IS NOT NULL")).scalars().all()
    assert https_url in stored
    assert http_url not in stored


def test_a_shared_page_waits_for_the_orchestrator_then_both_rows_get_it(db, tmp_path: Path):
    from dataclasses import replace

    from regintel.agents.handoff import HandoffRuntime, export_pending, import_answers
    from regintel.agents.runtime import AgentTask

    cardiff = "https://example.test/spectrum/spectrum-awards/cardiff"
    manchester = "https://example.test/spectrum/spectrum-awards/manchester"
    shared = "https://example.test/spectrum/shared"

    def transport(url: str) -> FetchResponse:
        if url == _SPECTRUM_INDEX:
            return _ok(
                url,
                _ofcom(
                    "<table>"
                    f"<tr><td>3.6 GHz Cardiff</td><td><a href=\"{cardiff}\">Open</a></td></tr>"
                    f"<tr><td>3.6 GHz Manchester</td><td><a href=\"{manchester}\">Open</a></td></tr>"
                    "</table>"
                ),
            )
        if url == shared:
            return _ok(
                url,
                _ofcom("<h1>3.6 GHz Cardiff and Manchester</h1><p>Both cities were awarded.</p>"),
            )
        return FetchResponse(status=404, headers={}, body=b"missing", url=url)

    settings = replace(
        load_settings(),
        object_store_url=f"file://{tmp_path}/objects",
        agent_runtime="handoff",
    )
    agent = HandoffRuntime(settings)
    prepared, result = _run(
        db,
        tmp_path,
        _raw(
            [
                _seed(_SPECTRUM_INDEX, role="index"),
                _seed(shared, role="index_item"),
            ]
        ),
        transport,
        agent=agent,
    )
    assert result["status"] == "completed"
    assert _gap_detail(db, cardiff, "award_page_missing") == "pending_match"
    assert _gap_detail(db, manchester, "award_page_missing") == "pending_match"
    assert (shared, "reason_not_found") not in _gap_reasons(db)
    out = tmp_path / "pending.jsonl"
    assert export_pending(db, out, run_id=prepared["run_id"]) == 1
    line = json.loads(out.read_text(encoding="utf-8").splitlines()[0])
    assert line["kind"] == "award_match"
    assert line["inputs"]["title"] == "3.6 GHz Cardiff and Manchester"
    assert "Both cities were awarded." in line["inputs"]["main_text"]
    assert {row["title"] for row in line["inputs"]["rows"] if row["candidate"]} == {
        "3.6 GHz Cardiff",
        "3.6 GHz Manchester",
    }
    bad = tmp_path / "bad.jsonl"
    bad.write_text(
        json.dumps(
            {
                "request_id": line["request_id"],
                "row_ids": [row["id"] for row in line["inputs"]["rows"]],
                "none": False,
                "not_an_award": False,
                "evidence_span": "this span was not on the page",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    rejected = import_answers(db, settings, bad)
    assert rejected["ok"] is False
    assert rejected["results"][0]["status"] == "span_unverified"
    answer = tmp_path / "answer.jsonl"
    answer.write_text(
        json.dumps(
            {
                "request_id": line["request_id"],
                "row_ids": [row["id"] for row in line["inputs"]["rows"]],
                "none": False,
                "not_an_award": False,
                "evidence_span": "Cardiff and Manchester",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    assert import_answers(db, settings, answer)["applied"] == 1
    done = execute_discover(
        db,
        prepared["run_id"],
        transport=transport,
        store=ObjectStore(f"file://{tmp_path}/objects"),
        egress="vm",
        operator="test",
        host_delay_s=0,
        agent=agent,
    )
    assert done["status"] == "completed"
    assert (cardiff, "award_page_missing") not in _gap_reasons(db)
    assert (manchester, "award_page_missing") not in _gap_reasons(db)
    rows = {item.get("award"): item for item in _reconciliation(db) if item.get("award")}
    assert rows["3.6 GHz Cardiff"].get("page_url") == shared
    assert rows["3.6 GHz Manchester"].get("page_url") == shared
    later = tmp_path / "reasons.jsonl"
    assert export_pending(db, later, run_id=prepared["run_id"]) == 2
    kinds = [json.loads(raw)["kind"] for raw in later.read_text(encoding="utf-8").splitlines()]
    assert kinds == ["award_reason", "award_reason"]
    again = agent.complete(
        db,
        AgentTask(
            task="page_understanding",
            prompt="cached",
            kind="award_match",
            inputs=line["inputs"],
            run_id=prepared["run_id"],
        ),
    )
    assert again.ok is True
    assert "Cardiff and Manchester" in again.text


def test_a_related_page_is_not_an_award_and_a_null_match_keeps_the_scores(db, tmp_path: Path):
    from dataclasses import replace

    from regintel.agents.handoff import HandoffRuntime, export_pending, import_answers

    award = "https://example.test/spectrum/spectrum-awards/800"
    above = "https://example.test/spectrum/above-5"

    def transport(url: str) -> FetchResponse:
        if url == _SPECTRUM_INDEX:
            return _ok(
                url,
                _ofcom(f'<table><tr><td>800 MHz</td><td><a href="{award}">Closed</a></td></tr></table>'),
            )
        if url == award:
            return _ok(url, _ofcom("<h1>800 MHz</h1><p>The band was awarded.</p>"))
        if url == above:
            return _ok(url, _ofcom("<h1>Above 5 GHz</h1><p>This note is about higher frequencies.</p>"))
        return FetchResponse(status=404, headers={}, body=b"missing", url=url)

    settings = replace(
        load_settings(),
        object_store_url=f"file://{tmp_path}/objects",
        agent_runtime="handoff",
    )
    agent = HandoffRuntime(settings)
    prepared, _result = _run(
        db,
        tmp_path,
        _raw(
            [
                _seed(_SPECTRUM_INDEX, role="index"),
                _seed(award, role="index_item"),
                _seed(above, role="index_item"),
            ]
        ),
        transport,
        agent=agent,
    )
    assert _gap_detail(db, award, "award_page_missing") is None
    assert (award, "reason_not_found") not in _gap_reasons(db)
    out = tmp_path / "pending.jsonl"
    assert export_pending(db, out, run_id=prepared["run_id"]) == 1
    line = json.loads(out.read_text(encoding="utf-8").splitlines()[0])
    assert line["kind"] == "award_match"
    assert line["inputs"]["url"] == above
    answer = tmp_path / "answer.jsonl"
    answer.write_text(
        json.dumps(
            {
                "request_id": line["request_id"],
                "row_ids": None,
                "none": True,
                "not_an_award": True,
                "evidence_span": "Above 5 GHz",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    assert import_answers(db, settings, answer)["applied"] == 1
    done = execute_discover(
        db,
        prepared["run_id"],
        transport=transport,
        store=ObjectStore(f"file://{tmp_path}/objects"),
        egress="vm",
        operator="test",
        host_delay_s=0,
        agent=agent,
    )
    assert done["status"] == "completed"
    names = {item.get("award") for item in _reconciliation(db)}
    assert "Above 5 GHz" not in names
    assert not any(item.get("index_unlisted") for item in _reconciliation(db))
    reasons = tmp_path / "reasons.jsonl"
    assert export_pending(db, reasons, run_id=prepared["run_id"]) == 1
    exported = [json.loads(raw) for raw in reasons.read_text(encoding="utf-8").splitlines()]
    assert exported[0]["kind"] == "award_reason"
    assert exported[0]["inputs"]["award_name"] == "800 MHz"


def test_a_null_match_records_the_title_and_the_candidate_scores(db, tmp_path: Path):
    from dataclasses import replace

    from regintel.agents.handoff import HandoffRuntime, export_pending, import_answers

    award = "https://example.test/spectrum/spectrum-awards/800"
    note = "https://example.test/spectrum/note"

    def transport(url: str) -> FetchResponse:
        if url == _SPECTRUM_INDEX:
            return _ok(
                url,
                _ofcom(f'<table><tr><td>800 MHz</td><td><a href="{award}">Closed</a></td></tr></table>'),
            )
        if url == award:
            return _ok(url, _ofcom("<h1>800 MHz</h1><p>The band was awarded.</p>"))
        if url == note:
            return _ok(url, _ofcom("<h1>Award statement</h1><p>No band is named in the title.</p>"))
        return FetchResponse(status=404, headers={}, body=b"missing", url=url)

    settings = replace(
        load_settings(),
        object_store_url=f"file://{tmp_path}/objects",
        agent_runtime="handoff",
    )
    agent = HandoffRuntime(settings)
    prepared, _result = _run(
        db,
        tmp_path,
        _raw(
            [
                _seed(_SPECTRUM_INDEX, role="index"),
                _seed(award, role="index_item"),
                _seed(note, role="index_item"),
            ]
        ),
        transport,
        agent=agent,
    )
    out = tmp_path / "pending.jsonl"
    assert export_pending(db, out, run_id=prepared["run_id"]) == 1
    line = json.loads(out.read_text(encoding="utf-8").splitlines()[0])
    answer = tmp_path / "null.jsonl"
    answer.write_text(
        json.dumps(
            {
                "request_id": line["request_id"],
                "row_ids": None,
                "none": None,
                "not_an_award": None,
                "evidence_span": None,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    stored = import_answers(db, settings, answer)
    assert stored["results"][0]["status"] == "null"
    execute_discover(
        db,
        prepared["run_id"],
        transport=transport,
        store=ObjectStore(f"file://{tmp_path}/objects"),
        egress="vm",
        operator="test",
        host_delay_s=0,
        agent=agent,
    )
    gap = next(item for item in _gap_groups(db) if item.get("why") == "ambiguous_award_match")
    assert gap["what"] == note
    assert gap["title"] == "Award statement"
    assert gap["detail"] == "Award statement"
    assert gap["candidates"]
    assert all("score" in row and "title" in row for row in gap["candidates"])
    assert not any(item.get("index_unlisted") for item in _reconciliation(db))


def test_a_cloudflare_410_does_not_stop_the_host(db, tmp_path: Path):
    missing = "https://cdn.example.test/gone"
    kept = "https://cdn.example.test/kept"
    calls: list[str] = []

    def transport(url: str) -> FetchResponse:
        calls.append(url)
        if url == missing:
            return FetchResponse(
                status=410,
                headers={"cf-ray": "abc", "server": "cloudflare"},
                body=b"gone",
                url=url,
            )
        if url == kept:
            return _ok(url, b"<html><h1>Kept</h1></html>")
        return FetchResponse(status=404, headers={"cf-ray": "abc"}, body=b"missing", url=url)

    _prepared, result = _run(
        db,
        tmp_path,
        _raw(
            [
                _seed(missing, role="index"),
                _seed(kept, role="index_item"),
            ]
        ),
        transport,
    )
    assert result["status"] == "completed"
    assert calls[:2] == [missing, kept]
    assert (missing, "not_found") in _gap_reasons(db)
    assert (kept, "host_challenged") not in _gap_reasons(db)
    assert (missing, "host_challenged") not in _gap_reasons(db)
