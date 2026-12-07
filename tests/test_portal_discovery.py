"""Home-list file numbers are table cells and JSON fields, not prose."""

from __future__ import annotations

import json
from pathlib import Path

from regintel.config import load_settings
from regintel.connectors.discover import discovery_rules
from regintel.connectors.icfs_page import parse_icfs_record
from regintel.connectors.spec_loader import find_spec, load_specs
from regintel.connectors.templates.portal_crawl import crawl_portal, profile_from_spec
from regintel.fetch.http import FetchResponse
from regintel.fetch.store import store_for
from regintel.runtime.icfs_ingest import _persist_icfs, icfs_fetch_policy
from regintel.runtime.ingest_shared import _ingest_run
from regintel.runtime.platform import ensure_scope, seed_platform
from regintel.workflow.engine import create_request, create_run

_REAL = (
    "SAT-LOA-20261204-00470",
    "SAT-MOD-20261203-00468",
    "SAT-STA-20261202-00461",
)
_TYPOS = (
    "SAT-LOC-20260108-00016",
    "SAT-LOA-20250701-00016",
    "SAT-PDF-20260702-00271",
)


def _rules():
    settings = load_settings()
    spec = find_spec("fcc.icfs:service=sat", load_specs(settings.specs_dir))
    return spec, discovery_rules(spec)


def test_a_real_home_capture_keeps_attachment_names_out_of_the_queue():
    spec, rules = _rules()
    raw = Path("samples/icfs/home_network.json").read_text(encoding="utf-8")
    parsed = parse_icfs_record(raw, spec["fetch"]["home"], discover=rules)
    assert "SCL-LIC-20200827-00038" not in parsed["file_numbers"]
    for typo in _TYPOS:
        assert typo not in parsed["file_numbers"]


def test_table_cells_and_xhr_fields_are_file_numbers_and_typos_are_not():
    _spec, rules = _rules()
    home = """
    <table>
      <tr><td>SAT-LOA-20261204-00470</td><td>Example Carrier</td></tr>
      <tr><td>SAT-MOD-20261203-00468</td><td>Other Carrier</td></tr>
      <tr><th>SAT-STA-20261202-00461</th><th>Third Carrier</th></tr>
    </table>
    <p>The comment cites SAT-LOC-20260108-00016 and SAT-LOA-20250701-00016.</p>
    <a href="https://api-prod.fcc.gov/icfs-attachment/exp/api/v1/abc">SAT-PDF-20260702-00271.pdf</a>
    """
    body = json.dumps(
        {
            "result": {
                "data": {
                    "list": [
                        {
                            "extra_file_numbers": {
                                "display_value": "SAT-LOA-20261204-00470, SES-STA-20261204-03164"
                            }
                        }
                    ]
                }
            }
        }
    )
    capture = {
        "url": "https://example.test/icfs?id=ibfs_home",
        "xhr": [{"body": body, "post": ""}],
        "links": [
            ["SAT-PDF-20260702-00271.pdf", "https://api-prod.fcc.gov/icfs-attachment/exp/api/v1/abc"],
            ["comment mentions SAT-LOC-20260108-00016", "https://example.test/note"],
        ],
        "comment": "See SAT-LOA-20250701-00016 in the narrative.",
    }
    from_html = parse_icfs_record(home, capture["url"], discover=rules)
    from_xhr = parse_icfs_record(json.dumps(capture), capture["url"], discover=rules)
    for number in _REAL:
        assert number in from_html["file_numbers"]
    assert "SES-STA-20261204-03164" in from_xhr["file_numbers"]
    assert "SAT-LOA-20261204-00470" in from_xhr["file_numbers"]
    for typo in _TYPOS:
        assert typo not in from_html["file_numbers"]
        assert typo not in from_xhr["file_numbers"]


def test_a_table_home_opens_the_limit(db):
    settings = load_settings()
    spec = find_spec("fcc.icfs:service=sat", load_specs(settings.specs_dir))
    platform = ensure_scope(db, seed_platform(db, load_specs(settings.specs_dir)), spec)
    store = store_for(settings)
    source_id = platform.sources[spec["source"]["key"]]
    run_id = create_run(
        db,
        request_id=create_request(
            db,
            target_ref="fcc.icfs/icfs.sat",
            idempotency_key="portal-cells",
            history_mode="full_history",
            requested_by="test",
        ),
        source_id=source_id,
        scope_key=spec["scope"]["key"],
        idempotency_key="portal-cells-run",
    )
    _ingest_run(db, platform.versions[spec["scope"]["key"]], run_id)
    home = (
        "<table>"
        + "".join(f"<tr><td>{number}</td></tr>" for number in _REAL)
        + "</table><p>Ignore SAT-LOC-20260108-00016 and SAT-PDF-20260702-00271.pdf</p>"
    )
    opened: list[str] = []

    def transport(url: str) -> FetchResponse:
        opened.append(url)
        if "ibfs_home" in url:
            return FetchResponse(200, {"content-type": "text/html"}, home.encode(), url)
        return FetchResponse(
            200,
            {"content-type": "text/html"},
            b"<html>Related Filings Applicant: Example Carrier</html>",
            url,
        )

    policy = icfs_fetch_policy(spec, (), True)
    result = crawl_portal(
        db,
        settings,
        platform,
        store,
        run_id,
        policy,
        transport,
        profile=profile_from_spec(spec),
        persist=lambda ingest_id, parsed, raw: _persist_icfs(
            db, platform, spec, ingest_id, parsed, raw, store=store
        ),
        limit=3,
    )
    assert result["applications"] == list(_REAL)
    assert result["skipped"] == []
    assert len(opened) == 4
    for typo in _TYPOS:
        assert not any(typo in url for url in opened)
