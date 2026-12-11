"""Bring already-fetched files and existing document rows into the current model.

The layout and the parser come from the source spec `import` block. Records go
through that parser and its map, so a filing, party, and identifier are written
the same way a live fetch writes them. Files go through the normal store and
extract path under their original URL. A second run skips a natural key that
was already mapped and a harvest row that already exists.

Commits happen every `import.batch_size` records (50 when the spec omits it),
so a stopped import resumes from the last mapped key.
"""

from __future__ import annotations

import importlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from regintel.config import Settings, load_settings
from regintel.connectors.spec_loader import find_spec, load_specs
from regintel.db import all_, exec_, first
from regintel.fetch.ledger import bind_download, filing_ref_from_url
from regintel.fetch.store import read_storage_uri, store_for
from regintel.ingest.canonical import record_by_natural_key
from regintel.runtime.ingest_shared import _ingest_run
from regintel.runtime.platform import ensure_scope, seed_platform
from regintel.workflow.engine import audit, create_request, create_run, set_run

_TOKEN = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
_HTTP = re.compile(r"https?://[^\s\"'<>]+")
_DEFAULT_BATCH = 50


def import_existing(
    session: Session,
    target: str,
    *,
    settings: Settings | None = None,
    raw_dir: str | None = None,
    from_database: bool = False,
    dry_run: bool = False,
    file: str | None = None,
    source_url: str | None = None,
    obtained_via: str | None = None,
) -> dict[str, Any]:
    """Import one bound source. Pass a directory, `--from-database`, or one obtained file."""
    settings = settings or load_settings()
    if file or source_url or obtained_via:
        return _import_obtained_file(
            session,
            target,
            settings=settings,
            file=file,
            source_url=source_url,
            obtained_via=obtained_via,
            dry_run=dry_run,
        )
    if not raw_dir and not from_database:
        return {
            "ok": False,
            "reason": "pass --raw-dir, --from-database, or --file with --source-url and --obtained-via",
        }
    specs = load_specs(settings.specs_dir)
    spec = find_spec(target, specs)
    platform = ensure_scope(session, seed_platform(session, specs), spec)
    rules = spec.get("import") or {}
    if not rules:
        return {"ok": False, "reason": "spec has no import block", "source": spec["source"]["key"]}
    source_id = platform.sources[spec["source"]["key"]]
    scope_key = spec["scope"]["key"]
    version_id = platform.versions[scope_key]
    # A previous import left `running` blocks the one-live-onboard index for this scope.
    _release_import_runs(session, scope_key)
    run_id = _import_run(session, spec, source_id, scope_key, settings)
    ingest_id = _import_ingest(session, version_id, run_id)
    counts = {"records": 0, "gaps": 0, "linked": 0, "stored": 0, "skipped": 0, "parents_filled": 0}
    try:
        if from_database:
            _link_documents(
                session, spec, source_id, scope_key, counts, dry_run=dry_run, store=store_for(settings)
            )
        if raw_dir:
            _import_dir(
                session,
                spec,
                Path(raw_dir),
                source_id,
                scope_key,
                ingest_id,
                run_id,
                counts,
                settings=settings,
                platform=platform,
                dry_run=dry_run,
            )
        counts.pop("_pending", None)
        closed = 0 if dry_run else _close_stored_url_gaps(session, source_id, scope_key)
        counts["gaps_closed"] = closed
        if not dry_run:
            audit(session, "connector:import", "import.completed", scope_key, counts)
        return {
            "ok": True,
            "dry_run": dry_run,
            "source": spec["source"]["key"],
            "scope": scope_key,
            "run_id": str(run_id),
            **counts,
        }
    finally:
        _close_import_run(session, run_id, ingest_id, dry_run=dry_run)


def _import_obtained_file(
    session: Session,
    target: str,
    *,
    settings: Settings,
    file: str | None,
    source_url: str | None,
    obtained_via: str | None,
    dry_run: bool,
) -> dict[str, Any]:
    """One tabular file saved outside this process. The spec's parser and mapping do the load."""
    if not file or not source_url or not obtained_via:
        return {"ok": False, "reason": "pass --file, --source-url, and --obtained-via together"}
    from regintel.ingest.tabular import OBTAINED_VIA

    if obtained_via not in OBTAINED_VIA:
        return {"ok": False, "reason": "obtained_via must be http_get, browser_download, or manual"}
    specs = load_specs(settings.specs_dir)
    spec = find_spec(target, specs)
    if spec.get("fetch", {}).get("template") != "tabular_file":
        return {
            "ok": False,
            "reason": "obtained file import is for tabular_file specs",
            "source": spec["source"]["key"],
            "template": spec.get("fetch", {}).get("template"),
        }
    scope_key = spec["scope"]["key"]
    path = Path(file)
    if not path.is_file():
        return {"ok": False, "reason": "missing_file", "source": spec["source"]["key"], "path": str(path)}
    if path.stat().st_size == 0:
        return {"ok": False, "reason": "empty_file", "source": spec["source"]["key"], "path": str(path)}
    if dry_run:
        from regintel.ingest.tabular import table_from_bytes

        body = Path(file).read_bytes() if Path(file).is_file() else b""
        parsed = (
            table_from_bytes(body, spec) if body else {"ok": False, "reason": "missing_file", "reported": 0}
        )
        return {
            "ok": bool(parsed.get("ok")),
            "dry_run": True,
            "source": spec["source"]["key"],
            "scope": scope_key,
            "records": int(parsed.get("reported") or 0),
            "reason": parsed.get("reason"),
            "url": source_url,
            "obtained_via": obtained_via,
        }
    platform = ensure_scope(session, seed_platform(session, specs), spec)
    source_id = platform.sources[spec["source"]["key"]]
    run_id = _live_or_import_run(session, spec, source_id, scope_key, settings)
    from regintel.ingest.tabular import ingest_obtained_file

    detail = ingest_obtained_file(session, settings, platform, spec, run_id, file, source_url, obtained_via)
    if detail.get("ok"):
        audit(
            session,
            "connector:import",
            "import.obtained_file",
            scope_key,
            {
                "url": source_url,
                "sha256": detail.get("sha256"),
                "obtained_via": obtained_via,
                "egress": detail.get("egress"),
                "created": detail.get("created"),
                "skipped": detail.get("skipped"),
            },
        )
        from regintel.workflow.engine import set_run

        _close_access_block(session, run_id)
        set_run(session, run_id, state="COMPLETED", status="completed")
        closed = _complete_blocked_onboards(session, scope_key)
    else:
        closed = 0
    return {
        "ok": bool(detail.get("ok")),
        "dry_run": False,
        "source": spec["source"]["key"],
        "scope": scope_key,
        "run_id": str(run_id),
        "records": int(detail.get("created") or 0),
        "skipped": int(detail.get("skipped") or 0),
        "reported": detail.get("reported"),
        "sha256": detail.get("sha256"),
        "url": detail.get("url") or source_url,
        "obtained_via": detail.get("obtained_via") or obtained_via,
        "egress": detail.get("egress") or settings.egress,
        "currency_filled": int(detail.get("currency_filled") or 0),
        "blocked_runs_closed": closed,
        "reason": detail.get("reason"),
    }


def _live_or_import_run(
    session: Session, spec: dict, source_id: UUID, scope_key: str, settings: Settings
) -> UUID:
    """Use the waiting onboard when one is open. Otherwise start an import run."""
    live = first(
        session,
        """
        SELECT run_id FROM workflow.workflow_run
         WHERE source_id = :source AND scope_key = :scope
           AND workflow_type IN ('onboard_source', 'drift_repair')
           AND status IN ('running', 'waiting')
         ORDER BY started_at DESC
         LIMIT 1
        """,
        source=source_id,
        scope=scope_key,
    )
    if live:
        return live["run_id"]
    return _import_run(session, spec, source_id, scope_key, settings)


def _close_access_block(session: Session, run_id: UUID) -> None:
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


_ACCESS_WHY = frozenset(
    {"captcha", "http_block", "http_status", "login", "login_required", "challenge", "403"}
)


def _complete_blocked_onboards(session: Session, scope_key: str) -> int:
    """Finish access-block onboards for this scope, including a failed one.

    A waiting ``BLOCKED_NEEDS_HUMAN`` run is the current stop. A run that
    failed before that status existed still closes when its own record shows
    the failure was an access block: the access gate, an access gap on its
    coverage report, or that state plus an access observation for the source.
    A failed run with another reason stays failed.
    """
    rows = all_(
        session,
        """
        SELECT run_id, status, state, source_id
          FROM workflow.workflow_run
         WHERE scope_key = :scope
           AND workflow_type IN ('onboard_source', 'drift_repair')
           AND status IN ('waiting', 'failed')
        """,
        scope=scope_key,
    )
    closed = 0
    for row in rows:
        if not _is_access_block_run(session, row):
            continue
        _close_access_block(session, row["run_id"])
        set_run(session, row["run_id"], state="COMPLETED", status="completed")
        closed += 1
    return closed


def _is_access_block_run(session: Session, row) -> bool:
    status = str(row["status"])
    state = str(row["state"])
    if status == "waiting" and state == "BLOCKED_NEEDS_HUMAN":
        return True
    if status != "failed":
        return False
    if _has_access_gate(session, row["run_id"]):
        return True
    if _coverage_says_access_block(session, row["run_id"]):
        return True
    return state == "BLOCKED_NEEDS_HUMAN" and _source_saw_access_block(session, row["source_id"])


def _has_access_gate(session: Session, run_id) -> bool:
    row = first(
        session,
        """
        SELECT 1 AS hit FROM workflow.workflow_step
         WHERE run_id = :run AND step_name = 'gate:access_block'
         LIMIT 1
        """,
        run=run_id,
    )
    return row is not None


def _coverage_says_access_block(session: Session, run_id) -> bool:
    rows = all_(
        session,
        "SELECT gaps FROM quality.coverage_report WHERE run_id = :run",
        run=run_id,
    )
    for row in rows:
        gaps = row["gaps"]
        if isinstance(gaps, str):
            gaps = json.loads(gaps)
        if not isinstance(gaps, list):
            continue
        for gap in gaps:
            if isinstance(gap, dict) and str(gap.get("why") or gap.get("reason") or "") in _ACCESS_WHY:
                return True
    return False


def _source_saw_access_block(session: Session, source_id) -> bool:
    if source_id is None:
        return False
    row = first(
        session,
        """
        SELECT 1 AS hit FROM registry.access_observation
         WHERE source_id = :source
           AND outcome IN ('captcha', 'http_block', 'login', 'login_required')
         LIMIT 1
        """,
        source=source_id,
    )
    return row is not None


def _release_import_runs(session: Session, scope_key: str) -> None:
    """Close import runs that were left running. They share the onboard lock."""
    rows = all_(
        session,
        """
        SELECT run_id FROM workflow.workflow_run
         WHERE scope_key = :scope
           AND status IN ('running', 'waiting')
           AND idempotency_key LIKE 'import-run:%'
        """,
        scope=scope_key,
    )
    for row in rows:
        set_run(session, row["run_id"], state="COMPLETED", status="completed")


def _close_import_run(session: Session, run_id: UUID, ingest_id: UUID, *, dry_run: bool) -> None:
    """An import is not an onboard. Leaving it running blocks the next crawl of this scope."""
    status = "cancelled" if dry_run else "completed"
    exec_(
        session,
        """
        UPDATE raw.ingest_run
           SET status = 'completed', finished_at = COALESCE(finished_at, now())
         WHERE ingest_run_id = :id AND status = 'running'
        """,
        id=ingest_id,
    )
    set_run(session, run_id, state="COMPLETED", status=status)


def _import_run(session: Session, spec: dict, source_id: UUID, scope_key: str, settings: Settings) -> UUID:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%f")
    request_id = create_request(
        session,
        target_ref=f"{spec['source']['key']}/{scope_key}",
        idempotency_key=f"import:{scope_key}:{stamp}",
        history_mode="full_history",
        requested_by=settings.operator,
    )
    # workflow_type ingest is outside the one-live-onboard index.
    return create_run(
        session,
        request_id=request_id,
        source_id=source_id,
        scope_key=scope_key,
        idempotency_key=f"import-run:{scope_key}:{stamp}",
        workflow_type="ingest",
    )


def _import_ingest(session: Session, version_id: UUID, run_id: UUID) -> UUID:
    existing = first(
        session,
        "SELECT ingest_run_id FROM raw.ingest_run WHERE workflow_run_id = :run ORDER BY ingest_run_id LIMIT 1",
        run=run_id,
    )
    if existing:
        return existing["ingest_run_id"]
    return _ingest_run(session, version_id, run_id)


def _fill(template: str, values: dict[str, Any]) -> str:
    def repl(match: re.Match[str]) -> str:
        key = match.group(1)
        if key not in values or values[key] is None:
            return match.group(0)
        return str(values[key])

    return _TOKEN.sub(repl, template)


def _close_stored_url_gaps(session, source_id, scope_key: str) -> int:
    """Close a missing_url gap once a stored file has the same identifier.

    The gap was recorded as ``missing:<relative path>`` before the URL was
    known. The stored harvest row or document carries the URL. The last path
    segment matches as itself, or as the tail after ``__`` once the extension
    is removed, or as a 32-character hex id inside that name. The row stays;
    its status becomes stored.
    """
    result = exec_(
        session,
        """
        UPDATE workflow.harvest_item AS gap
           SET status = 'stored',
               gap_reason = NULL,
               raw_sha256 = COALESCE(gap.raw_sha256, stored.raw_sha256),
               document_version_id = COALESCE(gap.document_version_id, stored.document_version_id),
               observed_at = now()
          FROM (
                SELECT source_url, raw_sha256, document_version_id, expected_filename
                  FROM workflow.harvest_item
                 WHERE scope_key = :scope AND status = 'stored'
                UNION ALL
                SELECT v.source_url, v.raw_sha256, v.document_version_id, NULL
                  FROM doc.document_version v
                  JOIN doc.document d ON d.document_id = v.document_id
                 WHERE d.source_id = :source
               ) AS stored
         WHERE gap.scope_key = :scope
           AND gap.status = 'gap'
           AND gap.gap_reason = 'missing_url'
           AND regexp_replace(regexp_replace(gap.source_url, '^missing:', ''), '^.*/', '') <> ''
           AND (
                regexp_replace(regexp_replace(gap.source_url, '^missing:', ''), '^.*/', '')
                  = regexp_replace(COALESCE(stored.expected_filename, stored.source_url), '^.*/', '')
                OR (
                    length(regexp_replace(
                        regexp_replace(regexp_replace(gap.source_url, '^missing:', ''), '^.*/', ''),
                        '^.*__|\\.[^.]*$', '', 'g'
                    )) >= 8
                    AND regexp_replace(
                        regexp_replace(regexp_replace(gap.source_url, '^missing:', ''), '^.*/', ''),
                        '^.*__|\\.[^.]*$', '', 'g'
                    ) IN (
                        regexp_replace(COALESCE(stored.expected_filename, stored.source_url), '^.*/', ''),
                        regexp_replace(
                            regexp_replace(COALESCE(stored.expected_filename, stored.source_url), '^.*/', ''),
                            '\\.[^.]*$', ''
                        )
                    )
                )
                OR (
                    regexp_replace(COALESCE(stored.expected_filename, stored.source_url), '^.*/', '')
                        ~ '^[0-9a-fA-F]{32}$'
                    AND position(
                        lower(regexp_replace(COALESCE(stored.expected_filename, stored.source_url), '^.*/', ''))
                        in lower(regexp_replace(regexp_replace(gap.source_url, '^missing:', ''), '^.*/', ''))
                    ) > 0
                )
           )
        """,
        scope=scope_key,
        source=source_id,
    )
    return int(result.rowcount or 0)


def _gap(
    session, scope_key: str, url: str, reason: str, parent: int | None, pattern: str | None, dry_run: bool
) -> None:
    if dry_run:
        return
    bind_download(
        session,
        scope_key=scope_key,
        url=url,
        status="gap",
        gap_reason=reason,
        parent_record_id=parent,
        url_pattern=pattern,
    )


def _batch(session, counts: dict, spec: dict, dry_run: bool) -> None:
    if dry_run:
        return
    counts["_pending"] = int(counts.get("_pending") or 0) + 1
    size = int((spec.get("import") or {}).get("batch_size") or _DEFAULT_BATCH)
    if counts["_pending"] >= size:
        session.commit()
        counts["_pending"] = 0


def _layouts(value) -> list[dict]:
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    if isinstance(value, dict) and value:
        return [value]
    return []


def _load(ref: dict):
    module = importlib.import_module(ref["module"])
    name = ref.get("function") or ref.get("parse") or ref.get("persist")
    return getattr(module, name)


def _path_values(path: Path, root: Path) -> dict[str, str]:
    relative = path.relative_to(root).as_posix()
    return {
        "parent_dir": path.parent.name,
        "parent": path.parent.name,
        "stem": path.stem,
        "name": path.name,
        "relative": relative,
    }


def _import_dir(
    session,
    spec,
    root: Path,
    source_id,
    scope_key,
    ingest_id,
    run_id,
    counts,
    *,
    settings: Settings,
    platform,
    dry_run: bool,
) -> None:
    rules = spec["import"]
    pattern = rules.get("parent_url_regex")
    exhibit_index: dict[str, dict] = {}
    store = store_for(settings)
    for layout in _layouts(rules.get("records")):
        glob = layout.get("glob")
        if not glob:
            continue
        for path in sorted(root.glob(glob)):
            if path.is_file():
                _import_record_file(
                    session,
                    spec,
                    layout,
                    root,
                    path,
                    source_id,
                    scope_key,
                    ingest_id,
                    run_id,
                    counts,
                    exhibit_index=exhibit_index,
                    settings=settings,
                    platform=platform,
                    store=store,
                    dry_run=dry_run,
                )
    for layout in _attachment_layouts(rules):
        _import_attachment_layout(
            session,
            spec,
            layout,
            root,
            source_id,
            scope_key,
            run_id,
            counts,
            exhibit_index=exhibit_index,
            settings=settings,
            pattern=pattern,
            dry_run=dry_run,
        )


def _import_record_file(
    session,
    spec,
    layout,
    root,
    path: Path,
    source_id,
    scope_key,
    ingest_id,
    run_id,
    counts,
    *,
    exhibit_index,
    settings,
    platform,
    store,
    dry_run: bool,
) -> None:
    rules = spec["import"]
    pattern = rules.get("parent_url_regex")
    relative = path.relative_to(root).as_posix()
    body = path.read_bytes()
    if not body.strip():
        counts["gaps"] += 1
        _gap(session, scope_key, f"missing:{relative}", "empty_capture", None, pattern, dry_run)
        _batch(session, counts, spec, dry_run)
        return
    values = _path_values(path, root)
    try:
        parsed_rows, raw_rows = _rows(layout, body)
    except (json.JSONDecodeError, UnicodeError, ValueError):
        counts["gaps"] += 1
        _gap(session, scope_key, f"missing:{relative}", "unreadable_capture", None, pattern, dry_run)
        _batch(session, counts, spec, dry_run)
        return
    if not layout.get("map"):
        counts["gaps"] += 1
        _gap(session, scope_key, f"missing:{relative}", "no_mapper", None, pattern, dry_run)
        _batch(session, counts, spec, dry_run)
        return
    mapper = _load(layout["map"])
    parser = _load(layout["parser"]) if layout.get("parser") else None
    for item, raw in zip(parsed_rows, raw_rows, strict=True):
        parsed = _parse_row(parser, item, layout, values, spec)
        if not isinstance(parsed, dict):
            counts["gaps"] += 1
            _gap(session, scope_key, f"missing:{relative}", "unreadable_capture", None, pattern, dry_run)
            _batch(session, counts, spec, dry_run)
            continue
        if dry_run:
            counts["records"] += 1
            continue
        result = mapper(
            session, platform=platform, spec=spec, ingest_id=ingest_id, parsed=parsed, raw=raw, store=store
        )
        record_id = result.get("record_id")
        if result.get("skipped"):
            counts["skipped"] += 1
            if record_id:
                # Already loaded: its exhibits still need their URL and parent on a re-run.
                _remember_exhibits(exhibit_index, parsed.get("exhibits"), record_id)
        elif result.get("mapped"):
            counts["records"] += 1
            _remember_exhibits(exhibit_index, parsed.get("exhibits"), record_id)
        if result.get("gap"):
            counts["gaps"] += 1
            page = str(parsed.get("url") or f"missing:{relative}")
            _gap(session, scope_key, page, str(result["gap"]), record_id, pattern, dry_run)
        _batch(session, counts, spec, dry_run)


def _rows(layout: dict, body: bytes) -> tuple[list, list[bytes]]:
    if layout.get("format") == "html":
        return [body.decode("utf-8", "replace")], [body]
    payload = json.loads(body)
    list_key = layout.get("list_key")
    if list_key and isinstance(payload, dict):
        items = payload.get(list_key) or []
        if not isinstance(items, list):
            raise ValueError(list_key)
        return items, [json.dumps(item).encode() for item in items]
    return [payload], [body]


def _parse_row(parser, item, layout: dict, values: dict[str, str], spec: dict | None = None):
    discover = None
    if spec is not None:
        from regintel.connectors.discover import discovery_rules

        rules = discovery_rules(spec)
        if rules.get("pattern"):
            discover = rules
    if parser is None:
        parsed = item if isinstance(item, dict) else {"body": item}
    elif discover is not None:
        parsed = parser(item, "", discover=discover)
    elif isinstance(item, dict):
        parsed = parser(item, "")
    else:
        parsed = parser(item, "")
    if not isinstance(parsed, dict):
        return parsed
    if layout.get("format") == "html" and not parsed.get("file_number"):
        parsed["file_number"] = values.get("parent_dir") or ""
    return parsed


def _remember_exhibits(index: dict, exhibits, parent_id) -> None:
    for exhibit in exhibits or []:
        if isinstance(exhibit, str):
            url, filename, path = exhibit, "", ""
        elif isinstance(exhibit, dict):
            url = str(exhibit.get("url") or "")
            filename = str(exhibit.get("filename") or "")
            path = str(exhibit.get("path") or "")
        else:
            continue
        if not url.startswith("http"):
            continue
        info = {"url": url, "parent": parent_id}
        if filename:
            index[filename] = info
        if path:
            index[path] = info
        tail = url.rstrip("/").rsplit("/", 1)[-1]
        if tail:
            index[tail] = info


def _attachment_layouts(rules: dict) -> list[dict]:
    return _layouts(rules.get("attachments"))


def _import_attachment_layout(
    session,
    spec,
    layout,
    root,
    source_id,
    scope_key,
    run_id,
    counts,
    *,
    exhibit_index,
    settings,
    pattern,
    dry_run: bool,
) -> None:
    manifest = _load_manifest(root, layout.get("manifest"), layout)
    glob = layout.get("glob")
    if not glob:
        for rel, info in manifest.items():
            path = root / rel
            if path.is_file():
                _store_from_manifest(
                    session,
                    spec,
                    layout,
                    root,
                    path,
                    info,
                    source_id,
                    scope_key,
                    run_id,
                    counts,
                    settings=settings,
                    pattern=pattern,
                    dry_run=dry_run,
                )
        return
    manifest_path = (root / str(layout["manifest"])).resolve() if layout.get("manifest") else None
    for path in sorted(root.glob(glob)):
        if not path.is_file():
            continue
        if manifest_path is not None and path.resolve() == manifest_path:
            continue
        relative = path.relative_to(root).as_posix()
        info = (
            manifest.get(relative)
            or manifest.get(path.name)
            or exhibit_index.get(path.name)
            or exhibit_index.get(relative)
        )
        if info is None:
            counts["gaps"] += 1
            _gap(session, scope_key, f"missing:{relative}", "missing_url", None, pattern, dry_run)
            _batch(session, counts, spec, dry_run)
            continue
        _store_from_manifest(
            session,
            spec,
            layout,
            root,
            path,
            info,
            source_id,
            scope_key,
            run_id,
            counts,
            settings=settings,
            pattern=pattern,
            dry_run=dry_run,
        )


def _load_manifest(root: Path, name: str | None, layout: dict) -> dict[str, dict]:
    if not name:
        return {}
    path = root / name
    if not path.is_file() or path.stat().st_size == 0:
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}
    url_field = layout.get("url_field") or "url"
    path_field = layout.get("path_field") or "path"
    parent_field = layout.get("parent_field") or "parent"
    found: dict[str, dict] = {}
    rows: list = []
    if isinstance(payload, list):
        rows = payload
    elif isinstance(payload, dict) and isinstance(payload.get("files"), dict):
        for filename, url in payload["files"].items():
            if isinstance(url, str):
                found[str(filename)] = {"url": url, "parent": None}
        return found
    elif isinstance(payload, dict) and isinstance(payload.get("attachments"), list):
        rows = payload["attachments"]
    elif isinstance(payload, dict):
        for key, value in payload.items():
            if key in {"fetched_at", "source_page"}:
                continue
            if isinstance(value, str) and value.startswith("http"):
                found[str(key)] = {"url": value, "parent": None}
            elif isinstance(value, dict) and str(value.get(url_field) or "").startswith("http"):
                found[str(value.get(path_field) or key)] = {
                    "url": str(value[url_field]),
                    "parent": value.get(parent_field),
                }
        return found
    for row in rows:
        if not isinstance(row, dict):
            continue
        url = str(row.get(url_field) or "")
        rel = str(row.get(path_field) or "")
        if url.startswith("http") and rel:
            found[rel] = {"url": url, "parent": row.get(parent_field)}
    return found


def _store_from_manifest(
    session,
    spec,
    layout,
    root,
    path,
    info,
    source_id,
    scope_key,
    run_id,
    counts,
    *,
    settings,
    pattern,
    dry_run: bool,
) -> None:
    url = str(info.get("url") or "")
    relative = path.relative_to(root).as_posix()
    if not url.startswith("http"):
        counts["gaps"] += 1
        _gap(session, scope_key, f"missing:{relative}", "missing_url", None, pattern, dry_run)
        _batch(session, counts, spec, dry_run)
        return
    if path.stat().st_size == 0:
        counts["gaps"] += 1
        _gap(session, scope_key, url, "empty_capture", None, pattern, dry_run)
        _batch(session, counts, spec, dry_run)
        return
    parent_value = info.get("parent")
    parent_id = parent_value if isinstance(parent_value, int) else None
    if parent_id is None:
        parent_id = _parent_id(session, spec, source_id, layout, relative, parent_value, url)
    _store_bytes_at(
        session,
        spec,
        source_id,
        scope_key,
        run_id,
        url,
        path,
        parent_id,
        counts,
        settings=settings,
        dry_run=dry_run,
    )


def _parent_id(session, spec, source_id, layout, relative: str, parent_value, url: str) -> int | None:
    rules = spec["import"]
    prefix = str(rules.get("scope_natural_key_prefix") or "")
    template = rules.get("parent_natural_key")
    candidates: list[str] = []
    if parent_value:
        candidates.append(str(parent_value))
        if template:
            candidates.append(_fill(str(template), {"parent": parent_value, "ref": parent_value}))
    from_path = _parent_from_path(spec, layout, relative)
    if from_path:
        candidates.append(from_path)
    for key in candidates:
        if not _in_scope(key, prefix):
            continue
        found = record_by_natural_key(session, source_id, key)
        if found is not None:
            return int(found["source_record_id"])
    pattern = rules.get("parent_url_regex")
    ref = filing_ref_from_url(url, pattern) if pattern else None
    if ref and template:
        key = _fill(str(template), {"ref": ref, "parent": ref})
        if _in_scope(key, prefix):
            found = record_by_natural_key(session, source_id, key)
            if found is not None:
                return int(found["source_record_id"])
    return None


def _parent_from_path(spec: dict, layout: dict, relative: str) -> str | None:
    attachments = (spec.get("import") or {}).get("attachments")
    fallback = attachments.get("parent_from_path") if isinstance(attachments, dict) else None
    rule = layout.get("parent_from_path") or fallback
    template = (spec.get("import") or {}).get("parent_natural_key")
    if not rule or not template or not isinstance(rule, str):
        return None
    matched = re.search(rule, relative)
    if not matched:
        return None
    return _fill(template, matched.groupdict())


def _in_scope(natural_key: str, prefix: str) -> bool:
    if not prefix:
        return True
    return natural_key.casefold().startswith(prefix.casefold())


def _store_bytes_at(
    session,
    spec,
    source_id,
    scope_key,
    run_id,
    url,
    path: Path,
    parent_id,
    counts,
    *,
    settings,
    dry_run: bool,
) -> None:
    status, gap_reason = _harvest_status(session, scope_key, url)
    if status == "stored" or gap_reason == "unsupported_format":
        counts["skipped"] += 1
        _batch(session, counts, spec, dry_run)
        return
    if dry_run:
        counts["stored"] += 1
        return
    from regintel.ingest.documents import save_downloaded_body

    saved = save_downloaded_body(
        session,
        settings,
        source_id=source_id,
        scope_key=scope_key,
        url=url,
        body=path.read_bytes(),
        parent_record_id=parent_id,
        title=path.name,
        doc_kind="attachment",
        method="get",
        run_id=run_id,
    )
    if saved.get("ok"):
        counts["stored"] += 1
    else:
        counts["gaps"] += 1
    _batch(session, counts, spec, dry_run)


def _harvest_status(session, scope_key: str, url: str) -> tuple[str | None, str | None]:
    row = first(
        session,
        """
        SELECT status, gap_reason FROM workflow.harvest_item
         WHERE scope_key = :scope AND source_url = :url
        """,
        scope=scope_key,
        url=url,
    )
    if row is None:
        return None, None
    return str(row["status"]), (str(row["gap_reason"]) if row["gap_reason"] else None)


def _link_documents(session, spec, source_id, scope_key, counts, *, dry_run: bool, store) -> None:
    """Bind harvest rows to document versions already stored for this scope.

    A document is in scope when a source record for this scope references its
    URL, or when the URL's filing ref is one of those records. A second run
    counts the row as skipped.
    """
    parents, scoped = _parents_for_scope(session, spec, source_id, store)
    rows = all_(
        session,
        """
        SELECT DISTINCT ON (v.source_url)
               v.source_url, v.document_version_id, v.raw_sha256
          FROM doc.document d
          JOIN doc.document_version v ON v.document_id = d.document_id
          LEFT JOIN doc.document_text t
            ON t.document_version_id = v.document_version_id
           AND t.role = 'active' AND t.superseded_at IS NULL
         WHERE d.source_id = :source
         ORDER BY v.source_url, (t.document_text_id IS NOT NULL) DESC, v.retrieved_at DESC
        """,
        source=source_id,
    )
    rules = spec["import"]
    pattern = rules.get("parent_url_regex")
    template = rules.get("parent_natural_key")
    prefix = str(rules.get("scope_natural_key_prefix") or "")
    for row in rows:
        url = str(row["source_url"])
        parent = parents.get(url)
        ref = filing_ref_from_url(url, pattern) if pattern else None
        if parent is None and ref and template:
            key = _fill(str(template), {"ref": ref, "parent": ref})
            if key in scoped and _in_scope(key, prefix):
                parent = scoped[key]
        if parent is None:
            continue
        if dry_run:
            counts["linked"] += 1
            continue
        existing = first(
            session,
            """
            SELECT status, parent_record_id, document_version_id
              FROM workflow.harvest_item
             WHERE scope_key = :scope AND source_url = :url
            """,
            scope=scope_key,
            url=url,
        )
        if existing and existing["status"] == "stored" and existing["document_version_id"]:
            if existing["parent_record_id"] is None:
                exec_(
                    session,
                    """
                    UPDATE workflow.harvest_item
                       SET parent_record_id = :parent
                     WHERE scope_key = :scope AND source_url = :url
                       AND parent_record_id IS NULL
                    """,
                    parent=parent,
                    scope=scope_key,
                    url=url,
                )
                counts["parents_filled"] += 1
            counts["skipped"] += 1
            continue
        bind_download(
            session,
            scope_key=scope_key,
            url=url,
            status="stored",
            method="get",
            sha256=row["raw_sha256"],
            document_version_id=row["document_version_id"],
            filing_ref=ref,
            parent_record_id=parent,
            url_pattern=pattern,
        )
        counts["linked"] += 1


def _parents_for_scope(session, spec, source_id, store) -> tuple[dict[str, int], dict[str, int]]:
    """URL and natural key to the source record that cites them, for this scope."""
    del store
    rules = spec.get("import") or {}
    resolution = rules.get("parent_resolution") or {}
    prefix = str(rules.get("scope_natural_key_prefix") or "")
    record_type = resolution.get("record_type")
    sql = """
        SELECT sr.source_record_id, sr.natural_key, ro.storage_uri, ro.sha256
          FROM raw.source_record sr
          JOIN raw.raw_object ro ON ro.sha256 = sr.raw_sha256
         WHERE sr.source_id = :source
    """
    params: dict[str, Any] = {"source": source_id}
    if record_type:
        sql += " AND sr.record_type = :rtype"
        params["rtype"] = record_type
    rows = all_(session, sql, **params)
    parents: dict[str, int] = {}
    scoped: dict[str, int] = {}
    seen: set[str] = set()
    id_field = str(resolution.get("id_field") or "")
    scope_field = str(resolution.get("scope_field") or "")
    scope_value = str(resolution.get("scope_value") or "")
    url_fields = list(resolution.get("url_fields") or [])
    natural = str(resolution.get("natural_key") or "")
    list_key = resolution.get("list_key")
    by_key = {str(row["natural_key"]): int(row["source_record_id"]) for row in rows}
    for row in rows:
        digest = str(row["sha256"])
        key = str(row["natural_key"])
        record_id = int(row["source_record_id"])
        if prefix and not _in_scope(key, prefix):
            continue
        if digest in seen:
            # One stored page holds many records. Parsing the same bytes again finds nothing new.
            continue
        data = read_storage_uri(str(row["storage_uri"]))
        if not data:
            if not resolution and _in_scope(key, prefix):
                scoped.setdefault(key, record_id)
            continue
        try:
            payload = json.loads(data)
        except json.JSONDecodeError:
            if _in_scope(key, prefix):
                scoped[key] = record_id
                for url in _HTTP.findall(data.decode("utf-8", "replace")):
                    parents.setdefault(url, record_id)
            continue
        if not resolution:
            if _in_scope(key, prefix):
                scoped[key] = record_id
                for url in _HTTP.findall(data.decode("utf-8", "replace")):
                    parents.setdefault(url, record_id)
            continue
        seen.add(digest)
        items = _resolution_items(payload, list_key)
        for item in items:
            if scope_field and scope_value and scope_value not in _values_at(item, scope_field):
                continue
            ident = _values_at(item, id_field) if id_field else []
            item_key = key
            if ident and natural:
                leaf = id_field.split(".")[-1]
                item_key = _fill(
                    natural, {leaf: ident[0], "id": ident[0], "ref": ident[0], "parent": ident[0]}
                )
            item_id = by_key.get(item_key)
            if item_id is None or not _in_scope(item_key, prefix):
                continue
            scoped[item_key] = item_id
            for field in url_fields:
                for url in _values_at(item, field):
                    if url.startswith("http"):
                        parents.setdefault(url, item_id)
    return parents, scoped


def _resolution_items(payload, list_key) -> list[dict]:
    if list_key and isinstance(payload, dict) and isinstance(payload.get(list_key), list):
        return [item for item in payload[list_key] if isinstance(item, dict)]
    if isinstance(payload, dict):
        return [payload]
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    return []


def _values_at(record: dict, field: str) -> list[str]:
    current: list[Any] = [record]
    for part in field.split("."):
        nxt: list[Any] = []
        for item in current:
            if isinstance(item, dict):
                value = item.get(part)
                if isinstance(value, list):
                    nxt.extend(value)
                elif value is not None:
                    nxt.append(value)
            elif isinstance(item, list):
                for child in item:
                    if isinstance(child, dict) and child.get(part) is not None:
                        value = child[part]
                        if isinstance(value, list):
                            nxt.extend(value)
                        else:
                            nxt.append(value)
        current = nxt
    found: list[str] = []
    for item in current:
        if isinstance(item, str) and item:
            found.append(item)
        elif isinstance(item, (int, float)) and not isinstance(item, bool):
            found.append(str(item))
    return found
