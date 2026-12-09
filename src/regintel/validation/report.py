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


def coverage_by_source(session: Session) -> dict:
    """One row per onboarded scope: records versus the source total, and attachment counts.

    This is the "is every source complete" query. A scope appears when it has a
    workflow run. Where the scope has awards or bids, the count is the current
    entities only: a superseded authorization or bid is not loaded. Awards and
    bids are reported separately. The reported total is the largest source
    total across that scope's runs.
    """
    rows = all_(
        session,
        """
        WITH latest_run AS (
          SELECT DISTINCT ON (scope_key)
                 run_id, source_id, scope_key, context, started_at
            FROM workflow.workflow_run
           WHERE scope_key IS NOT NULL
           ORDER BY scope_key, started_at DESC
        ),
        raw_counts AS (
          SELECT wr.scope_key, count(DISTINCT sr.source_record_id) AS n
            FROM raw.source_record sr
            JOIN raw.ingest_run ir ON ir.ingest_run_id = sr.ingest_run_id
            JOIN workflow.workflow_run wr ON wr.run_id = ir.workflow_run_id
           WHERE wr.scope_key IS NOT NULL
           GROUP BY wr.scope_key
        ),
        attach AS (
          SELECT h.scope_key,
                 count(*) AS total,
                 count(*) FILTER (WHERE h.status = 'stored') AS downloaded,
                 count(*) FILTER (WHERE h.status = 'stored' AND COALESCE(t.char_count, 0) > 0) AS extracted,
                 count(*) FILTER (WHERE h.status = 'stored' AND t.method = 'ocr') AS ocr,
                 count(*) FILTER (WHERE h.status = 'gap') AS gaps
            FROM workflow.harvest_item h
            LEFT JOIN doc.document_text t
              ON t.document_version_id = h.document_version_id
             AND t.role = 'active' AND t.superseded_at IS NULL
           GROUP BY h.scope_key
        )
        SELECT s.source_key, lr.scope_key, lr.run_id, lr.context,
               cp.records_done, raw_counts.n AS raw_records,
               cov.reachable_summary,
               COALESCE(att.total, 0) AS total,
               COALESCE(att.downloaded, 0) AS downloaded,
               COALESCE(att.extracted, 0) AS extracted,
               COALESCE(att.ocr, 0) AS ocr,
               COALESCE(att.gaps, 0) AS gaps
          FROM latest_run lr
          JOIN registry.source s ON s.source_id = lr.source_id
          LEFT JOIN workflow.backfill_checkpoint cp ON cp.run_id = lr.run_id
          LEFT JOIN raw_counts ON raw_counts.scope_key = lr.scope_key
          LEFT JOIN attach att ON att.scope_key = lr.scope_key
          LEFT JOIN LATERAL (
            SELECT reachable_summary
              FROM quality.coverage_report
             WHERE run_id = lr.run_id
             ORDER BY generated_at DESC
             LIMIT 1
          ) cov ON true
         ORDER BY s.source_key, lr.scope_key
        """,
    )
    sources = []
    for row in rows:
        context = _json(row["context"])
        summary = _json(row["reachable_summary"])
        reported = _reported_total(session, row["scope_key"], summary, context)
        entities = _current_entities(session, str(row["scope_key"]))
        if entities["known"]:
            loaded = entities["awards"] + entities["bids"]
        else:
            loaded = _loaded_count(session, row, summary, context)
        attachments = {
            "total": int(row["total"]),
            "downloaded": int(row["downloaded"]),
            "extracted": int(row["extracted"]),
            "ocr": int(row["ocr"]),
            "gaps": int(row["gaps"]),
        }
        sources.append(
            {
                "source": row["source_key"],
                "scope": row["scope_key"],
                "run_id": str(row["run_id"]),
                "records_loaded": loaded,
                "awards": entities["awards"],
                "bids": entities["bids"],
                "records_reported": None if reported is None else int(reported),
                "records_match": reported is not None and loaded == int(reported),
                "attachments": attachments,
            }
        )
    payload = {"ok": True, "sources": sources}
    audit(session, "regintel", "coverage.sources", "all", {"sources": len(sources)})
    return payload


def _current_entities(session: Session, scope_key: str) -> dict:
    """Current award blocks and bids ingested in this scope. Superseded versions do not count.

    An award is one spectrum block. Several blocks can share one licence.
    """
    row = first(
        session,
        """
        WITH linked AS (
          SELECT fe.fact_table, fe.fact_version_id
            FROM evidence.fact_evidence fe
            JOIN evidence.provenance p ON p.provenance_id = fe.provenance_id
            JOIN raw.source_record sr ON sr.source_record_id = p.source_record_id
            JOIN raw.ingest_run ir ON ir.ingest_run_id = sr.ingest_run_id
            JOIN workflow.workflow_run wr ON wr.run_id = ir.workflow_run_id
           WHERE wr.scope_key = :scope
             AND fe.fact_table IN (
               'canonical.spectrum_assignment_v', 'canonical.auction_bid_v'
             )
        )
        SELECT
          (SELECT count(DISTINCT s.entity_id)
             FROM canonical.spectrum_assignment_v s
             JOIN linked l
               ON l.fact_version_id = s.version_id
              AND l.fact_table = 'canonical.spectrum_assignment_v'
            WHERE s.superseded_at IS NULL) AS awards,
          (SELECT count(DISTINCT b.entity_id)
             FROM canonical.auction_bid_v b
             JOIN linked l
               ON l.fact_version_id = b.version_id
              AND l.fact_table = 'canonical.auction_bid_v'
            WHERE b.superseded_at IS NULL) AS bids,
          (SELECT count(*) FROM linked) AS known
        """,
        scope=scope_key,
    )
    return {
        "awards": int((row or {}).get("awards") or 0),
        "bids": int((row or {}).get("bids") or 0),
        "known": int((row or {}).get("known") or 0) > 0,
    }


def _loaded_count(session: Session, row, summary: dict, context: dict) -> int:
    """Records in this scope. Never the count of every row for the source.

    A declared relationship (a filing filed in this docket) wins when it finds
    rows. Otherwise the checkpoint, then records ingested under this scope.
    """
    membership = _membership_count(session, str(row["scope_key"]))
    if membership:
        return membership
    raw = int(row["raw_records"] or 0)
    if row["records_done"] is not None:
        done = int(row["records_done"])
        return max(done, raw)
    if summary.get("records_loaded") is not None:
        return max(int(summary["records_loaded"]), raw)
    return int(raw or context.get("records_loaded") or 0)


def _reported_total(session: Session, scope_key: str, summary: dict, context: dict) -> int | None:
    """The largest source total recorded for this scope, across every run."""
    found: list[int] = []
    if summary.get("records_reported") is not None:
        found.append(int(summary["records_reported"]))
    if context.get("source_reported") is not None:
        found.append(int(context["source_reported"]))
    for row in all_(
        session,
        "SELECT context FROM workflow.workflow_run WHERE scope_key = :scope",
        scope=scope_key,
    ):
        ctx = _json(row["context"])
        if ctx.get("source_reported") is not None:
            found.append(int(ctx["source_reported"]))
    for row in all_(
        session,
        "SELECT cursor FROM workflow.backfill_checkpoint WHERE scope_key = :scope",
        scope=scope_key,
    ):
        cursor = _json(row["cursor"])
        if cursor.get("source_reported") is not None:
            found.append(int(cursor["source_reported"]))
        windows = cursor.get("windows") or []
        if windows and all(isinstance(item, dict) and "total" in item for item in windows):
            found.append(sum(int(item["total"]) for item in windows))
    return max(found) if found else None


def _membership_count(session: Session, scope_key: str) -> int | None:
    """Filings related to this scope's identifier, when the spec declares one."""
    from regintel.connectors.spec_loader import find_spec, load_specs

    try:
        spec = find_spec(scope_key, load_specs())
    except KeyError:
        return None
    coverage = spec.get("coverage") or {}
    relationship = coverage.get("relationship")
    ident = coverage.get("scope_identifier") or {}
    scheme = ident.get("scheme")
    value = ident.get("value")
    if not relationship or not scheme or value in (None, ""):
        return None
    return int(
        scalar(
            session,
            """
            SELECT count(DISTINCT rel.from_entity_id)
              FROM canonical.identifier scope_id
              JOIN graph.relationship_v rel
                ON rel.to_entity_id = scope_id.entity_id
               AND rel.rel_type = :rel
               AND rel.superseded_at IS NULL
             WHERE scope_id.scheme = :scheme
               AND scope_id.value = :value
               AND scope_id.superseded_at IS NULL
            """,
            rel=relationship,
            scheme=scheme,
            value=str(value),
        )
        or 0
    )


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
    suspicious: int = 0,
    chunks: int = 0,
    chunks_with_locators: int | None = None,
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
        "suspicious_attachments": {"expect": "zero", "pass": int(suspicious) == 0, "suspicious": int(suspicious)},
        "locators": {
            "expect": "every_chunk_has_a_page_box",
            "pass": chunks_with_locators is None or int(chunks_with_locators) == int(chunks),
            "chunks": int(chunks),
            "with_locators": None if chunks_with_locators is None else int(chunks_with_locators),
        },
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
    suspicious = _suspicious(session, run["scope_key"])
    chunk_counts = _locator_counts(session, run["source_id"])
    done = evaluate_done(
        loaded=loaded,
        reported=int(reported) if reported is not None else None,
        attachments=attachments,
        gaps=gaps,
        has_coverage=coverage is not None,
        completion_rows=existing,
        parked=parked,
        suspicious=suspicious,
        chunks=chunk_counts["chunks"],
        chunks_with_locators=chunk_counts["with_locators"],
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


def _suspicious(session: Session, scope_key: str) -> int:
    from regintel.validation.audit import audit_attachments

    payload = audit_attachments(session, scope_key, dry_run=True)
    return int((payload.get("counts") or {}).get("suspicious") or 0)


def _locator_counts(session: Session, source_id) -> dict:
    row = first(
        session,
        """
        SELECT count(c.chunk_id) AS chunks,
               count(l.chunk_id) AS with_locators
          FROM doc.document d
          JOIN doc.document_version v ON v.document_id = d.document_id
          JOIN doc.document_text t
            ON t.document_version_id = v.document_version_id
           AND t.role = 'active' AND t.superseded_at IS NULL
          JOIN doc.document_text_chunk c ON c.document_text_id = t.document_text_id
          LEFT JOIN doc.document_text_chunk_loc l
            ON l.chunk_id = c.chunk_id AND l.loc_ordinal = 1
         WHERE d.source_id = :source
        """,
        source=source_id,
    )
    if row is None:
        return {"chunks": 0, "with_locators": 0}
    return {"chunks": int(row["chunks"] or 0), "with_locators": int(row["with_locators"] or 0)}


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
