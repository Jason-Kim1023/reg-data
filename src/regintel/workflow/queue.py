"""Lease, heartbeat, reclaim, and shared per-host pacing for workflow.job.

Claim uses FOR UPDATE SKIP LOCKED. A crashed worker stops heartbeating; the
lease expires and another worker reclaims the same job. Retry delays live in
scheduled_at. No Redis, Celery, or Temporal.
"""

from __future__ import annotations

import json
import threading
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from regintel.db import exec_, first, session_scope

QUEUES = ("onboard", "ingest", "browser", "extract")


def _payload(value: Any) -> dict:
    if value is None:
        return {}
    if isinstance(value, str):
        return json.loads(value)
    return dict(value)


def claim_next(session: Session, worker: str, lease_s: int, queues: tuple[str, ...] = QUEUES) -> dict | None:
    """Claim the next ready job. Attempts increment here, not on a pace deferral."""
    names = [queue for queue in queues if queue in QUEUES]
    if not names:
        return None
    holders = ", ".join(f":q{index}" for index in range(len(names)))
    params: dict[str, Any] = {f"q{index}": name for index, name in enumerate(names)}
    params.update(worker=worker, lease=int(lease_s))
    row = first(
        session,
        f"""
        WITH next AS (
            SELECT job_id FROM workflow.job
             WHERE status = 'ready'
               AND scheduled_at <= clock_timestamp()
               AND queue IN ({holders})
             ORDER BY priority DESC, scheduled_at, job_id
             LIMIT 1
             FOR UPDATE SKIP LOCKED
        )
        UPDATE workflow.job j
           SET status = 'claimed',
               claimed_by = :worker,
               attempts = attempts + 1,
               lease_expires_at = clock_timestamp() + make_interval(secs => :lease),
               heartbeat_at = clock_timestamp()
          FROM next
         WHERE j.job_id = next.job_id
        RETURNING j.job_id, j.step_id, j.attempts, j.max_attempts, j.payload, j.queue
        """,
        **params,
    )
    if row is None:
        return None
    step = first(
        session,
        """
        SELECT step_name, run_id FROM workflow.workflow_step WHERE step_id = :id
        """,
        id=row["step_id"],
    )
    exec_(
        session,
        """
        UPDATE workflow.workflow_step
           SET status = 'running', started_at = COALESCE(started_at, now())
         WHERE step_id = :id
        """,
        id=row["step_id"],
    )
    claimed = dict(row)
    claimed["payload"] = _payload(claimed.get("payload"))
    claimed["step_name"] = step["step_name"]
    claimed["run_id"] = step["run_id"]
    return claimed


def heartbeat(session: Session, job_id: int, worker: str, lease_s: int) -> bool:
    row = first(
        session,
        """
        UPDATE workflow.job
           SET heartbeat_at = clock_timestamp(),
               lease_expires_at = clock_timestamp() + make_interval(secs => :lease)
         WHERE job_id = :id AND status = 'claimed' AND claimed_by = :worker
        RETURNING job_id
        """,
        id=job_id,
        worker=worker,
        lease=int(lease_s),
    )
    return row is not None


def beat_until(engine, job_id: int, worker: str, lease_s: int, stop: threading.Event) -> None:
    """Extend the lease until `stop` is set. Uses its own connection."""
    interval = max(float(lease_s) / 3.0, 1.0)
    while not stop.wait(interval):
        with session_scope(engine) as session:
            if not heartbeat(session, job_id, worker, lease_s):
                return


def reclaim_expired(session: Session) -> int:
    """Return expired claims to ready, or dead when attempts are used up."""
    result = exec_(
        session,
        """
        UPDATE workflow.job
           SET status = CASE WHEN attempts >= max_attempts THEN 'dead' ELSE 'ready' END,
               scheduled_at = CASE
                   WHEN attempts >= max_attempts THEN scheduled_at
                   ELSE clock_timestamp()
               END,
               claimed_by = NULL,
               lease_expires_at = NULL,
               last_error = COALESCE(last_error, 'lease expired')
         WHERE status = 'claimed'
           AND lease_expires_at IS NOT NULL
           AND lease_expires_at < clock_timestamp()
        """,
    )
    return int(result.rowcount or 0)


def release_job(session: Session, job_id: int, when: datetime, *, refund_attempt: bool = True) -> None:
    """Put a claimed job back to ready without treating a pace wait as a failure."""
    exec_(
        session,
        """
        UPDATE workflow.job
           SET status = 'ready',
               claimed_by = NULL,
               lease_expires_at = NULL,
               scheduled_at = :when,
               attempts = CASE WHEN :refund THEN GREATEST(attempts - 1, 0) ELSE attempts END
         WHERE job_id = :id AND status = 'claimed'
        """,
        id=job_id,
        when=when,
        refund=refund_attempt,
    )
    exec_(
        session,
        """
        UPDATE workflow.workflow_step s
           SET status = 'ready'
          FROM workflow.job j
         WHERE j.job_id = :id AND s.step_id = j.step_id
        """,
        id=job_id,
    )


def retry_job(session: Session, job_id: int, error: str, delay_s: float) -> str:
    row = first(
        session,
        "SELECT attempts, max_attempts, step_id FROM workflow.job WHERE job_id = :id",
        id=job_id,
    )
    if row is None:
        return "missing"
    message = error[:2000]
    if int(row["attempts"]) >= int(row["max_attempts"]):
        exec_(
            session,
            """
            UPDATE workflow.job
               SET status = 'dead', last_error = :error, finished_at = clock_timestamp(),
                   claimed_by = NULL, lease_expires_at = NULL
             WHERE job_id = :id
            """,
            id=job_id,
            error=message,
        )
        exec_(
            session,
            """
            UPDATE workflow.workflow_step
               SET status = 'failed', error = CAST(:error AS jsonb), finished_at = now()
             WHERE step_id = :step
            """,
            step=row["step_id"],
            error=json.dumps({"error": message}),
        )
        return "dead"
    exec_(
        session,
        """
        UPDATE workflow.job
           SET status = 'ready',
               claimed_by = NULL,
               lease_expires_at = NULL,
               scheduled_at = clock_timestamp() + make_interval(secs => :delay),
               last_error = :error
         WHERE job_id = :id
        """,
        id=job_id,
        delay=float(delay_s),
        error=message,
    )
    exec_(
        session,
        """
        UPDATE workflow.workflow_step
           SET status = 'ready', error = CAST(:error AS jsonb)
         WHERE step_id = :step
        """,
        step=row["step_id"],
        error=json.dumps({"error": message}),
    )
    return "ready"


def merge_payload(session: Session, job_id: int, extra: dict) -> None:
    exec_(
        session,
        """
        UPDATE workflow.job
           SET payload = COALESCE(payload, '{}'::jsonb) || CAST(:extra AS jsonb)
         WHERE job_id = :id
        """,
        id=job_id,
        extra=json.dumps(extra),
    )


def park_job(session: Session, job_id: int, step_id: UUID, policy_key: str, reason: str, extra: dict) -> None:
    merge_payload(session, job_id, extra)
    exec_(
        session,
        """
        UPDATE workflow.workflow_step
           SET status = 'waiting_approval',
               decision = 'human_required',
               gate_policy_key = :gate,
               error = CAST(:error AS jsonb),
               finished_at = now()
         WHERE step_id = :id
        """,
        id=step_id,
        gate=policy_key,
        error=json.dumps({"reason": reason, **extra}),
    )
    exec_(
        session,
        """
        UPDATE workflow.job
           SET status = 'waiting',
               last_error = :reason,
               finished_at = clock_timestamp(),
               claimed_by = NULL,
               lease_expires_at = NULL
         WHERE job_id = :id
        """,
        id=job_id,
        reason=reason[:2000],
    )


# A crashed holder blocks the host only until this expires. release_host_slot
# replaces it with the real interval as soon as the response is in.
HOST_SLOT_HOLD_S = 120.0


def reserve_host_slot(session: Session, host: str, min_interval_ms: int) -> datetime | None:
    """Shared pace for one host. None means this caller may send now.

    The row is locked with FOR UPDATE so two workers cannot both pass.
    A wait does not consume a slot. A grant holds the host until
    release_host_slot runs after the response, so the interval is measured
    from the response, not from the moment of reservation.
    """
    interval_ms = max(0, int(min_interval_ms))
    exec_(
        session,
        """
        INSERT INTO workflow.host_slot (host, min_interval_ms)
        VALUES (:host, :ms)
        ON CONFLICT (host) DO UPDATE SET min_interval_ms = EXCLUDED.min_interval_ms
        """,
        host=host,
        ms=interval_ms,
    )
    row = first(
        session,
        """
        SELECT next_allowed_at, next_allowed_at > clock_timestamp() AS waiting
          FROM workflow.host_slot
         WHERE host = :host
         FOR UPDATE
        """,
        host=host,
    )
    if row["waiting"]:
        return row["next_allowed_at"]
    if interval_ms <= 0:
        return None
    hold = max(interval_ms / 1000.0, HOST_SLOT_HOLD_S)
    exec_(
        session,
        """
        UPDATE workflow.host_slot
           SET next_allowed_at = clock_timestamp() + make_interval(secs => :seconds)
         WHERE host = :host
        """,
        host=host,
        seconds=hold,
    )
    return None


def release_host_slot(
    session: Session,
    host: str,
    min_interval_ms: int,
    *,
    retry_after_s: float | None = None,
) -> None:
    """Open the host again only after the interval, measured from now.

    Call this after the response. A 429 passes Retry-After; the next request
    from any worker waits the longer of the published interval and that value.
    """
    interval_s = max(0, int(min_interval_ms)) / 1000.0
    extra = float(retry_after_s) if retry_after_s is not None and retry_after_s > 0 else 0.0
    wait = max(interval_s, extra)
    if wait <= 0:
        return
    exec_(
        session,
        """
        INSERT INTO workflow.host_slot (host, min_interval_ms, next_allowed_at)
        VALUES (:host, :ms, clock_timestamp() + make_interval(secs => :seconds))
        ON CONFLICT (host) DO UPDATE
           SET min_interval_ms = EXCLUDED.min_interval_ms,
               next_allowed_at = clock_timestamp() + make_interval(secs => :seconds)
        """,
        host=host,
        ms=max(0, int(min_interval_ms)),
        seconds=wait,
    )
