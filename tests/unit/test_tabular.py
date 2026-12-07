"""A header-row file maps through the spec, with no source name in the engine."""

from __future__ import annotations

import io
import zipfile
from dataclasses import replace
from uuid import UUID

from sqlalchemy import text

from regintel.config import load_settings
from regintel.connectors.spec_check import validate_spec_document
from regintel.connectors.spec_loader import load_specs
from regintel.ingest.tabular import ingest_tabular, table_from_bytes
from regintel.runtime.onboard import onboard_target
from regintel.runtime.platform import seed_platform

_SPEC = """
spec_format_version: "1.0"
status: active
source: {key: example.table, name: "Example table", source_type: other, authority: EXAMPLE, jurisdiction: US}
scope:
  key: example.rows
  description: "Two awards in a header-row file."
fixtures:
  file: rows.csv
access:
  kind: bulk_file
  base_url: "https://example.test/files"
  is_official_feed: true
  auth: none
  allowed_methods: [GET, HEAD]
  egress_allowlist: [example.test]
  robots: allow
fetch:
  template: tabular_file
  mode: http
  files:
    - {role: full, url: "https://example.test/files/rows.csv", archive: none}
  parse:
    format: csv
    attachment_columns: [exhibit]
  limits: {sample: 20, full: null}
  politeness: {max_requests_per_min: 60, max_concurrency: 1, min_delay_ms: 0, respect_robots: true, user_agent: "RegIntelBot/0.1 (+mailto:ops@example.invalid)"}
update: {style: full_snapshot}
records:
  - name: award
    grain: one row
    key: [license]
    fields:
      - {name: holder, type: string, path: holder}
      - {name: frn, type: string, path: frn}
      - {name: license, type: string, path: license}
      - {name: gross, type: string, path: gross}
      - {name: net, type: string, path: net}
      - {name: low_hz, type: decimal, path: low_hz}
      - {name: high_hz, type: decimal, path: high_hz}
      - {name: exhibit, type: string, path: exhibit}
mapping:
  ontology_version: "1.0.0"
  natural_key: "{license}"
  record_type: award
  entities:
    - from: file
      concept: Proceeding
      identifiers: [{value: "'batch-1'", scheme: example.batch}]
      rules: {title: "'Example round'", status: "'closed'"}
    - from: file
      concept: Event
      rules: {event_kind: "'notice'", occurred_at: "'2020-08-25'", description: "'results published'"}
    - from: row
      concept: Party
      identifiers: [{column: frn, scheme: example.frn}]
      rules: {display_name: holder, party_kind: "'organization'"}
    - from: row
      concept: Authorization
      subtype: license
      identifiers: [{column: license, scheme: example.license}]
      rules: {status: "'granted'", service: "'example'", gross: gross, net: net}
    - from: row
      concept: SpectrumAssignment
      identifiers: [{column: license, scheme: example.spectrum}]
      rules: {freq_low_hz: low_hz, freq_high_hz: high_hz}
  relationships:
    - {type: holds, from: Party, to: Authorization}
    - {type: assigned_spectrum, from: Authorization, to: SpectrumAssignment}
    - {type: resulted_in, from: Event, to: Authorization}
provenance:
  locator: {row: "{license}"}
  timestamps: {source_published_at: "2020-08-25", legal_effective_at: null}
"""

_CSV = """holder,frn,license,gross,net,low_hz,high_hz,exhibit
North Wind,0001,L-1,10,8,3550000000,3650000000,https://example.test/files/l1
North Wind,0001,L-2,12,9,3550000000,3650000000,https://example.test/files/l2
"""


def _layout(tmp_path, csv: str = _CSV):
    spec_path = tmp_path / "example.spec.yaml"
    spec_path.write_text(_SPEC, encoding="utf-8")
    (tmp_path / "rows.csv").write_text(csv, encoding="utf-8")
    settings = replace(
        load_settings(),
        specs_dir=tmp_path,
        fixtures_dir=tmp_path,
        live_http=False,
        history_mode="full_history",
    )
    return settings


def test_html_is_not_a_table_and_a_zip_member_is():
    spec = {"fetch": {"files": [{"archive": "zip", "member_pattern": "rows"}], "parse": {"format": "csv"}}}
    html = table_from_bytes(b"<!DOCTYPE html><html></html>", spec, content_type="text/html")
    assert html["ok"] is False
    assert html["reason"] == "unexpected_media"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("rows.csv", "holder,frn\nNorth,1\n")
    parsed = table_from_bytes(buffer.getvalue(), spec)
    assert parsed["ok"] is True
    assert parsed["reported"] == 1
    assert parsed["rows"][0]["holder"] == "North"


def test_onboard_maps_rows_and_a_changed_price_is_a_new_version(db, tmp_path):
    settings = _layout(tmp_path)
    spec = load_specs(settings.specs_dir)[0]
    assert validate_spec_document(spec)["ok"] is True
    result = onboard_target(db, "example.table", settings=settings, confirm_sample_backfill=True)
    assert result.status == "completed", result.detail
    assert result.detail["records"] == 2
    assert result.detail["reported"] == 2
    assert result.detail["attachments_planned"] == 2
    assert db.execute(text("SELECT count(*) FROM raw.source_record")).scalar_one() == 2
    assert db.execute(text("SELECT count(*) FROM canonical.party_v WHERE superseded_at IS NULL")).scalar_one() == 1
    assert db.execute(text("SELECT count(*) FROM canonical.proceeding_v")).scalar_one() == 1
    assert db.execute(text("SELECT count(*) FROM canonical.event_v")).scalar_one() == 1
    assert db.execute(text("SELECT count(*) FROM canonical.authorization_v WHERE superseded_at IS NULL")).scalar_one() == 2
    assert db.execute(text("SELECT count(*) FROM canonical.spectrum_assignment_v")).scalar_one() == 2
    assert db.execute(text("SELECT count(*) FROM graph.relationship_v WHERE rel_type = 'holds'")).scalar_one() == 2
    prices = db.execute(text("SELECT attrs->>'gross' FROM canonical.authorization_v ORDER BY attrs->>'gross'")).scalars().all()
    assert prices == ["10", "12"]
    parents = db.execute(
        text("SELECT source_url, parent_record_id IS NOT NULL FROM workflow.harvest_item ORDER BY source_url")
    ).all()
    assert [row[0] for row in parents] == ["https://example.test/files/l1", "https://example.test/files/l2"]
    assert all(row[1] for row in parents)

    again = onboard_target(db, "example.table", settings=settings, confirm_sample_backfill=True)
    assert again.detail.get("resumed") == "already_completed"
    assert db.execute(text("SELECT count(*) FROM raw.source_record")).scalar_one() == 2

    changed = _CSV.replace("L-1,10,8", "L-1,11,8")
    settings = _layout(tmp_path, changed)
    platform = seed_platform(db, load_specs(settings.specs_dir))
    detail = ingest_tabular(db, settings, platform, load_specs(settings.specs_dir)[0], UUID(result.run_id))
    assert detail["records"] == 2
    assert db.execute(text("SELECT count(*) FROM raw.source_record")).scalar_one() == 3
    current = db.execute(
        text(
            """
            SELECT attrs->>'gross' FROM canonical.authorization_v
             WHERE superseded_at IS NULL
             ORDER BY attrs->>'gross'
            """
        )
    ).scalars().all()
    assert current == ["11", "12"]
    assert db.execute(text("SELECT count(*) FROM canonical.authorization_v")).scalar_one() == 3


def test_limit_caps_the_walk_and_reports_the_file_total(db, tmp_path):
    settings = _layout(tmp_path)
    result = onboard_target(db, "example.rows", settings=settings, confirm_sample_backfill=True, limit=1)
    assert result.status == "completed", result.detail
    assert result.detail["records"] == 1
    assert result.detail["reported"] == 2
    assert result.detail["capped"] is True
    assert db.execute(text("SELECT count(*) FROM raw.source_record")).scalar_one() == 1
