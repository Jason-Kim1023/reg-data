"""Access ladder for attachments. The browser download itself is still planned."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from regintel.connectors.document_harvest import (
    decide_document_access,
    host_stance,
    refuse_evasion,
    vm_needs_allowlist,
)
from regintel.connectors.spec_loader import find_spec
from regintel.fetch.guard import EgressDenied
from regintel.policy.loader import load_policy
from regintel.workflow.gates import evaluate_gate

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

    for action in ("rotate_ip", "spoof_client", "borrowed_cookie", "imitate_human", "hide_automation"):
        with pytest.raises(EgressDenied) as denied:
            refuse_evasion(action)
        assert denied.value.rule == "no_access_bypass"


def test_vm_allowlist_gate_waits_for_the_production_network():
    notes = [{"mode": "headless", "status": 403, "challenge": None}]
    assert vm_needs_allowlist("box", notes, stored=False) is False
    assert vm_needs_allowlist("vm", notes, stored=True) is False
    assert vm_needs_allowlist("vm", notes, stored=False) is True
    assert vm_needs_allowlist("vm", [{"mode": "get", "status": 403}], stored=False) is False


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


def test_standing_policy_onboards_without_asking():
    policy = load_policy()
    assert policy.history["production"] == "full_history"
    assert policy.history["mock"] == "sample"
    assert policy.history["attachment_capture"] == "full_text_with_spans"
    assert policy.pace["no_self_imposed_cap"] is True
    assert policy.pace["extra_keys_or_accounts"] == "forbidden"
    assert policy.access_ladder["evade"] == "never"
    assert policy.access_ladder["observations"] == "per_network"
    ecfs_document = policy.access_ladder["ecfs_document"]
    assert ecfs_document["stance"] == "browser_download"
    assert ecfs_document["vm_network"] == "pending_retest"
    assert ecfs_document["imitate_human"] == "never"
    assert ecfs_document["hide_automation"] == "never"
    assert policy.operations["human_check_ins"] == "none"
    assert policy.definition_of_done["completion_report"] == "one"
    assert policy.worker["queue"] == "postgres_skip_locked"
    assert policy.worker["status"] == "built"
    assert policy.worker["supervision"] == "systemd"
    assert policy.worker["browser_mode"] == "headless"
    assert policy.worker["agent_runtime"] == "grok_cli"
    assert policy.worker["external_assistant"] == "not_used"

    assert evaluate_gate(policy, "backfill_start", {}).decision == "auto"
    assert evaluate_gate(policy, "access_policy", {"fetch_mode": "browser"}).decision == "auto"
    assert evaluate_gate(policy, "shadow_to_production", {}).decision == "auto"
    medium = evaluate_gate(policy, "schema_change", {"change_size": "medium"})
    assert medium.decision == "human_required"
    assert medium.reason == "human_quick"
    large = evaluate_gate(policy, "schema_change", {"change_size": "large"})
    assert large.decision == "human_required"
    assert large.policy_key == "hard_rules.large_schema_change"
    vision = evaluate_gate(policy, "document_vision_fallback", {"spends_money": True})
    assert vision.decision == "human_required"
    assert vision.policy_key == "hard_rules.spends_money"
    assert evaluate_gate(policy, "document_extract", {}).decision == "auto"
