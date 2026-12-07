"""Bring already-fetched files and existing document rows into the current model.

The layout comes from the source spec `import` block. A second run does not
insert another source record for the same bytes, another active document
version, or another harvest row for the same URL. An empty or missing capture
is a harvest gap.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from regintel.config import Settings, load_settings
from regintel.connectors.spec_loader import find_spec, load_specs
from regintel.db import all_, exec_, first, scalar
from regintel.fetch.ledger import bind_download, filing_ref_from_url
from regintel.ingest.canonical import ensure_raw_object, insert_source_record_ex
from regintel.runtime.ingest_shared import _ingest_run
from regintel.runtime.platform import ensure_scope, seed_platform
from regintel.workflow.engine import audit, create_request, create_run

_TOKEN = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


def import_existing(
    session: Session,
    target: str,
    *,
    settings: Settings | None = None,
    raw_dir: str | None = None,
    from_database: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Import one bound source. Pass a directory, `--from-database`, or both."""
    settings = settings or load_settings()
    if not raw_dir and not from_database:
        return {"ok": False, "reason": "pass --raw-dir or --from-database"}
    specs = load_specs(settings.specs_dir)
    spec = find_spec(target, specs)
    platform = ensure_scope(session, seed_platform(session, specs), spec)
    rules = spec.get("import") or {}
    if not rules:
        return {"ok": False, "reason": "spec has no import block", "source": spec["source"]["key"]}
    source_id = platform.sources[spec["source"]["key"]]
    scope_key = spec["scope"]["key"]
    version_id = platform.versions[scope_key]
    run_id = _import_run(session, spec, source_id, scope_key, settings)
    ingest_id = _import_ingest(session, version_id, run_id)
    counts = {"records": 0, "gaps": 0, "linked": 0, "stored": 0, "skipped": 0}
    if from_database:
        _link_documents(session, spec, source_id, scope_key, counts, dry_run=dry_run)
    if raw_dir:
        _import_dir(session, spec, Path(raw_dir), source_id, scope_key, ingest_id, counts, dry_run=dry_run)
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


def _import_run(session: Session, spec: dict, source_id: UUID, scope_key: str, settings: Settings) -> UUID:
    request_id = create_request(
        session,
        target_ref=f"{spec['source']['key']}/{scope_key}",
        idempotency_key=f"import:{scope_key}",
        history_mode="full_history",
        requested_by=settings.operator,
    )
    return create_run(
        session,
        request_id=request_id,
        source_id=source_id,
        scope_key=scope_key,
        idempotency_key=f"import-run:{scope_key}",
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


def _gap(session, scope_key: str, url: str, reason: str, parent: int | None, pattern: str | None, dry_run: bool) -> None:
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


def _import_dir(session, spec, root: Path, source_id, scope_key, ingest_id, counts, *, dry_run: bool) -> None:
    rules = spec["import"]
    pattern = rules.get("parent_url_regex")
    records = rules.get("records") or {}
    if records.get("glob"):
        for path in sorted(root.glob(records["glob"])):
            if not path.is_file():
                continue
            _import_record_file(
                session, spec, root, path, source_id, scope_key, ingest_id, counts, dry_run=dry_run
            )
    attachments = rules.get("attachments") or {}
    manifest_name = attachments.get("manifest")
    if manifest_name:
        manifest_path = root / manifest_name
        if not manifest_path.exists() or manifest_path.stat().st_size == 0:
            counts["gaps"] += 1
            _gap(session, scope_key, f"file://{manifest_name}", "missing_capture", None, pattern, dry_run)
        else:
            _import_manifest(session, spec, root, manifest_path, source_id, scope_key, counts, dry_run=dry_run)
    if attachments.get("glob"):
        for path in sorted(root.glob(attachments["glob"])):
            if path.is_file():
                _import_attachment_file(
                    session, spec, root, path, source_id, scope_key, counts, dry_run=dry_run
                )


def _import_record_file(session, spec, root, path: Path, source_id, scope_key, ingest_id, counts, *, dry_run: bool) -> None:
    rules = spec["import"]
    records = rules["records"]
    relative = path.relative_to(root).as_posix()
    url = f"file://{relative}"
    body = path.read_bytes()
    if not body.strip():
        counts["gaps"] += 1
        _gap(session, scope_key, url, "empty_capture", None, rules.get("parent_url_regex"), dry_run)
        return
    tokens = _path_tokens(path.relative_to(root))
    try:
        rows = _rows_from_body(body, records)
    except (json.JSONDecodeError, UnicodeError, ValueError):
        counts["gaps"] += 1
        _gap(session, scope_key, url, "unreadable_capture", None, rules.get("parent_url_regex"), dry_run)
        return
    if not rows:
        counts["gaps"] += 1
        _gap(session, scope_key, url, "empty_capture", None, rules.get("parent_url_regex"), dry_run)
        return
    for index, row in enumerate(rows):
        values = {**tokens, **row}
        natural = _fill(records["natural_key"], values)
        if "{" in natural:
            counts["gaps"] += 1
            _gap(session, scope_key, f"{url}#{index}", "missing_natural_key", None, None, dry_run)
            continue
        if dry_run:
            counts["records"] += 1
            continue
        raw_text = json.dumps(row, sort_keys=True) if records.get("format") == "json" else body.decode("utf-8", "replace")
        sha = hashlib.sha256(raw_text.encode()).hexdigest()
        ensure_raw_object(session, sha, url, len(raw_text.encode()), "application/json")
        _record_id, created = insert_source_record_ex(
            session,
            source_id=source_id,
            ingest_run_id=ingest_id,
            raw_sha=sha,
            locator={"path": relative, "index": index},
            record_type=records.get("record_type") or "record",
            natural_key=natural,
            raw=raw_text,
        )
        counts["records" if created else "skipped"] += 1


def _rows_from_body(body: bytes, records: dict) -> list[dict]:
    if records.get("format") == "html":
        return [{"body": body.decode("utf-8", "replace")}]
    payload = json.loads(body.decode("utf-8"))
    if records.get("format") == "jsonl":
        return []
    key = records.get("list_key")
    if key and isinstance(payload, dict):
        rows = payload.get(key) or []
        return [row for row in rows if isinstance(row, dict)]
    if isinstance(payload, list):
        return [row for row in payload if isinstance(row, dict)]
    if isinstance(payload, dict):
        return [payload]
    return []


def _path_tokens(relative: Path) -> dict[str, str]:
    return {
        "stem": relative.stem,
        "parent_dir": relative.parent.name,
        "name": relative.name,
        "relative": relative.as_posix(),
    }


def _import_manifest(session, spec, root, path: Path, source_id, scope_key, counts, *, dry_run: bool) -> None:
    rules = spec["import"]["attachments"]
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        counts["gaps"] += 1
        _gap(session, scope_key, f"file://{path.name}", "unreadable_capture", None, None, dry_run)
        return
    rows = payload if isinstance(payload, list) else payload.get("attachments") or []
    for row in rows:
        if not isinstance(row, dict):
            continue
        url = str(row.get(rules.get("url_field") or "url") or "")
        file_path = row.get(rules.get("path_field") or "path")
        parent_value = row.get(rules.get("parent_field") or "parent")
        target = root / str(file_path) if file_path else None
        if not url or target is None or not target.is_file() or target.stat().st_size == 0:
            counts["gaps"] += 1
            _gap(
                session,
                scope_key,
                url or f"file://{file_path}",
                "empty_capture" if target is not None and target.is_file() else "missing_capture",
                _record_id_for(session, source_id, str(parent_value)) if parent_value else None,
                spec["import"].get("parent_url_regex"),
                dry_run,
            )
            continue
        _store_attachment(
            session,
            spec,
            source_id,
            scope_key,
            url,
            target.read_bytes(),
            target.name,
            str(parent_value) if parent_value else None,
            counts,
            dry_run=dry_run,
        )


def _import_attachment_file(session, spec, root, path: Path, source_id, scope_key, counts, *, dry_run: bool) -> None:
    relative = path.relative_to(root).as_posix()
    parent = _parent_from_path(spec, relative)
    url = f"file://{relative}"
    if path.stat().st_size == 0:
        counts["gaps"] += 1
        _gap(session, scope_key, url, "empty_capture", _record_id_for(session, source_id, parent), None, dry_run)
        return
    _store_attachment(
        session, spec, source_id, scope_key, url, path.read_bytes(), path.name, parent, counts, dry_run=dry_run
    )


def _parent_from_path(spec: dict, relative: str) -> str | None:
    rule = (spec.get("import") or {}).get("attachments", {}).get("parent_from_path")
    template = (spec.get("import") or {}).get("parent_natural_key")
    if not rule or not template:
        return None
    matched = re.search(rule, relative)
    if not matched:
        return None
    return _fill(template, matched.groupdict())


def _store_attachment(
    session, spec, source_id, scope_key, url, body: bytes, filename, parent_key, counts, *, dry_run: bool
) -> None:
    if dry_run:
        counts["stored"] += 1
        return
    parent_id = _record_id_for(session, source_id, parent_key)
    pattern = (spec.get("import") or {}).get("parent_url_regex")
    if parent_id is None and pattern:
        ref = filing_ref_from_url(url, pattern)
        template = (spec.get("import") or {}).get("parent_natural_key")
        if ref and template:
            parent_id = _record_id_for(session, source_id, _fill(template, {"ref": ref, "parent": ref}))
    existing = first(
        session,
        """
        SELECT document_version_id, raw_sha256
          FROM doc.document_version
         WHERE source_url = :url
         ORDER BY retrieved_at DESC
         LIMIT 1
        """,
        url=url,
    )
    if existing:
        bind_download(
            session,
            scope_key=scope_key,
            url=url,
            status="stored",
            method="get",
            sha256=existing["raw_sha256"],
            document_version_id=existing["document_version_id"],
            parent_record_id=parent_id,
            url_pattern=pattern,
        )
        counts["linked"] += 1
        return
    sha = hashlib.sha256(body).hexdigest()
    ensure_raw_object(session, sha, url, len(body), _media(filename))
    exec_(
        session,
        """
        INSERT INTO doc.document (source_id, source_document_ref, title, doc_kind)
        VALUES (:source, :ref, :title, 'attachment')
        ON CONFLICT (source_id, source_document_ref) DO NOTHING
        """,
        source=source_id,
        ref=url,
        title=filename,
    )
    document_id = scalar(
        session,
        "SELECT document_id FROM doc.document WHERE source_id = :source AND source_document_ref = :ref",
        source=source_id,
        ref=url,
    )
    exec_(
        session,
        """
        INSERT INTO doc.document_version (
            document_id, raw_sha256, source_url, media_type, retrieved_at
        ) VALUES (
            :doc, :sha, :url, :media, now()
        )
        ON CONFLICT (document_id, raw_sha256) DO NOTHING
        """,
        doc=document_id,
        sha=sha,
        url=url,
        media=_media(filename),
    )
    version_id = scalar(
        session,
        """
        SELECT document_version_id FROM doc.document_version
         WHERE document_id = :doc AND raw_sha256 = :sha
        """,
        doc=document_id,
        sha=sha,
    )
    bind_download(
        session,
        scope_key=scope_key,
        url=url,
        status="stored",
        method="get",
        sha256=sha,
        document_version_id=version_id,
        parent_record_id=parent_id,
        url_pattern=pattern,
    )
    counts["stored"] += 1


def _link_documents(session, spec, source_id, scope_key, counts, *, dry_run: bool) -> None:
    """Point harvest rows at document versions that are already stored. Do not add a version."""
    rows = all_(
        session,
        """
        SELECT DISTINCT ON (v.source_url)
               v.source_url, v.document_version_id, v.raw_sha256, d.source_document_ref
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
    pattern = (spec.get("import") or {}).get("parent_url_regex")
    template = (spec.get("import") or {}).get("parent_natural_key")
    for row in rows:
        if dry_run:
            counts["linked"] += 1
            continue
        parent_id = None
        ref = filing_ref_from_url(row["source_url"], pattern) if pattern else None
        if ref is None and template and row["source_document_ref"]:
            matched = re.match(r"(?P<ref>[^/]+)", str(row["source_document_ref"]))
            ref = matched.group("ref") if matched else None
        if ref and template:
            parent_id = _record_id_for(session, source_id, _fill(template, {"ref": ref, "parent": ref}))
        bind_download(
            session,
            scope_key=scope_key,
            url=row["source_url"],
            status="stored",
            method="get",
            sha256=row["raw_sha256"],
            document_version_id=row["document_version_id"],
            filing_ref=ref,
            parent_record_id=parent_id,
            url_pattern=pattern,
        )
        counts["linked"] += 1


def _record_id_for(session, source_id, natural_key: str | None) -> int | None:
    if not natural_key:
        return None
    row = first(
        session,
        """
        SELECT source_record_id FROM raw.source_record
         WHERE source_id = :source AND natural_key = :key
         ORDER BY source_record_id
         LIMIT 1
        """,
        source=source_id,
        key=natural_key,
    )
    return int(row["source_record_id"]) if row else None


def _media(filename: str) -> str:
    suffix = filename.lower().rsplit(".", 1)[-1] if "." in filename else ""
    return {
        "pdf": "application/pdf",
        "html": "text/html",
        "json": "application/json",
        "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    }.get(suffix, "application/octet-stream")
