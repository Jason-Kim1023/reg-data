"""Coverage counts and the one completion report.

`definition_of_done` in the policy file is the checklist. This module
evaluates it and writes `workflow.completion` once.
"""

from __future__ import annotations

import json

from sqlalchemy.orm import Session

from regintel.db import all_, exec_, first, scalar
from regintel.policy.loader import load_policy
from regintel.runtime.pipelines import write_coverage
from regintel.workflow.engine import audit

_ATTACHMENT_KEYS = ("total", "downloaded", "extracted", "ocr", "gaps")


def coverage_for_run(session: Session, run_id: str, *, dry_run: bool = False) -> dict:
    """Count stored, extracted, OCR'd, and gapped attachments for one run's scope."""
    run = _run(session, run_id)
    scope = run["scope_key"]
    rows = all_(
        session,
        """
        SELECT h.status, h.gap_reason, h.source_url, t.method, t.char_count
          FROM workflow.harvest_item h
          LEFT JOIN doc.document_text t
            ON t.document_version_id = h.document_version_id
           AND t.role = 'active' AND t.superseded_at IS NULL
         WHERE h.scope_key = :scope
        """,
        scope=scope,
    )
    downloaded = extracted = ocr = 0
    gaps = []
    for row in rows:
        if row["status"] == "stored":
            downloaded += 1
            if row["char_count"]:
                extracted += 1
            if row["method"] == "ocr":
                ocr += 1
        elif row["status"] == "gap":
            gaps.append(
                {
                    "what": row["source_url"],
                    "why": row["gap_reason"] or "gap",
                    "host": None,
                    "stance": "harvest",
                }
            )
    attachments = {
        "total": len(rows),
        "downloaded": downloaded,
        "extracted": extracted,
        "ocr": ocr,
        "gaps": len(gaps),
    }
    checkpoint = first(
        session,
        "SELECT records_done FROM workflow.backfill_checkpoint WHERE run_id = :run",
        run=run_id,
    )
    context = run["context"] if isinstance(run["context"], dict) else _json(run["context"])
    loaded = int(checkpoint["records_done"]) if checkpoint else int(context.get("records_loaded") or 0)
    reported = context.get("source_reported")
    summary = {
        "records_loaded": loaded,
        "records_reported": reported,
        "attachments": attachments,
    }
    payload = {"ok": True, "scope": scope, "run_id": str(run_id), "dry_run": dry_run, "summary": summary, "gaps": gaps}
    if dry_run:
        return payload
    existing = first(
        session,
        """
        SELECT coverage_report_id FROM quality.coverage_report
         WHERE run_id = :run
         ORDER BY generated_at DESC
         LIMIT 1
        """,
        run=run_id,
    )
    if existing:
        exec_(
            session,
            """
            UPDATE quality.coverage_report
               SET reachable_summary = CAST(:summary AS jsonb),
                   gaps = CAST(:gaps AS jsonb),
                   generated_at = now()
             WHERE coverage_report_id = :id
            """,
            id=existing["coverage_report_id"],
            summary=json.dumps(summary),
            gaps=json.dumps(gaps),
        )
    else:
        history = run_history(context)
        write_coverage(
            session,
            run_id=run["run_id"],
            source_id=run["source_id"],
            scope_key=scope,
            history_mode=history,
            summary=summary,
            gaps=gaps,
        )
    audit(session, "regintel", "coverage.write", scope, payload)
    return payload


def run_history(context: dict) -> str:
    mode = str(context.get("history_mode") or "full_history")
    if mode not in {"sample", "full_history", "reachable_plus_gap_report"}:
        return "full_history"
    return mode


def evaluate_done(
    *,
    loaded: int,
    reported: int | None,
    attachments: dict,
    gaps: list[dict],
    has_coverage: bool,
    completion_rows: int,
    parked: int,
) -> dict:
    """Score the policy checklist. `completion_rows` is the count before this call writes one."""
    records_ok = reported is not None and int(loaded) == int(reported)
    attachment_keys = all(key in (attachments or {}) for key in _ATTACHMENT_KEYS)
    gaps_explained = all(bool(gap.get("why") or gap.get("reason")) for gap in gaps)
    items = {
        "records": {
            "expect": "loaded_vs_source_reported_total",
            "pass": records_ok,
            "loaded": int(loaded),
            "reported": None if reported is None else int(reported),
        },
        "attachments": {
            "expect": list(_ATTACHMENT_KEYS),
            "pass": attachment_keys and gaps_explained,
            "attachments": attachments or {},
        },
        "coverage_report": {"expect": "required", "pass": has_coverage},
        "completion_report": {"expect": "one", "pass": completion_rows <= 1},
        "intermediate_human_check_ins": {"expect": "none", "pass": parked == 0, "parked": parked},
    }
    return {"ok": all(item["pass"] for item in items.values()), "items": items}


def report_run(session: Session, run_id: str, *, dry_run: bool = False, policy_path=None) -> dict:
    """Check definition_of_done and write the single workflow.completion row."""
    policy = load_policy(policy_path)
    checklist = list(policy.definition_of_done)
    run = _run(session, run_id)
    context = run["context"] if isinstance(run["context"], dict) else _json(run["context"])
    coverage = first(
        session,
        """
        SELECT coverage_report_id, reachable_summary, gaps
          FROM quality.coverage_report
         WHERE run_id = :run
         ORDER BY generated_at DESC
         LIMIT 1
        """,
        run=run_id,
    )
    summary = _json(coverage["reachable_summary"]) if coverage else {}
    gaps = _json(coverage["gaps"]) if coverage else []
    if not isinstance(gaps, list):
        gaps = []
    attachments = summary.get("attachments") or context.get("attachments") or {}
    checkpoint = first(
        session,
        "SELECT records_done FROM workflow.backfill_checkpoint WHERE run_id = :run",
        run=run_id,
    )
    loaded = int(checkpoint["records_done"]) if checkpoint else int(summary.get("records_loaded") or context.get("records_loaded") or 0)
    reported = summary.get("records_reported", context.get("source_reported"))
    parked = int(
        scalar(
            session,
            """
            SELECT count(*)
              FROM workflow.workflow_step s
              JOIN workflow.job j ON j.step_id = s.step_id
             WHERE s.run_id = :run AND j.status = 'waiting'
            """,
            run=run_id,
        )
        or 0
    )
    existing = int(
        scalar(session, "SELECT count(*) FROM workflow.completion WHERE run_id = :run", run=run_id) or 0
    )
    done = evaluate_done(
        loaded=loaded,
        reported=int(reported) if reported is not None else None,
        attachments=attachments,
        gaps=gaps,
        has_coverage=coverage is not None,
        completion_rows=existing,
        parked=parked,
    )
    done["checklist"] = checklist
    done["run_id"] = str(run["run_id"])
    done["scope"] = run["scope_key"]
    done["dry_run"] = dry_run
    if dry_run:
        return done
    stored_attachments = dict(attachments)
    stored_attachments["definition_of_done"] = done["items"]
    if existing == 0:
        exec_(
            session,
            """
            INSERT INTO workflow.completion (
                run_id, source_id, scope_key, records_loaded, records_reported,
                attachments, coverage_report_id, parked, notify_hook
            ) VALUES (
                :run, :source, :scope, :loaded, :reported,
                CAST(:attachments AS jsonb), :coverage, '[]'::jsonb, 'audit.event'
            )
            ON CONFLICT (run_id) DO NOTHING
            """,
            run=run["run_id"],
            source=run["source_id"],
            scope=run["scope_key"],
            loaded=loaded,
            reported=int(reported) if reported is not None else None,
            attachments=json.dumps(stored_attachments),
            coverage=coverage["coverage_report_id"] if coverage else None,
        )
    else:
        exec_(
            session,
            """
            UPDATE workflow.completion
               SET attachments = COALESCE(attachments, '{}'::jsonb) || CAST(:extra AS jsonb)
             WHERE run_id = :run
            """,
            run=run["run_id"],
            extra=json.dumps({"definition_of_done": done["items"]}),
        )
    after = int(scalar(session, "SELECT count(*) FROM workflow.completion WHERE run_id = :run", run=run_id) or 0)
    done["items"]["completion_report"]["pass"] = after == 1
    done["ok"] = all(item["pass"] for item in done["items"].values())
    audit(session, "regintel", "report.definition_of_done", run["scope_key"], done)
    return done


def _run(session: Session, run_id: str) -> dict:
    row = first(
        session,
        """
        SELECT run_id, source_id, scope_key, context
          FROM workflow.workflow_run
         WHERE run_id = :id
        """,
        id=run_id,
    )
    if row is None:
        raise ValueError(f"unknown run {run_id}")
    return dict(row)


def _json(value):
    if isinstance(value, str):
        return json.loads(value)
    return value or {}
