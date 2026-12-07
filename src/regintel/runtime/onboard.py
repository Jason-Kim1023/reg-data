"""onboard(target): the Phase 4 entry point."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy.orm import Session

from regintel.config import Settings, load_settings
from regintel.connectors.spec_loader import find_spec, is_parked, load_specs
from regintel.db import exec_, first, scalar
from regintel.fetch.store import store_for
from regintel.policy.loader import load_policy
from regintel.resolution.entities import resolve_parties
from regintel.runtime.pipelines import (
    UlsWriter,
    ecfs_fetch_policy,
    fetch_count,
    harvest_official_pdfs,
    icfs_fetch_policy,
    ingest_ecfs,
    ingest_els_name_mentions,
    ingest_icfs,
    recorded_from_fixture,
)
from regintel.runtime.platform import PlatformIds, seed_platform
from regintel.workflow.engine import (
    audit,
    claim_job,
    create_request,
    create_run,
    enqueue_step,
    ensure_checkpoint,
    finish_step,
    record_gate_decision,
    run_batched,
    set_run,
)
from regintel.workflow.gates import evaluate_gate, evaluate_hard_rules


@dataclass
class OnboardResult:
    target: str
    status: str
    run_id: str | None = None
    fetch_count: int = 0
    detail: dict[str, Any] = field(default_factory=dict)


def _existing_step(session: Session, run_id: UUID, name: str):
    return first(
        session,
        """
        SELECT s.step_id, s.status, j.job_id
          FROM workflow.workflow_step s
          JOIN workflow.job j ON j.step_id = s.step_id
         WHERE s.run_id = :run AND s.step_name = :name
         ORDER BY s.attempt DESC
         LIMIT 1
        """,
        run=run_id,
        name=name,
    )


def _is_human_approval(who, reason, when) -> bool:
    if not who or str(who).startswith("policy:"):
        return False
    if reason is None or not str(reason).strip():
        return False
    return when is not None


def _step_approval(session: Session, step_id: UUID):
    row = first(
        session,
        """
        SELECT decided_by, comment, decided_at
          FROM workflow.gate_decision
         WHERE step_id = :id AND decision = 'approve'
        """,
        id=step_id,
    )
    if row and _is_human_approval(row["decided_by"], row["comment"], row["decided_at"]):
        return row
    return None


def recorded_backfill_approval(session: Session, scope_key: str, step_id: UUID | None = None):
    """A human approval with approver, time, and reason. Reads the step decision or a prior audit row."""
    if step_id is not None:
        found = _step_approval(session, step_id)
        if found:
            return found
    row = first(
        session,
        """
        SELECT actor, detail, occurred_at FROM audit.event
         WHERE action = 'gate.approve' AND subject = :subject
         ORDER BY audit_id DESC
         LIMIT 1
        """,
        subject=f"backfill_start:{scope_key}",
    )
    if not row:
        return None
    detail = row["detail"]
    if isinstance(detail, str):
        import json

        detail = json.loads(detail)
    approver = (detail or {}).get("approver") or row["actor"]
    reason = (detail or {}).get("reason")
    when = (detail or {}).get("approved_at") or row["occurred_at"]
    if _is_human_approval(approver, reason, when):
        return {"decided_by": approver, "comment": reason, "decided_at": when}
    return None


def _mark_succeeded(session: Session, step_id: UUID) -> None:
    exec_(
        session,
        """
        UPDATE workflow.workflow_step
           SET status = 'succeeded', finished_at = now()
         WHERE step_id = :id
        """,
        id=step_id,
    )


def _advance_gate(
    session: Session,
    run_id: UUID,
    name: str,
    *,
    scope_key: str,
    should_pass: bool,
    policy_key: str,
    decider: str,
    comment: str,
    allow_recorded: bool = False,
) -> str:
    """Pass, wait, or resume. Never re-claims a job that already finished."""
    existing = _existing_step(session, run_id, name)
    if existing and existing["status"] == "succeeded":
        return "passed"
    if existing and existing["status"] == "waiting_approval":
        approval = (
            recorded_backfill_approval(session, scope_key, existing["step_id"])
            if allow_recorded
            else _step_approval(session, existing["step_id"])
        )
        if approval:
            _mark_succeeded(session, existing["step_id"])
            return "passed"
        return "waiting"
    if allow_recorded:
        prior = recorded_backfill_approval(session, scope_key, None)
        if prior:
            should_pass = True
            decider = str(prior["decided_by"])
            comment = str(prior["comment"])
    step_id, job_id = _run_step(session, run_id, name, "agents")
    if should_pass:
        record_gate_decision(session, step_id, "approve", decider, comment)
        finish_step(
            session,
            job_id=job_id,
            step_id=step_id,
            status="succeeded",
            decision="human_required" if not decider.startswith("policy:") else "auto",
            gate_policy_key=policy_key,
        )
        return "passed"
    finish_step(
        session,
        job_id=job_id,
        step_id=step_id,
        status="waiting_approval",
        decision="human_required",
        gate_policy_key=policy_key,
    )
    return "waiting"


def _run_step(session: Session, run_id: UUID, name: str, queue: str = "ingest") -> tuple[Any, Any]:
    step_id, job_id = enqueue_step(
        session,
        run_id=run_id,
        step_name=name,
        queue=queue,
        idempotency_key=f"{run_id}:{name}",
    )
    claimed = claim_job(session, queue, "worker-1")
    if claimed is None or int(claimed["job_id"]) != int(job_id):
        raise RuntimeError(f"failed to claim {name}")
    return step_id, job_id


def _ctx(spec: dict) -> dict[str, Any]:
    return {
        "allowed_methods": spec["access"].get("allowed_methods") or [],
        "observed_barriers": spec["access"].get("observed_barriers") or [],
        "fetch_mode": spec["fetch"].get("mode"),
        "connector": spec["fetch"].get("template"),
        "template": spec["fetch"].get("template"),
        "crafted_internal_rpc": False,
        "validator_passed": spec.get("status") == "active",
    }


def _record_override(session: Session, source_id: UUID, policy, source_key: str) -> None:
    entry = next(item for item in policy.robots.override.approved if item.source_key == source_key)
    exec_(
        session,
        """
        INSERT INTO registry.robots_override (
            source_id, scope_key, approver, approved_at, reason,
            max_requests_per_min, max_concurrency, min_delay_ms, scope
        ) VALUES (
            :source, :scope, :approver, :approved, :reason, :rpm, :conc, :delay, 'ui_equivalent_only'
        )
        ON CONFLICT (source_id) DO NOTHING
        """,
        source=source_id,
        scope=entry.scope_key,
        approver=entry.approver,
        approved=entry.approved_at,
        reason=entry.reason,
        rpm=entry.max_requests_per_min,
        conc=entry.max_concurrency,
        delay=entry.min_delay_ms,
    )


def onboard_target(
    session: Session,
    target: str,
    *,
    settings: Settings | None = None,
    confirm_sample_backfill: bool = False,
    stop_after: int | None = None,
    platform: PlatformIds | None = None,
    transport=None,
    limit: int | None = None,
    recapture: list[str] | None = None,
) -> OnboardResult:
    settings = settings or load_settings()
    policy = load_policy(settings.policy_path)
    specs = load_specs(settings.specs_dir)
    spec = find_spec(target, specs)
    platform = platform or seed_platform(session, specs)
    from regintel.runtime.platform import ensure_scope

    platform = ensure_scope(session, platform, spec)
    source_key = spec["source"]["key"]
    scope_key = spec["scope"]["key"]
    source_id = platform.sources[source_key]
    request_id = create_request(
        session,
        target_ref=f"{source_key}/{scope_key}",
        idempotency_key=f"onboard:{scope_key}:{settings.history_mode}",
        history_mode=settings.history_mode
        if settings.history_mode in {"sample", "full_history", "reachable_plus_gap_report"}
        else "sample",
        requested_by=settings.operator,
    )
    run_id = create_run(
        session,
        request_id=request_id,
        source_id=source_id,
        scope_key=scope_key,
        idempotency_key=f"run:{scope_key}:{settings.history_mode}",
    )
    existing = first(
        session,
        "SELECT status, state FROM workflow.workflow_run WHERE run_id = :id",
        id=run_id,
    )
    if existing and existing["status"] == "completed":
        # Fixture runs stay idempotent. A live onboard that already finished
        # still has to fetch filings disseminated after the frozen window.
        if not settings.live_http:
            return OnboardResult(
                target,
                "completed",
                str(run_id),
                fetch_count(session, source_id),
                {"resumed": "already_completed"},
            )
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%f") + uuid4().hex[:8]
        request_id = create_request(
            session,
            target_ref=f"{source_key}/{scope_key}",
            idempotency_key=f"onboard:{scope_key}:{settings.history_mode}:delta:{stamp}",
            history_mode=settings.history_mode
            if settings.history_mode in {"sample", "full_history", "reachable_plus_gap_report"}
            else "sample",
            requested_by=settings.operator,
        )
        run_id = create_run(
            session,
            request_id=request_id,
            source_id=source_id,
            scope_key=scope_key,
            idempotency_key=f"run:{scope_key}:{settings.history_mode}:delta:{stamp}",
        )
    if existing and existing["status"] == "parked":
        return OnboardResult(
            target, "parked", str(run_id), fetch_count(session, source_id), {"resumed": "parked"}
        )
    if (
        existing
        and existing["state"] == "BLOCKED_NEEDS_HUMAN"
        and existing["status"] in {"failed", "waiting"}
    ):
        # The same network stays on the access gate. A different egress may try again.
        if _blocked_on_this_egress(session, source_id, settings.egress):
            _hold_access_block(session, run_id, scope_key)
            return OnboardResult(
                target,
                "waiting_approval",
                str(run_id),
                0,
                {"gate": "access_block", "resumed": True},
            )
        # One live onboard per scope. A different egress continues this run
        # instead of inserting a second waiting row.
        set_run(session, run_id, state="BACKFILLING", status="running")
        existing = None
    if (
        existing
        and existing["status"] == "waiting"
        and existing["state"] == "BACKFILLING"
        and spec["fetch"]["template"] == "bulk_file"
    ):
        paused = first(
            session,
            "SELECT checkpoint_id FROM workflow.backfill_checkpoint WHERE run_id = :id AND status = 'paused'",
            id=run_id,
        )
        if paused:
            detail = _continue_uls(
                session, settings, platform, spec, run_id, source_id, stop_after, transport
            )
            if detail["checkpoint"] == "paused":
                return OnboardResult(target, "paused", str(run_id), fetch_count(session, source_id), detail)
            set_run(session, run_id, state="COMPLETED", status="completed")
            return OnboardResult(target, "completed", str(run_id), fetch_count(session, source_id), detail)
    hard = evaluate_hard_rules(policy, _ctx(spec))
    if hard is not None and hard.decision == "block":
        if hard.policy_key == "hard_rules.no_access_bypass":
            _hold_access_block(session, run_id, scope_key)
            return OnboardResult(
                target, "waiting_approval", str(run_id), 0, {"rule": hard.policy_key, "gate": "access_block"}
            )
        set_run(session, run_id, state="BLOCKED_NEEDS_HUMAN", status="failed")
        return OnboardResult(target, "blocked", str(run_id), 0, {"rule": hard.policy_key})

    if is_parked(spec):
        step_id, job_id = _run_step(session, run_id, "parked")
        finish_step(
            session,
            job_id=job_id,
            step_id=step_id,
            status="skipped",
            decision="auto",
            gate_policy_key="spec.status.parked",
        )
        set_run(session, run_id, state="PARKED", status="parked")
        exec_(
            session,
            "UPDATE registry.integration SET state = 'parked' WHERE source_id = :source AND scope_key = :scope",
            source=source_id,
            scope=scope_key,
        )
        exec_(
            session,
            "UPDATE workflow.onboard_request SET status = 'completed', finished_at = now() WHERE request_id = :id",
            id=request_id,
        )
        audit(session, "policy:parked", "onboard.parked", scope_key, {"live_http": False})
        return OnboardResult(
            target, "parked", str(run_id), fetch_count(session, source_id), {"scope": scope_key}
        )

    access = evaluate_gate(policy, "access_policy", _ctx(spec))
    browser_override = spec["fetch"]["mode"] == "browser" and any(
        item.source_key == source_key for item in policy.robots.override.approved
    )
    access_pass = access.decision == "auto" or browser_override
    access_result = _advance_gate(
        session,
        run_id,
        "gate:access_policy",
        scope_key=scope_key,
        should_pass=access_pass,
        policy_key=access.policy_key,
        decider="Jason" if browser_override else "policy:auto",
        comment="recorded robots override 2026-12-05" if browser_override else "access policy auto",
    )
    if access_result == "waiting":
        set_run(session, run_id, state="ACCESS_POLICY", status="waiting")
        return OnboardResult(target, "waiting_approval", str(run_id), 0, {"gate": "access_policy"})
    if browser_override:
        _record_override(session, source_id, policy, source_key)

    spec_gate = evaluate_gate(policy, "spec_acceptance", _ctx(spec))
    spec_pass = spec.get("status") == "active"
    spec_result = _advance_gate(
        session,
        run_id,
        "gate:spec_acceptance",
        scope_key=scope_key,
        should_pass=spec_pass,
        policy_key=spec_gate.policy_key,
        decider="policy:auto" if spec_gate.decision == "auto" else "Jason",
        comment="checked-in spec status active (Phase 3 approval)",
    )
    if spec_result == "waiting":
        set_run(session, run_id, state="SPEC_ACCEPTED", status="waiting")
        return OnboardResult(target, "waiting_approval", str(run_id), 0, {"gate": "spec_acceptance"})

    backfill_gate = evaluate_gate(policy, "backfill_start", _ctx(spec))
    sample_confirmed = settings.history_mode == "sample" and confirm_sample_backfill
    backfill_result = _advance_gate(
        session,
        run_id,
        "gate:backfill_start",
        scope_key=scope_key,
        should_pass=sample_confirmed or backfill_gate.decision == "auto",
        policy_key=backfill_gate.policy_key,
        decider=settings.operator if sample_confirmed else "policy:auto",
        comment="CLI --confirm-sample-backfill" if sample_confirmed else "backfill_start auto",
        allow_recorded=True,
    )
    if backfill_result == "waiting":
        set_run(session, run_id, state="BACKFILLING", status="waiting")
        return OnboardResult(target, "waiting_approval", str(run_id), 0, {"gate": "backfill_start"})

    store = store_for(settings)
    detail: dict[str, Any] = {}
    set_run(session, run_id, state="BACKFILLING", status="running")
    template = spec["fetch"]["template"]
    if template == "bulk_file":
        detail = _continue_uls(session, settings, platform, spec, run_id, source_id, stop_after, transport)
        if detail["checkpoint"] == "paused":
            set_run(session, run_id, state="BACKFILLING", status="waiting")
            return OnboardResult(target, "paused", str(run_id), fetch_count(session, source_id), detail)
    elif template == "rest_paged":
        detail = ingest_ecfs(
            session, settings, platform, spec, store, run_id, ecfs_fetch_policy(spec), transport
        )
        if not settings.live_http:
            detail["documents"] = harvest_official_pdfs(session, settings, platform, spec, store)
    elif template == "tabular_file":
        from regintel.ingest.tabular import ingest_tabular

        detail = ingest_tabular(session, settings, platform, spec, run_id, limit=limit, transport=transport)
        if detail.get("reason") in {"http_status", "captcha"}:
            _hold_access_block(session, run_id, scope_key)
            return OnboardResult(
                target, "waiting_approval", str(run_id), 0, {**detail, "gate": "access_block"}
            )
    elif template == "custom_plugin" or spec["fetch"].get("mode") == "browser":
        recorded = recorded_from_fixture(settings)
        detail = ingest_icfs(
            session,
            settings,
            platform,
            spec,
            store,
            run_id,
            icfs_fetch_policy(spec, recorded, approved=True),
            transport,
            limit=limit,
            recapture=recapture,
        )
        if _access_stop(detail):
            _hold_access_block(session, run_id, scope_key)
            return OnboardResult(
                target, "waiting_approval", str(run_id), 0, {**detail, "gate": "access_block"}
            )
    else:
        raise KeyError(template)

    _release_access_block(session, run_id)
    set_run(session, run_id, state="COMPLETED", status="completed")
    exec_(
        session,
        "UPDATE workflow.onboard_request SET status = 'completed', finished_at = now() WHERE request_id = :id",
        id=request_id,
    )
    if settings.live_http:
        session.commit()
    return OnboardResult(target, "completed", str(run_id), fetch_count(session, source_id), detail)


_ACCESS_STOPS = frozenset(
    {"captcha", "login", "login_required", "challenge", "403", "http_block", "http_status"}
)


def _access_stop(detail: dict) -> bool:
    """A scripted captcha or block, including one that already stored some records."""
    reason = str(detail.get("blocked") or detail.get("reason") or "")
    return reason in _ACCESS_STOPS


def _blocked_on_this_egress(session: Session, source_id: UUID, egress: str) -> bool:
    """True when the latest block for this source was observed on this egress."""
    row = first(
        session,
        """
        SELECT egress FROM registry.access_observation
         WHERE source_id = :source AND outcome IN ('captcha', 'http_block')
         ORDER BY observed_at DESC
         LIMIT 1
        """,
        source=source_id,
    )
    if row is None:
        return True
    return str(row["egress"]) == egress


def _hold_access_block(session: Session, run_id: UUID, scope_key: str) -> None:
    """Leave the run waiting on gate:access_block. The next step is import, not another client."""
    _advance_gate(
        session,
        run_id,
        "gate:access_block",
        scope_key=scope_key,
        should_pass=False,
        policy_key="hard_rules.no_access_bypass",
        decider="policy:block",
        comment="Scripted fetch stopped. Load a browser-saved file with regintel import --file.",
    )
    set_run(session, run_id, state="BLOCKED_NEEDS_HUMAN", status="waiting")


def _release_access_block(session: Session, run_id: UUID) -> None:
    """Close a waiting access gate once this run has loaded the file."""
    exec_(
        session,
        """
        UPDATE workflow.workflow_step
           SET status = 'succeeded', decision = 'auto', finished_at = now()
         WHERE run_id = :run AND step_name = 'gate:access_block' AND status = 'waiting_approval'
        """,
        run=run_id,
    )
    exec_(
        session,
        """
        UPDATE workflow.job j
           SET status = 'succeeded', finished_at = now()
          FROM workflow.workflow_step s
         WHERE s.step_id = j.step_id
           AND s.run_id = :run
           AND s.step_name = 'gate:access_block'
           AND j.status = 'waiting'
        """,
        run=run_id,
    )


def _continue_uls(
    session, settings, platform, spec, run_id, source_id, stop_after, transport=None
) -> dict[str, Any]:
    from regintel.runtime.pipelines import load_uls_items

    store = store_for(settings)
    items = load_uls_items(session, settings, spec, platform, transport)
    writer = UlsWriter(session, platform, store, run_id, spec)
    mode = (
        settings.history_mode
        if settings.history_mode in {"sample", "full_history", "reachable_plus_gap_report"}
        else "sample"
    )
    checkpoint = ensure_checkpoint(
        session,
        run_id=run_id,
        source_id=source_id,
        scope_key=spec["scope"]["key"],
        mode=mode,
        sample_limit=(spec.get("update") or {}).get("backfill", {}).get("sample_limit"),
    )
    status = run_batched(
        session, checkpoint, items, writer, stop_after=stop_after, key_of=lambda item: item["key"]
    )
    return {"checkpoint": status, "records_this_call": writer.written, "items": len(items)}


def _pilot_targets(specs: list[dict]) -> list[str]:
    """Seeded scopes from the specs. Parked sources are not in the pilot."""
    targets: list[str] = []
    for spec in specs:
        if spec.get("status") == "parked":
            continue
        seeds = (spec.get("fixtures") or {}).get("seed_values") or []
        if seeds:
            for values in seeds:
                params = ",".join(f"{key}={value}" for key, value in values.items())
                targets.append(f"{spec['source']['key']}:{params}")
            continue
        if "{" not in spec["scope"]["key"]:
            targets.append(spec["scope"]["key"])
    return targets


def onboard_pilot(
    session: Session,
    *,
    settings: Settings | None = None,
    confirm_sample_backfill: bool = False,
) -> list[OnboardResult]:
    """Every active spec, then cross-source resolution. Parked specs are not called."""
    settings = settings or load_settings()
    specs = load_specs(settings.specs_dir)
    platform = seed_platform(session, specs)
    results = []
    for target in _pilot_targets(specs):
        results.append(
            onboard_target(
                session,
                target,
                settings=settings,
                confirm_sample_backfill=confirm_sample_backfill,
                platform=platform,
            )
        )
    mentions = ingest_els_name_mentions(session, settings, platform)
    resolved = resolve_parties(session)
    results.append(
        OnboardResult(
            "resolution",
            "completed",
            detail={"els_name_mentions": mentions, **resolved},
        )
    )
    return results


def active_version_count(session: Session, scope_key: str) -> int:
    return int(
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
