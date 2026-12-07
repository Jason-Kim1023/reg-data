"""Ingest for ULS, ECFS, and ICFS. Fixture files by default; live HTTP when configured."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy.orm import Session

from regintel.db import exec_
from regintel.fetch.store import ObjectStore
from regintel.ingest.canonical import (
    ensure_raw_object,
)

EPOCH = datetime(2026, 12, 5, tzinfo=UTC)



def _load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _iso(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def log_fetch(
    session: Session,
    *,
    source_id: UUID,
    url: str,
    method: str,
    fetch_mode: str,
    fetched_at: datetime,
    sha: str | None = None,
    from_cache: bool = True,
    http_status: int = 200,
    byte_size: int | None = None,
    response_headers: dict | None = None,
) -> None:
    """Record a fetch. `byte_size` is the payload length, never a zero Content-Length."""
    headers = dict(response_headers or {})
    if byte_size is not None:
        headers["byte_size"] = int(byte_size)
    exec_(
        session,
        """
        INSERT INTO raw.fetch (
            source_id, url, method, fetch_mode, http_status, sha256, fetched_at, from_cache,
            response_headers
        ) VALUES (
            :source, :url, :method, :mode, :status, :sha, :at, :cache, CAST(:headers AS jsonb)
        )
        """,
        source=source_id,
        url=url,
        method=method,
        mode=fetch_mode,
        status=http_status,
        sha=sha,
        at=fetched_at,
        cache=from_cache,
        headers=json.dumps(headers) if headers else None,
    )


def write_coverage(
    session: Session,
    *,
    run_id: UUID,
    source_id: UUID,
    scope_key: str,
    history_mode: str,
    summary: dict,
    gaps: list[dict],
) -> None:
    exec_(
        session,
        """
        INSERT INTO quality.coverage_report (
            run_id, source_id, scope_key, history_mode, reachable_summary, gaps
        ) VALUES (
            :run, :source, :scope, :mode, CAST(:summary AS jsonb), CAST(:gaps AS jsonb)
        )
        """,
        run=run_id,
        source=source_id,
        scope=scope_key,
        mode=history_mode,
        summary=json.dumps(summary),
        gaps=json.dumps(gaps),
    )


def _ingest_run(session: Session, version_id: UUID, workflow_run_id: UUID) -> UUID:
    ingest_id = uuid4()
    exec_(
        session,
        """
        INSERT INTO raw.ingest_run (ingest_run_id, integration_version_id, workflow_run_id, mode, status)
        VALUES (:id, :version, :run, 'shadow', 'running')
        """,
        id=ingest_id,
        version=version_id,
        run=workflow_run_id,
    )
    return ingest_id


def _finish_ingest(session: Session, ingest_id: UUID, stats: dict) -> None:
    exec_(
        session,
        """
        UPDATE raw.ingest_run
           SET status = 'completed', finished_at = now(), stats = CAST(:stats AS jsonb)
         WHERE ingest_run_id = :id
        """,
        id=ingest_id,
        stats=json.dumps(stats),
    )


def _store_bytes(session: Session, store: ObjectStore, data: bytes, media: str) -> str:
    digest, uri = store.put(data, media)
    ensure_raw_object(session, digest, uri, len(data), media)
    return digest


