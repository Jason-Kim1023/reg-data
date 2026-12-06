"""Access ladder for attachments. The browser download itself is still planned."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from regintel.connectors.document_harvest import decide_document_access, host_stance, refuse_evasion
from regintel.connectors.spec_loader import find_spec
from regintel.fetch.guard import EgressDenied

ROOT = Path(__file__).resolve().parents[1]


def test_document_access_ladder_never_evades():
    assert decide_document_access().action == "get"
    assert decide_document_access(scripted_status=200).action == "store"
    assert decide_document_access(scripted_status=429).action == "retry"
    assert decide_document_access(scripted_status=500).action == "retry"

    refused = decide_document_access(scripted_status=403)
    assert refused.action == "browser_download"
    assert refused.evade is False
    assert decide_document_access(scripted_challenge="captcha").action == "browser_download"

    stored = decide_document_access(scripted_status=403, browser_status=200)
    assert stored.action == "store"
    assert decide_document_access(scripted_status=403, browser_status=429).action == "retry"

    for decision in (
        decide_document_access(scripted_status=403, browser_status=403),
        decide_document_access(scripted_status=403, browser_challenge="captcha"),
        decide_document_access(scripted_status=403, browser_challenge="login"),
        decide_document_access(scripted_status=403, browser_challenge="challenge"),
    ):
        assert decision.action == "gap"
        assert decision.evade is False

    for action in ("rotate_ip", "spoof_client", "borrowed_cookie"):
        with pytest.raises(EgressDenied) as denied:
            refuse_evasion(action)
        assert denied.value.rule == "no_access_bypass"


def test_specs_use_harvest_modes():
    ecfs = find_spec("ecfs.docket.23-320")["access"]["document_hosts"]
    upload = "https://www.fcc.gov/ecfs/document/26110069623/1"
    official = "https://docs.fcc.gov/public/attachments/DA-25-613A1.pdf"
    assert host_stance(ecfs, upload) == "browser_download"
    assert host_stance(ecfs, official) == "in_scope"

    exhibit = "https://api-prod.fcc.gov/icfs-attachment/exp/api/v1/abc123"
    assert host_stance(find_spec("icfs.sat")["access"]["document_hosts"], exhibit) == "in_scope"
    els = "https://apps.fcc.gov/oetcf/els/reports/GenericSearch.cfm"
    assert host_stance(find_spec("els.part5")["access"]["document_hosts"], els) == "blocked"

    schema = yaml.safe_load(
        (ROOT / "src" / "regintel" / "contracts" / "source_spec.schema.yaml").read_text(encoding="utf-8")
    )
    enum = schema["properties"]["access"]["properties"]["document_hosts"]["items"]["properties"]["stance"]["enum"]
    assert enum == ["in_scope", "browser_download", "access_pending", "blocked", "out_of_scope"]
    capture = schema["properties"]["provenance"]["properties"]["document_capture"]["enum"]
    assert "full_text_with_spans" in capture
