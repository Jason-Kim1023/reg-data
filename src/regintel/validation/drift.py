"""Breaking schema drift parks for a human. The active integration version is not switched."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from regintel.connectors.templates.bulk_file import field_count_for, parse_member, read_text
from regintel.db import scalar
from regintel.runtime.platform import PlatformIds, put_artifact
from regintel.workflow.engine import (
    audit,
    create_request,
    create_run,
    enqueue_step,
    finish_step,
    set_run,
)
from regintel.workflow.gates import evaluate_gate


def observe_width(path: Path, record_type: str, spec: dict[str, Any]) -> tuple[int, int]:
    expected = field_count_for(spec, record_type)
    if expected is None:
        raise ValueError(record_type)
    parsed = parse_member(read_text(path), record_type, expected)
    observed = expected
    if parsed.quarantined:
        observed = int(parsed.quarantined[0]["observed_fields"])
    elif parsed.records:
        observed = len(parsed.records[0].fields)
    return expected, observed


def handle_width_drift(
    session: Session,
    platform: PlatformIds,
    policy,
    spec: dict[str, Any],
    *,
    path: Path,
    record_type: str,
    operator: str,
) -> dict[str, Any]:
    expected, observed = observe_width(path, record_type, spec)
    if observed == expected:
        return {"severity": "info", "switched": False, "waiting": False}
    source_key = spec["source"]["key"]
    scope_key = spec["scope"]["key"]
    severity = "breaking"
    payload = {
        "source_key": source_key,
        "scope_key": scope_key,
        "kind": "field_added" if observed > expected else "field_removed",
        "severity": severity,
        "diff": {"record_type": record_type, "expected_fields": expected, "observed_fields": observed},
        "reentry_state": "BLOCKED_NEEDS_HUMAN",
        "suggested_action": "human review; do not activate a new integration version",
    }
    artifact_id = put_artifact(
        session,
        artifact_type="ChangeDetectionEvent",
        lineage_key=f"{source_key}/{scope_key}",
        payload=payload,
        agent="monitoring",
        status="submitted",
        confidence=0.99,
    )
    gate = evaluate_gate(policy, "drift_reentry", {"severity": severity, "change_size": "large"})
    request_id = create_request(
        session,
        target_ref=f"{source_key}/{scope_key}",
        idempotency_key=f"drift:{scope_key}:{record_type}:{observed}",
        history_mode="sample",
        requested_by=operator,
    )
    run_id = create_run(
        session,
        request_id=request_id,
        source_id=platform.sources[source_key],
        scope_key=scope_key,
        idempotency_key=f"drift-run:{scope_key}:{record_type}:{observed}",
        workflow_type="drift_repair",
        state="BLOCKED_NEEDS_HUMAN",
    )
    step_id, job_id = enqueue_step(
        session,
        run_id=run_id,
        step_name="gate:drift_reentry",
        queue="agents",
        idempotency_key=f"{run_id}:drift",
        agent="monitoring",
    )
    waiting = gate.decision == "human_required"
    finish_step(
        session,
        job_id=job_id,
        step_id=step_id,
        status="waiting_approval" if waiting else "succeeded",
        decision="human_required" if waiting else "auto",
        gate_policy_key=gate.policy_key,
    )
    set_run(session, run_id, state="BLOCKED_NEEDS_HUMAN", status="waiting" if waiting else "completed")
    active = int(
        scalar(
            session,
            """
            SELECT count(*) FROM registry.integration_version v
              JOIN registry.integration i ON i.integration_id = v.integration_id
             WHERE i.scope_key = :scope AND v.status = 'active'
            """,
            scope=scope_key,
        )
    )
    audit(
        session,
        "agent:monitoring",
        "drift.breaking",
        f"{source_key}/{scope_key}",
        {"artifact_id": str(artifact_id), "observed_fields": observed, "active_versions": active},
    )
    return {
        "severity": severity,
        "expected": expected,
        "observed": observed,
        "waiting": waiting,
        "gate": gate.decision,
        "active_versions": active,
        "switched": False,
        "artifact_id": str(artifact_id),
        "quarantined": True,
    }
