"""Questions for the orchestrator when no model runtime can run.

A pending call is one audit.agent_run row: runtime handoff, error pending,
finished_at null, working_dir the input hash. The request JSON is a raw object.
The same hash on a later call returns that row and does not insert another.
"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

from sqlalchemy.orm import Session

from regintel.agents.runtime import AgentCompletion, AgentTask, _check_task
from regintel.config import Settings
from regintel.db import all_, exec_, first
from regintel.fetch.store import read_storage_uri, store_for
from regintel.ingest.canonical import ensure_raw_object
from regintel.workflow.reasons import (
    AWARD_MATCH_SCHEMA,
    AWARD_REASON_SCHEMA,
    classify_match_output,
    classify_reason_output,
)

_GENERIC_SCHEMA = {"text": "string"}


def input_hash(kind: str, inputs: dict[str, Any]) -> str:
    raw = json.dumps(
        {"inputs": inputs, "kind": kind},
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _kind(task: AgentTask) -> str:
    return task.kind or task.task


def _inputs(task: AgentTask) -> dict[str, Any]:
    if task.inputs is not None:
        return task.inputs
    return {"prompt": task.prompt}


def _schema(kind: str) -> dict[str, str]:
    if kind == "award_reason":
        return dict(AWARD_REASON_SCHEMA)
    if kind == "award_match":
        return dict(AWARD_MATCH_SCHEMA)
    return dict(_GENERIC_SCHEMA)


class HandoffRuntime:
    """Persist the question. The orchestrator answers it with regintel agent answer."""

    runtime = "handoff"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def complete(self, session: Session, task: AgentTask) -> AgentCompletion:
        _check_task(task)
        kind = _kind(task)
        inputs = _inputs(task)
        digest = input_hash(kind, inputs)
        cached = _cached(session, digest)
        if cached is not None:
            return cached
        started = time.monotonic()
        request_id = uuid4()
        blob = {
            "request_id": str(request_id),
            "kind": kind,
            "run_id": task.run_id or None,
            "input_hash": digest,
            "inputs": inputs,
            "output_schema": _schema(kind),
            "prompt": task.prompt,
            "output": None,
            "detail": "pending",
        }
        output_sha = _store_blob(session, self.settings, blob)
        duration_ms = int((time.monotonic() - started) * 1000)
        exec_(
            session,
            """
            INSERT INTO audit.agent_run (
                agent_run_id, step_id, runtime, agent, agent_version, working_dir,
                timeout_seconds, exit_code, logs_sha256, tokens_in, tokens_out,
                duration_ms, error, started_at, finished_at
            ) VALUES (
                :id, :step, 'handoff', :agent, :version, :workdir,
                :timeout, NULL, :logs, NULL, NULL,
                :duration, 'pending', now(), NULL
            )
            """,
            id=request_id,
            step=task.step_id,
            agent=task.agent,
            version=task.agent_version,
            workdir=digest,
            timeout=task.timeout_s,
            logs=output_sha,
            duration=duration_ms,
        )
        exec_(
            session,
            """
            INSERT INTO audit.llm_call (
                provider, model, workflow_step_id, prompt_hash,
                tokens_in, tokens_out, latency_ms, status
            ) VALUES (
                'handoff', 'handoff', :step, :prompt_hash,
                NULL, NULL, :latency, 'pending'
            )
            """,
            step=task.step_id,
            prompt_hash=digest,
            latency=duration_ms,
        )
        return AgentCompletion(
            ok=False,
            text="",
            error="pending",
            exit_code=None,
            duration_ms=duration_ms,
            tokens_in=None,
            tokens_out=None,
            prompt_hash=digest,
            output_sha256=output_sha,
        )


def export_pending(session: Session, path: str | Path, *, run_id: str | None = None) -> int:
    """Write one JSON object per pending handoff question."""
    rows = all_(
        session,
        """
        SELECT agent_run_id, logs_sha256
          FROM audit.agent_run
         WHERE runtime = 'handoff' AND error = 'pending' AND finished_at IS NULL
         ORDER BY started_at
        """,
    )
    lines: list[str] = []
    for row in rows:
        blob = _read_blob(session, row["logs_sha256"])
        if blob is None:
            continue
        if run_id and str(blob.get("run_id") or "") != str(run_id):
            continue
        lines.append(
            json.dumps(
                {
                    "request_id": str(row["agent_run_id"]),
                    "kind": blob.get("kind"),
                    "inputs": blob.get("inputs") or {},
                    "output_schema": blob.get("output_schema") or {},
                    "input_hash": blob.get("input_hash"),
                },
                ensure_ascii=False,
            )
        )
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(("\n".join(lines) + ("\n" if lines else "")), encoding="utf-8")
    return len(lines)


def import_answers(session: Session, settings: Settings, path: str | Path) -> dict[str, Any]:
    """Store answers. Award spans use the same substring check as a live model."""
    applied = 0
    idempotent = 0
    rejected = 0
    results: list[dict[str, Any]] = []
    text = Path(path).read_text(encoding="utf-8")
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            rejected += 1
            results.append({"ok": False, "status": "invalid_output", "detail": "invalid_output"})
            continue
        if not isinstance(item, dict) or not item.get("request_id"):
            rejected += 1
            results.append({"ok": False, "status": "invalid_output", "detail": "invalid_output"})
            continue
        outcome = _apply_one(session, settings, item)
        results.append(outcome)
        if outcome.get("rejected"):
            rejected += 1
        elif outcome.get("idempotent"):
            idempotent += 1
        else:
            applied += 1
    return {
        "ok": rejected == 0,
        "applied": applied,
        "idempotent": idempotent,
        "rejected": rejected,
        "results": results,
    }


def _answer_status(detail: str) -> str:
    if detail == "ok":
        return "accepted"
    return detail


def _kept(detail: str) -> bool:
    return detail in {"ok", "null"}


def _apply_one(session: Session, settings: Settings, item: dict[str, Any]) -> dict[str, Any]:
    request_id = str(item["request_id"])
    row = first(
        session,
        """
        SELECT agent_run_id, runtime, logs_sha256, working_dir
          FROM audit.agent_run
         WHERE agent_run_id = CAST(:id AS uuid)
        """,
        id=request_id,
    )
    if row is None or row["runtime"] != "handoff":
        return _rejected(request_id, "invalid_output")
    blob = _read_blob(session, row["logs_sha256"])
    if blob is None:
        return _rejected(request_id, "invalid_output")
    output = item.get("output") if isinstance(item.get("output"), dict) else item
    detail, stored = _judge(blob, output)
    status = _answer_status(detail)
    if blob.get("detail") == detail and blob.get("output") == stored and detail != "pending":
        return {
            "request_id": request_id,
            "ok": _kept(detail),
            "status": status,
            "detail": detail,
            "idempotent": True,
        }
    if not _kept(detail):
        return _rejected(request_id, detail)
    blob["output"] = stored
    blob["detail"] = detail
    output_sha = _store_blob(session, settings, blob)
    llm_status = "completed" if detail == "null" else "ok"
    exec_(
        session,
        """
        UPDATE audit.agent_run
           SET logs_sha256 = :logs,
               error = NULL,
               exit_code = 0,
               finished_at = now()
         WHERE agent_run_id = CAST(:id AS uuid)
        """,
        logs=output_sha,
        id=request_id,
    )
    exec_(
        session,
        """
        UPDATE audit.llm_call
           SET status = :status
         WHERE provider = 'handoff' AND prompt_hash = :prompt_hash
        """,
        status=llm_status,
        prompt_hash=row["working_dir"],
    )
    return {
        "request_id": request_id,
        "ok": True,
        "status": status,
        "detail": detail,
        "idempotent": False,
    }


def _rejected(request_id: str, detail: str) -> dict[str, Any]:
    """Leave the request pending so `agent pending` exports it again."""
    return {
        "request_id": request_id,
        "ok": False,
        "status": _answer_status(detail),
        "detail": detail,
        "rejected": True,
    }


def _judge(blob: dict[str, Any], output: Any) -> tuple[str, dict[str, Any] | None]:
    if not isinstance(output, dict):
        return "invalid_output", None
    kind = str(blob.get("kind") or "")
    inputs = blob.get("inputs") if isinstance(blob.get("inputs"), dict) else {}
    if kind == "award_match":
        return _judge_match(inputs, output)
    if kind == "award_reason" or "main_text" in inputs:
        classified = classify_reason_output(output, str(inputs.get("main_text") or ""))
        explicit = output.get("explicit")
        stored = {
            "label": output.get("label") if isinstance(output.get("label"), str) else None,
            "reason": output.get("reason") if isinstance(output.get("reason"), str) else None,
            "span": output.get("span") if isinstance(output.get("span"), str) else None,
            "explicit": explicit if isinstance(explicit, bool) else False,
        }
        if classified.get("why"):
            stored["span"] = classified["span"]
            stored["label"] = classified["label"]
            stored["reason"] = classified["why"]
            return "ok", stored
        if classified.get("detail") == "agent_null":
            return "null", {
                "label": None,
                "reason": None,
                "span": None,
                "explicit": False,
            }
        return str(classified.get("detail") or "invalid_output"), stored
    if isinstance(output.get("text"), str) or "text" in output:
        return "ok", {"text": output.get("text")}
    return "invalid_output", None


def _judge_match(inputs: dict[str, Any], output: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
    classified = classify_match_output(output, inputs)
    if classified.get("detail") == "agent_null":
        return "null", {
            "row_ids": None,
            "none": None,
            "not_an_award": None,
            "evidence_span": None,
        }
    if classified.get("detail"):
        return str(classified["detail"]), None
    if classified.get("none") is True:
        return "ok", {
            "row_ids": [],
            "none": True,
            "not_an_award": classified["not_an_award"],
            "evidence_span": classified["evidence_span"],
        }
    return "ok", {
        "row_ids": list(classified["row_ids"]),
        "none": False,
        "not_an_award": False,
        "evidence_span": classified["evidence_span"],
    }


def _cached(session: Session, digest: str) -> AgentCompletion | None:
    row = first(
        session,
        """
        SELECT agent_run_id, error, logs_sha256
          FROM audit.agent_run
         WHERE runtime = 'handoff' AND working_dir = :digest
         ORDER BY started_at DESC
         LIMIT 1
        """,
        digest=digest,
    )
    if row is None:
        return None
    blob = _read_blob(session, row["logs_sha256"]) or {}
    detail = str(blob.get("detail") or row["error"] or "pending")
    if detail == "pending" or row["error"] == "pending":
        return _completion(digest, ok=False, error="pending", text="", sha=row["logs_sha256"])
    if detail == "null":
        payload = blob.get("output") if isinstance(blob.get("output"), dict) else None
        if payload is None:
            payload = {"label": None, "reason": None, "span": None, "explicit": False}
        return _completion(
            digest,
            ok=True,
            error=None,
            text=json.dumps(payload, ensure_ascii=False),
            sha=row["logs_sha256"],
        )
    if detail == "ok" and isinstance(blob.get("output"), dict):
        return _completion(
            digest,
            ok=True,
            error=None,
            text=json.dumps(blob["output"], ensure_ascii=False),
            sha=row["logs_sha256"],
        )
    return _completion(digest, ok=False, error=detail, text="", sha=row["logs_sha256"])


def _completion(
    digest: str,
    *,
    ok: bool,
    error: str | None,
    text: str,
    sha: str | None,
) -> AgentCompletion:
    return AgentCompletion(
        ok=ok,
        text=text,
        error=error,
        exit_code=0 if ok else 1,
        duration_ms=0,
        tokens_in=None,
        tokens_out=None,
        prompt_hash=digest,
        output_sha256=sha,
    )


def _store_blob(session: Session, settings: Settings, blob: dict[str, Any]) -> str | None:
    raw = json.dumps(blob, ensure_ascii=False).encode("utf-8")
    try:
        digest, uri = store_for(settings).put(raw, "application/json")
        ensure_raw_object(session, digest, uri, len(raw), "application/json")
    except Exception:
        return None
    return digest


def _read_blob(session: Session, sha: str | None) -> dict[str, Any] | None:
    if not sha:
        return None
    row = first(
        session,
        "SELECT storage_uri FROM raw.raw_object WHERE sha256 = :sha",
        sha=sha,
    )
    if row is None:
        return None
    raw = read_storage_uri(str(row["storage_uri"]))
    if not raw:
        return None
    try:
        payload = json.loads(raw.decode("utf-8"))
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    return payload
