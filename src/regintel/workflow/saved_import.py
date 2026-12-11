"""Load one file the orchestrator saved in a desktop browser onto a discover run."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from sqlalchemy.orm import Session

from regintel.connectors.document_harvest import observation_egress, observation_note
from regintel.db import all_, exec_, first
from regintel.fetch.guard import host_of
from regintel.fetch.sample import media_type_of
from regintel.fetch.store import ObjectStore
from regintel.ingest.canonical import ensure_raw_object
from regintel.runtime.ingest_shared import log_fetch
from regintel.workflow.engine import audit, checkpoint_row, ensure_checkpoint, save_checkpoint

OBTAINED_VIA = ("http_get", "browser_download", "manual")
_CLEARED = frozenset(
    {
        "host_challenged",
        "needs_desktop_browser",
        "captcha",
        "login_required",
        "waf_block",
        "http_denied",
        "http_block",
        "unfetched",
        "network_error",
        "browser_unavailable",
    }
)


def import_saved(
    session: Session,
    target: str,
    *,
    file: str,
    source_url: str,
    obtained_via: str,
    store: ObjectStore,
    egress: str,
    operator: str,
) -> dict:
    """Store one saved file against its URL. The same URL and sha256 changes nothing."""
    if obtained_via not in OBTAINED_VIA:
        return {"ok": False, "reason": "obtained_via must be http_get, browser_download, or manual"}
    run = _discover_run(session, target)
    if run is None:
        return {"ok": False, "reason": "unknown_run", "target": target}
    path = Path(file)
    if not path.is_file():
        return {"ok": False, "reason": "missing_file", "path": str(path)}
    body = path.read_bytes()
    if not body:
        return {"ok": False, "reason": "empty_file", "path": str(path)}
    media = media_type_of({}, body)
    digest, uri = store.put(body, media)
    source_id = _source_for_url(run, source_url)
    existing = first(
        session,
        """
        SELECT sha256 FROM raw.fetch
         WHERE source_id = :source AND url = :url AND sha256 = :sha
         LIMIT 1
        """,
        source=source_id,
        url=source_url,
        sha=digest,
    )
    created = existing is None
    if created:
        ensure_raw_object(session, digest, uri, len(body), media)
        mode = "browser" if obtained_via == "browser_download" else "http"
        log_fetch(
            session,
            source_id=source_id,
            url=source_url,
            method="GET",
            fetch_mode=mode,
            fetched_at=datetime.now(UTC).replace(microsecond=0),
            sha=digest,
            from_cache=False,
            http_status=200,
            byte_size=len(body),
            response_headers={"content-type": media},
        )
        note = observation_note(egress, mode) + "; finding=ok"
        exec_(
            session,
            """
            INSERT INTO registry.access_observation (
                source_id, host, url, egress, http_status, outcome, note, obtained_via, content_sha256
            ) VALUES (
                :source, :host, :url, :egress, 200, 'ok', :note, :via, :sha
            )
            """,
            source=source_id,
            host=host_of(source_url),
            url=source_url,
            egress=observation_egress(egress),
            note=note,
            via=obtained_via,
            sha=digest,
        )
    cleared = _clear_url_gaps(session, run["run_id"], source_url)
    _mark_done(session, run, source_id, source_url)
    audit(
        session,
        operator,
        "source.import_saved",
        str(run["scope_key"]),
        {"run_id": str(run["run_id"]), "url": source_url, "sha256": digest, "obtained_via": obtained_via},
    )
    session.commit()
    return {
        "ok": True,
        "idempotent": not created,
        "run_id": str(run["run_id"]),
        "source_id": str(source_id),
        "url": source_url,
        "sha256": digest,
        "media_type": media,
        "obtained_via": obtained_via,
        "gaps_cleared": cleared,
    }


def _discover_run(session: Session, target: str):
    try:
        run_id = UUID(str(target))
    except ValueError:
        run_id = None
    if run_id is not None:
        return first(
            session,
            """
            SELECT run_id, source_id, scope_key, input, context
              FROM workflow.workflow_run
             WHERE run_id = :id AND workflow_type = 'discover'
            """,
            id=run_id,
        )
    return first(
        session,
        """
        SELECT r.run_id, r.source_id, r.scope_key, r.input, r.context
          FROM workflow.workflow_run r
          LEFT JOIN registry.source s ON s.source_id = r.source_id
         WHERE r.workflow_type = 'discover'
           AND (r.scope_key = :key OR s.source_key = :key)
         ORDER BY r.started_at DESC
         LIMIT 1
        """,
        key=target,
    )


def _obj(value) -> dict:
    if isinstance(value, str):
        return json.loads(value)
    return dict(value or {})


def _source_for_url(run, url: str):
    context = _obj(run["context"])
    raw_ids = context.get("source_ids") or {}
    body = _obj(run["input"])
    for seed in body.get("seeds") or []:
        if seed.get("url") == url and seed.get("source_key") in raw_ids:
            return UUID(str(raw_ids[seed["source_key"]]))
    return run["source_id"]


def _clear_url_gaps(session: Session, run_id, url: str) -> int:
    rows = all_(
        session,
        """
        SELECT coverage_report_id, gaps
          FROM quality.coverage_report
         WHERE run_id = :run
        """,
        run=run_id,
    )
    cleared = 0
    for row in rows:
        gaps = row["gaps"]
        if isinstance(gaps, str):
            gaps = json.loads(gaps)
        if not isinstance(gaps, list):
            continue
        kept = []
        for gap in gaps:
            blocked = isinstance(gap, dict) and gap.get("what") == url and gap.get("why") in _CLEARED
            if blocked:
                cleared += 1
                continue
            kept.append(gap)
        if len(kept) == len(gaps):
            continue
        exec_(
            session,
            """
            UPDATE quality.coverage_report
               SET gaps = CAST(:gaps AS jsonb), generated_at = now()
             WHERE coverage_report_id = :id
            """,
            gaps=json.dumps(kept),
            id=row["coverage_report_id"],
        )
    return cleared


def _mark_done(session: Session, run, source_id, url: str) -> None:
    checkpoint_id = ensure_checkpoint(
        session,
        run_id=run["run_id"],
        source_id=source_id,
        scope_key=str(run["scope_key"]),
        mode="reachable_plus_gap_report",
        sample_limit=None,
    )
    current = checkpoint_row(session, checkpoint_id)
    cursor = dict(current["cursor"] or {})
    done = list(cursor.get("done") or [])
    if url in done:
        return
    done.append(url)
    cursor["done"] = done
    save_checkpoint(
        session,
        checkpoint_id,
        cursor=cursor,
        records_done=len(done),
        status=str(current["status"] or "running"),
        last_natural_key=url,
    )
