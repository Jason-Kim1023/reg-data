"""A browser-saved tabular file loads through the spec, and a captcha waits."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from sqlalchemy import text

from regintel.config import load_settings
from regintel.connectors.spec_loader import find_spec
from regintel.fetch.http import FetchResponse
from regintel.ingest.tabular import _load_live, probe_table
from regintel.runtime.import_existing import import_existing
from regintel.runtime.onboard import onboard_target

_OFCOM = "ofcom.spectrum_auction:auction=700mhz-2021"
_AUCTION = "fcc.auction:auction=105"
_NOTICE_URL = (
    "https://www.ofcom.org.uk/siteassets/resources/documents/spectrum/spectrum-management/"
    "spectrum-awards/700-mhz-and-3.6-3.8-ghz/notices/notice-reg-121.pdf?v=326352"
)
_AUCTION_URL = (
    "https://auctiondata.fcc.gov/public/projects/auction105/static_files/results_by_license.zip/download"
)
_NOTICE = Path("samples/ofcom/700mhz-2021/notice-reg-121.md")
_ZIP = Path("samples/auctions/auction105_results_by_license.zip")


def _challenge(url: str) -> FetchResponse:
    body = (
        b"<!doctype html><html><head><title>Just a moment...</title></head><body>cf-challenge</body></html>"
    )
    return FetchResponse(
        403,
        {"Content-Type": "text/html; charset=UTF-8", "cf-mitigated": "challenge"},
        body,
        url,
    )


def _pdf(path: Path, text: str) -> None:
    import pymupdf

    doc = pymupdf.open()
    page = doc.new_page(width=2400, height=max(800, 14 * (text.count("\n") + 4)))
    y = 40
    for line in text.splitlines():
        page.insert_text((36, y), line, fontsize=9)
        y += 12
    doc.save(path)
    doc.close()


def test_a_different_egress_retries_the_same_run(db):
    box = replace(load_settings(), live_http=True, history_mode="full_history", egress="box")
    calls = {"n": 0}
    body = _NOTICE.read_bytes()

    def transport(url: str) -> FetchResponse:
        calls["n"] += 1
        if calls["n"] == 1:
            return _challenge(url)
        return FetchResponse(200, {"Content-Type": "text/plain"}, body, url)

    stopped = onboard_target(db, _OFCOM, settings=box, confirm_sample_backfill=True, transport=transport)
    assert stopped.status == "waiting_approval"
    vm = replace(box, egress="vm")
    loaded = onboard_target(db, _OFCOM, settings=vm, confirm_sample_backfill=True, transport=transport)
    assert loaded.status == "completed", loaded.detail
    assert loaded.run_id == stopped.run_id
    # The case is the notice plus two bid files. Each attempt reads every file.
    assert calls["n"] == 6
    rows = db.execute(
        text("SELECT count(*) FROM raw.source_record WHERE record_type = 'licence_block'")
    ).scalar_one()
    assert rows == 10


def test_blocked_get_includes_content_type():
    spec = find_spec(_OFCOM)
    loaded = _load_live(spec, _challenge)
    assert loaded["reason"] == "captcha"
    assert loaded["http_status"] == 403
    assert str(loaded["content_type"]).startswith("text/html")


def test_captcha_waits_and_a_saved_pdf_supersedes_the_gap(db, tmp_path):
    settings = replace(load_settings(), live_http=True, history_mode="full_history", egress="box")
    calls = {"n": 0}

    def transport(url: str) -> FetchResponse:
        calls["n"] += 1
        return _challenge(url)

    stopped = onboard_target(db, _OFCOM, settings=settings, confirm_sample_backfill=True, transport=transport)
    assert stopped.status == "waiting_approval", stopped.detail
    assert stopped.detail["gate"] == "access_block"
    assert str(stopped.detail["content_type"]).startswith("text/html")
    assert calls["n"] == 3

    run = db.execute(
        text("SELECT status, state FROM workflow.workflow_run WHERE run_id = :id"),
        {"id": stopped.run_id},
    ).one()
    assert run.status == "waiting"
    assert run.state == "BLOCKED_NEEDS_HUMAN"
    step = db.execute(
        text(
            "SELECT status FROM workflow.workflow_step WHERE run_id = :id AND step_name = 'gate:access_block'"
        ),
        {"id": stopped.run_id},
    ).scalar_one()
    assert step == "waiting_approval"
    observed = db.execute(
        text(
            """
            SELECT outcome, egress, content_type_ok
              FROM (
                SELECT outcome, egress, content_sha256 IS NOT NULL AS content_type_ok
                  FROM registry.access_observation
                 WHERE url = :url
              ) s
            """
        ),
        {"url": _NOTICE_URL},
    ).one()
    assert observed.outcome == "captcha"
    assert observed.egress == "box"

    again = onboard_target(db, _OFCOM, settings=settings, confirm_sample_backfill=True, transport=transport)
    assert again.status == "waiting_approval"
    assert again.detail.get("resumed") is True
    assert calls["n"] == 3

    from uuid import uuid4

    other = uuid4()
    db.execute(
        text(
            """
            INSERT INTO registry.source (
                source_id, source_key, authority_id, name, source_type, lifecycle_state
            )
            SELECT :id, 'example.other', authority_id, name, source_type, lifecycle_state
              FROM registry.source
             WHERE source_key = 'ofcom.spectrum_auction'
            """
        ),
        {"id": other},
    )
    db.execute(
        text("UPDATE workflow.workflow_run SET source_id = :source WHERE run_id = :run"),
        {"source": other, "run": stopped.run_id},
    )

    pdf = tmp_path / "notice-reg-121.pdf"
    _pdf(pdf, _NOTICE.read_text(encoding="utf-8"))
    loaded = import_existing(
        db,
        _OFCOM,
        settings=settings,
        file=str(pdf),
        source_url=_NOTICE_URL,
        obtained_via="browser_download",
    )
    assert loaded["ok"] is True, loaded
    assert loaded["records"] == 10
    assert loaded["blocked_runs_closed"] == 1
    closed_run = db.execute(
        text("SELECT status, state FROM workflow.workflow_run WHERE run_id = :id"),
        {"id": stopped.run_id},
    ).one()
    assert closed_run.status == "completed"
    assert closed_run.state == "COMPLETED"
    assert loaded["egress"] == "box"
    assert loaded["obtained_via"] == "browser_download"
    assert loaded["sha256"]

    capture = db.execute(
        text("SELECT capture FROM evidence.provenance WHERE capture <> '{}'::jsonb LIMIT 1")
    ).scalar_one()
    assert capture["url"] == _NOTICE_URL
    assert capture["sha256"] == loaded["sha256"]
    assert capture["obtained_via"] == "browser_download"
    assert capture["egress"] == "box"
    ok = db.execute(
        text(
            """
            SELECT outcome, obtained_via, content_sha256, note, egress
              FROM registry.access_observation
             WHERE outcome = 'ok'
            """
        )
    ).one()
    assert ok.obtained_via == "browser_download"
    assert ok.content_sha256 == loaded["sha256"]
    assert ok.note == "ok via browser"
    assert ok.egress == "box"
    reports = (
        db.execute(
            text("SELECT gaps FROM quality.coverage_report WHERE run_id = :id"),
            {"id": stopped.run_id},
        )
        .scalars()
        .all()
    )
    captcha = [
        gap
        for report in reports
        for gap in (report or [])
        if isinstance(gap, dict) and gap.get("why") == "captcha"
    ]
    assert len(captcha) == 1
    assert captcha[0]["superseded_by"] == loaded["sha256"]
    assert captcha[0]["obtained_via"] == "browser_download"

    second = import_existing(
        db,
        _OFCOM,
        settings=settings,
        file=str(pdf),
        source_url=_NOTICE_URL,
        obtained_via="browser_download",
    )
    assert second["ok"] is True
    assert second["records"] == 0
    assert second["skipped"] == 10
    assert (
        db.execute(
            text("SELECT count(*) FROM raw.source_record WHERE record_type = 'licence_block'")
        ).scalar_one()
        == 10
    )


def test_auction_zip_uses_the_same_import(db):
    settings = replace(load_settings(), egress="box")
    loaded = import_existing(
        db,
        _AUCTION,
        settings=settings,
        file=str(_ZIP),
        source_url=_AUCTION_URL,
        obtained_via="browser_download",
    )
    assert loaded["ok"] is True, loaded
    assert loaded["records"] == 3
    second = import_existing(
        db,
        _AUCTION,
        settings=settings,
        file=str(_ZIP),
        source_url=_AUCTION_URL,
        obtained_via="browser_download",
    )
    assert second["records"] == 0
    assert second["skipped"] == 3
    currencies = db.execute(
        text(
            """
            SELECT attrs->>'price_currency'
              FROM canonical.authorization_v
             WHERE superseded_at IS NULL
            """
        )
    ).scalars().all()
    assert currencies == ["USD", "USD", "USD"]
    db.execute(
        text(
            """
            UPDATE canonical.authorization_v
               SET attrs = attrs - 'price_currency'
             WHERE superseded_at IS NULL
            """
        )
    )
    again = import_existing(
        db,
        _AUCTION,
        settings=settings,
        file=str(_ZIP),
        source_url=_AUCTION_URL,
        obtained_via="browser_download",
    )
    assert again["ok"] is True
    assert again["currency_filled"] == 3
    restored = db.execute(
        text(
            """
            SELECT count(*)
              FROM canonical.authorization_v
             WHERE superseded_at IS NULL
               AND attrs->>'price_currency' = 'USD'
            """
        )
    ).scalar_one()
    assert restored == 3


def test_probe_records_the_live_get(db, monkeypatch):
    spec = find_spec(_AUCTION)

    def fake(_spec, _transport):
        body = b"<!doctype html><title>Just a moment...</title>"
        return {
            "ok": False,
            "rows": [],
            "reason": "captcha",
            "reported": 0,
            "body": body,
            "url": _AUCTION_URL,
            "http_status": 403,
            "content_type": "text/html; charset=UTF-8",
        }

    monkeypatch.setattr("regintel.ingest.tabular._load_live", fake)
    result = probe_table(spec, replace(load_settings(), egress="vm"), live=True, session=db)
    assert result["content_type"] == "text/html; charset=UTF-8"
    assert result["reason"] == "captcha"
    row = db.execute(
        text(
            """
            SELECT outcome, egress, obtained_via, http_status
              FROM registry.access_observation
             WHERE url = :url
            """
        ),
        {"url": _AUCTION_URL},
    ).one()
    assert row.outcome == "captcha"
    assert row.egress == "vm"
    assert row.obtained_via == "http"
    assert row.http_status == 403


def test_probe_records_a_successful_get(db, monkeypatch):
    spec = find_spec(_AUCTION)
    body = b"auction_id,license\n105,AAA\n"

    def fake(_spec, _transport):
        return {
            "ok": True,
            "rows": [{"auction_id": "105", "license": "AAA"}],
            "reported": 1,
            "body": body,
            "url": _AUCTION_URL,
            "http_status": 200,
            "content_type": "text/csv",
        }

    monkeypatch.setattr("regintel.ingest.tabular._load_live", fake)
    result = probe_table(spec, replace(load_settings(), egress="vm", live_http=True), live=True, session=db)
    assert result["ok"] is True
    assert result["live"] is True
    row = db.execute(
        text(
            """
            SELECT outcome, egress, obtained_via, http_status, note
              FROM registry.access_observation
             WHERE url = :url
            """
        ),
        {"url": _AUCTION_URL},
    ).one()
    assert row.outcome == "ok"
    assert row.egress == "vm"
    assert row.obtained_via == "http"
    assert row.http_status == 200
    assert row.note == "ok"


def test_a_failed_access_run_closes_and_a_plain_failure_stays(db):
    from regintel.runtime.import_existing import _complete_blocked_onboards
    from regintel.runtime.ingest_shared import write_coverage
    from regintel.runtime.platform import seed_platform
    from regintel.workflow.engine import create_request, create_run, set_run

    platform = seed_platform(db)
    source = platform.sources["ofcom.spectrum_auction"]
    scope = "ofcom.auction.700mhz-2021"

    def open_run(key: str, status: str, state: str):
        request_id = create_request(
            db,
            target_ref=f"ofcom.spectrum_auction/{scope}",
            idempotency_key=f"req:{key}",
            history_mode="full_history",
            requested_by="test",
        )
        run_id = create_run(
            db,
            request_id=request_id,
            source_id=source,
            scope_key=scope,
            idempotency_key=f"run:{key}",
        )
        set_run(db, run_id, state=state, status=status)
        return run_id

    access = open_run("access", "failed", "FAILED")
    write_coverage(
        db,
        run_id=access,
        source_id=source,
        scope_key=scope,
        history_mode="full_history",
        summary={},
        gaps=[{"what": "notice", "why": "captcha"}],
    )
    plain = open_run("plain", "failed", "FAILED")
    write_coverage(
        db,
        run_id=plain,
        source_id=source,
        scope_key=scope,
        history_mode="full_history",
        summary={},
        gaps=[{"what": "notice", "why": "parser"}],
    )
    open_run("observed", "failed", "BLOCKED_NEEDS_HUMAN")
    db.execute(
        text(
            """
            INSERT INTO registry.access_observation (source_id, host, url, egress, http_status, outcome, note)
            VALUES (:source, 'www.ofcom.org.uk', 'https://example.test/notice', 'box', 403, 'captcha', 'challenge')
            """
        ),
        {"source": source},
    )
    assert _complete_blocked_onboards(db, scope) == 2
    rows = {
        row.idempotency_key: row.status
        for row in db.execute(
            text("SELECT idempotency_key, status FROM workflow.workflow_run WHERE scope_key = :scope"),
            {"scope": scope},
        )
    }
    assert rows["run:access"] == "completed"
    assert rows["run:plain"] == "failed"
    assert rows["run:observed"] == "completed"
