"""Postgres-native workflow: runs, steps, SKIP LOCKED claims, backfill checkpoints."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy.orm import Session

from regintel.db import exec_, first, scalar


def _now() -> datetime:
    return datetime.now(UTC)


def create_request(
    session: Session,
    *,
    target_ref: str,
    idempotency_key: str,
    history_mode: str,
    requested_by: str,
    target_kind: str = "scope",
) -> UUID:
    existing = first(
        session,
        "SELECT request_id, status FROM workflow.onboard_request WHERE idempotency_key = :key",
        key=idempotency_key,
    )
    if existing:
        return existing["request_id"]
    request_id = uuid4()
    exec_(
        session,
        """
        INSERT INTO workflow.onboard_request (
            request_id, target_kind, target_ref, autonomy_profile, requested_by,
            history_mode, idempotency_key, status
        ) VALUES (
            :id, :kind, :ref, 'pilot', :who, :mode, :key, 'running'
        )
        """,
        id=request_id,
        kind=target_kind,
        ref=target_ref,
        who=requested_by,
        mode=history_mode,
        key=idempotency_key,
    )
    return request_id


def create_run(
    session: Session,
    *,
    request_id: UUID,
    source_id: UUID | None,
    scope_key: str | None,
    idempotency_key: str,
    workflow_type: str = "onboard_source",
    state: str = "ACCEPTED",
) -> UUID:
    existing = first(
        session,
        "SELECT run_id, status, state FROM workflow.workflow_run WHERE idempotency_key = :key",
        key=idempotency_key,
    )
    if existing:
        return existing["run_id"]
    run_id = uuid4()
    exec_(
        session,
        """
        INSERT INTO workflow.workflow_run (
            run_id, workflow_type, workflow_version, request_id, source_id, scope_key,
            state, status, idempotency_key
        ) VALUES (
            :id, :wtype, '4.0.0', :request, :source, :scope, :state, 'running', :key
        )
        """,
        id=run_id,
        wtype=workflow_type,
        request=request_id,
        source=source_id,
        scope=scope_key,
        state=state,
        key=idempotency_key,
    )
    return run_id


def set_run(session: Session, run_id: UUID, *, state: str, status: str) -> None:
    finished = _now() if status in {"completed", "failed", "parked", "cancelled"} else None
    exec_(
        session,
        """
        UPDATE workflow.workflow_run
           SET state = :state, status = :status, updated_at = now(),
               finished_at = COALESCE(:finished, finished_at)
         WHERE run_id = :id
        """,
        state=state,
        status=status,
        finished=finished,
        id=run_id,
    )


def enqueue_step(
    session: Session,
    *,
    run_id: UUID,
    step_name: str,
    queue: str,
    idempotency_key: str,
    agent: str | None = None,
    priority: int = 0,
    max_attempts: int = 5,
    payload: dict | None = None,
) -> tuple[UUID, int]:
    existing = first(
        session,
        "SELECT job_id, step_id FROM workflow.job WHERE idempotency_key = :key",
        key=idempotency_key,
    )
    if existing:
        return existing["step_id"], int(existing["job_id"])
    step_id = uuid4()
    exec_(
        session,
        """
        INSERT INTO workflow.workflow_step (step_id, run_id, step_name, status, agent)
        VALUES (:id, :run, :name, 'ready', :agent)
        """,
        id=step_id,
        run=run_id,
        name=step_name,
        agent=agent,
    )
    job_id = int(
        scalar(
            session,
            """
            INSERT INTO workflow.job (step_id, queue, idempotency_key, status, priority, max_attempts, payload)
            VALUES (:step, :queue, :key, 'ready', :priority, :max_attempts, CAST(:payload AS jsonb))
            RETURNING job_id
            """,
            step=step_id,
            queue=queue,
            key=idempotency_key,
            priority=priority,
            max_attempts=max_attempts,
            payload=json.dumps(payload or {}),
        )
    )
    return step_id, job_id


def claim_job(session: Session, queue: str, worker: str) -> dict | None:
    """SKIP LOCKED claim. Same statement the smoke test uses."""
    row = first(
        session,
        """
        WITH next AS (
            SELECT job_id FROM workflow.job
             WHERE queue = :queue AND status = 'ready' AND scheduled_at <= now()
             ORDER BY priority DESC, scheduled_at
             LIMIT 1
             FOR UPDATE SKIP LOCKED
        )
        UPDATE workflow.job j
           SET status = 'claimed', claimed_by = :worker, attempts = attempts + 1,
               lease_expires_at = now() + interval '5 minutes', heartbeat_at = now()
          FROM next
         WHERE j.job_id = next.job_id
        RETURNING j.job_id, j.step_id, j.status, j.claimed_by
        """,
        queue=queue,
        worker=worker,
    )
    return dict(row) if row else None


def finish_step(
    session: Session,
    *,
    job_id: int,
    step_id: UUID,
    status: str,
    decision: str | None = None,
    gate_policy_key: str | None = None,
    error: dict | None = None,
) -> None:
    job_status = "succeeded" if status in {"succeeded", "skipped"} else "failed"
    if status == "waiting_approval":
        job_status = "succeeded"
    exec_(
        session,
        """
        UPDATE workflow.workflow_step
           SET status = :status, decision = :decision, gate_policy_key = :gate,
               error = CAST(:error AS jsonb), finished_at = now()
         WHERE step_id = :id
        """,
        status=status,
        decision=decision,
        gate=gate_policy_key,
        error=json.dumps(error) if error else None,
        id=step_id,
    )
    exec_(
        session,
        """
        UPDATE workflow.job
           SET status = :status, finished_at = now()
         WHERE job_id = :id
        """,
        status=job_status,
        id=job_id,
    )


def record_gate_decision(
    session: Session, step_id: UUID, decision: str, decided_by: str, comment: str
) -> None:
    exec_(
        session,
        """
        INSERT INTO workflow.gate_decision (step_id, decision, decided_by, comment)
        VALUES (:step, :decision, :who, :comment)
        ON CONFLICT (step_id) DO NOTHING
        """,
        step=step_id,
        decision=decision,
        who=decided_by,
        comment=comment,
    )


def audit(session: Session, actor: str, action: str, subject: str, detail: dict | None = None) -> None:
    exec_(
        session,
        """
        INSERT INTO audit.event (actor, action, subject, detail)
        VALUES (:actor, :action, :subject, CAST(:detail AS jsonb))
        """,
        actor=actor,
        action=action,
        subject=subject,
        detail=json.dumps(detail or {}),
    )


def ensure_checkpoint(
    session: Session,
    *,
    run_id: UUID,
    source_id: UUID,
    scope_key: str,
    mode: str,
    sample_limit: int | None,
) -> UUID:
    existing = first(
        session,
        "SELECT checkpoint_id FROM workflow.backfill_checkpoint WHERE run_id = :run",
        run=run_id,
    )
    if existing:
        return existing["checkpoint_id"]
    checkpoint_id = uuid4()
    exec_(
        session,
        """
        INSERT INTO workflow.backfill_checkpoint (
            checkpoint_id, run_id, source_id, scope_key, mode, cursor, records_done, sample_limit, status
        ) VALUES (
            :id, :run, :source, :scope, :mode, CAST(:cursor AS jsonb), 0, :limit, 'running'
        )
        """,
        id=checkpoint_id,
        run=run_id,
        source=source_id,
        scope=scope_key,
        mode=mode,
        cursor=json.dumps({}),
        limit=sample_limit,
    )
    return checkpoint_id


def checkpoint_row(session: Session, checkpoint_id: UUID) -> dict:
    row = first(
        session,
        """
        SELECT checkpoint_id, cursor, records_done, status, last_natural_key
          FROM workflow.backfill_checkpoint WHERE checkpoint_id = :id
        """,
        id=checkpoint_id,
    )
    data = dict(row)
    cursor = data["cursor"]
    if isinstance(cursor, str):
        data["cursor"] = json.loads(cursor)
    return data


def save_checkpoint(
    session: Session,
    checkpoint_id: UUID,
    *,
    cursor: dict,
    records_done: int,
    status: str,
    last_natural_key: str | None,
) -> None:
    exec_(
        session,
        """
        UPDATE workflow.backfill_checkpoint
           SET cursor = CAST(:cursor AS jsonb), records_done = :done, status = :status,
               last_natural_key = :key, updated_at = now()
         WHERE checkpoint_id = :id
        """,
        cursor=json.dumps(cursor),
        done=records_done,
        status=status,
        key=last_natural_key,
        id=checkpoint_id,
    )


def run_batched(
    session: Session,
    checkpoint_id: UUID,
    items: list[Any],
    writer,
    *,
    stop_after: int | None = None,
    key_of=lambda item: str(item),
    commit_every: int | None = 1000,
) -> str:
    """Apply `writer` from the checkpoint. Commit every `commit_every` rows.

    A paused run resumes without repeating keys. `commit_every` None keeps the
    caller's transaction open (tests that assert uncommitted state).
    """
    state = checkpoint_row(session, checkpoint_id)
    index = int((state["cursor"] or {}).get("index") or 0)
    done = int(state["records_done"])
    since_commit = 0

    def _save(position: int, status: str) -> None:
        save_checkpoint(
            session,
            checkpoint_id,
            cursor={"index": position},
            records_done=done,
            status=status,
            last_natural_key=state["last_natural_key"],
        )

    for position in range(index, len(items)):
        if stop_after is not None and done >= stop_after:
            _save(position, "paused")
            if commit_every:
                session.commit()
            return "paused"
        item = items[position]
        writer(item)
        done += 1
        since_commit += 1
        natural = key_of(item)
        state["last_natural_key"] = natural
        if commit_every and since_commit >= commit_every:
            _save(position + 1, "running")
            session.commit()
            since_commit = 0
    _save(len(items), "completed")
    if commit_every and since_commit:
        session.commit()
    return "completed"
