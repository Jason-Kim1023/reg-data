"""Ingest for ULS, ECFS, and ICFS. Fixture files by default; live HTTP when configured."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy.orm import Session

from regintel.config import Settings, repo_root
from regintel.connectors.document_harvest import planned_browser_download_gap
from regintel.connectors.ecfs import (
    attachment_srcs,
    build_filings_request,
    document_host,
    is_fcc_issued,
    is_filer_upload,
    reconcile_docket_aggregations,
    require_filter_echo,
)
from regintel.connectors.parties import classify_party
from regintel.db import exec_, first, scalar
from regintel.extract.persist import store_pdf
from regintel.fetch.guard import (
    FetchPolicy,
    RecordedWidgetCall,
    check_request,
    load_recorded_widgets,
)
from regintel.fetch.secrets import ecfs_api_key
from regintel.fetch.store import ObjectStore
from regintel.ingest.canonical import (
    ECFS_FILING_KIND,
    add_identifier,
    ensure_entity,
    find_by_identifier,
    insert_provenance,
    insert_source_record_ex,
    link_relationship,
    normalize_name,
    record_by_natural_key,
    sha256_text,
    write_filing,
    write_party,
    write_proceeding,
)
from regintel.runtime.ingest_shared import (
    _finish_ingest,
    _ingest_run,
    _iso,
    _load_json,
    _store_bytes,
    log_fetch,
    write_coverage,
)
from regintel.runtime.platform import PlatformIds
from regintel.workflow.engine import audit

EPOCH = datetime(2026, 12, 5, tzinfo=UTC)


def _ecfs_url(docket: str, api_key: str, window: str, offset: int, limit: int, base_url: str) -> str:
    from urllib.parse import urlencode

    params = {
        "proceedings.name": docket,
        "sort": "date_disseminated,ASC",
        "api_key": api_key,
        "date_disseminated": window,
        "offset": str(offset),
        "limit": str(limit),
    }
    return base_url.rstrip("?") + "?" + urlencode(params)


def _filings_base(spec: dict) -> str:
    base = (spec.get("fetch") or {}).get("base_url") or spec["access"]["base_url"]
    path = ((spec.get("fetch") or {}).get("request") or {}).get("path") or "filings"
    return base.rstrip("/") + "/" + str(path).lstrip("/")


def _spec_for_docket(docket: str) -> dict:
    from regintel.connectors.spec_loader import find_spec

    return find_spec(f"ecfs.docket.{docket}")


def _redact_url(url: str) -> str:
    if "api_key=" not in url:
        return url
    return url.split("api_key=")[0] + "api_key=REDACTED"


def _ecfs_history_mode(settings: Settings) -> str:
    if settings.history_mode in {"sample", "full_history", "reachable_plus_gap_report"}:
        return settings.history_mode
    return "full_history"


def _cursor_dict(value) -> dict:
    if not value:
        return {}
    if isinstance(value, str):
        return json.loads(value)
    return dict(value)


def ingest_ecfs_live(
    session,
    settings,
    platform,
    spec,
    store,
    run_id,
    policy,
    transport,
    *,
    sleep=None,
    now=None,
    only_plan: bool = False,
    only_page: tuple[int, int] | None = None,
    record_planned_gap: bool = True,
) -> dict:
    """Page ECFS by frozen date windows. Each page is stored and committed on its own.

    A restart keeps the frozen end and the next offset. It does not re-split from
    the current time. A 400 'Failed to get filing' is a format bug and is not retried.
    """
    import time

    from regintel.connectors.ecfs_paging import (
        ECFS_PAGE_LIMIT,
        EcfsPageError,
        backoff_seconds,
        date_window_param,
        decode_ecfs_response,
        format_ecfs_instant,
        offsets_for_total,
        parse_ecfs_instant,
        parse_retry_after,
        split_windows,
    )
    from regintel.fetch.http import httpx_transport, payload_byte_count
    from regintel.workflow.engine import checkpoint_row, ensure_checkpoint, save_checkpoint
    from regintel.workflow.queue import release_host_slot, reserve_host_slot

    sleeper = sleep or time.sleep
    clock = now or (lambda: datetime.now(UTC))
    transport = transport or httpx_transport
    source_id = platform.sources[spec["source"]["key"]]
    version_id = platform.versions[spec["scope"]["key"]]
    ingest_id = _ingest_run(session, version_id, run_id)
    api_key = ecfs_api_key(settings)
    docket = spec["scope"]["key"].split(".")[-1]
    scope_key = spec["scope"]["key"]
    interval = spec["fetch"]["politeness"]["min_delay_ms"] / 1000.0
    from urllib.parse import urlparse

    base = _filings_base(spec)
    ecfs_host = urlparse(base).hostname or ""
    commit_every = max(1, int(settings.ecfs_commit_every))
    mode = _ecfs_history_mode(settings)
    checkpoint_id = ensure_checkpoint(
        session,
        run_id=run_id,
        source_id=source_id,
        scope_key=scope_key,
        mode=mode,
        sample_limit=None,
    )
    state = checkpoint_row(session, checkpoint_id)
    cursor = _cursor_dict(state.get("cursor"))
    records_done = int(state["records_done"] or 0)
    interval_ms = int(round(interval * 1000)) if interval > 0 else 0
    # A test sleeper may not move the database clock. Remember a deadline this
    # caller already waited so the retry proceeds, while other workers still
    # see next_allowed_at in the future.
    paid_until: dict[str, datetime | None] = {"t": None}

    def _await_slot() -> None:
        while True:
            wait_until = reserve_host_slot(session, ecfs_host, interval_ms)
            session.commit()
            if wait_until is None:
                return
            paid = paid_until["t"]
            if paid is not None and wait_until <= paid:
                return
            remaining = (wait_until - datetime.now(UTC)).total_seconds()
            if remaining > 0:
                sleeper(remaining)
            paid_until["t"] = wait_until

    def _release_slot(attempt: int, status: int, retry_after: float | None, *, audit_backoff: bool) -> None:
        base = interval if interval > 0 else 0.0
        seconds = max(base, backoff_seconds(attempt, retry_after, base=base))
        release_host_slot(
            session,
            ecfs_host,
            interval_ms,
            retry_after_s=seconds if audit_backoff else None,
        )
        session.commit()
        if audit_backoff:
            audit(
                session,
                "connector:ecfs",
                "fetch.backoff",
                _redact_url(url_for_audit["url"]),
                {
                    "seconds": seconds,
                    "status": status,
                    "attempt": attempt,
                    "retry_after": retry_after,
                },
            )

    url_for_audit = {"url": ""}

    def _get(url: str):
        last_error: EcfsPageError | None = None
        url_for_audit["url"] = url
        for attempt in range(4):
            _await_slot()
            check_request(policy, "GET", url)
            try:
                response = transport(url)
            except Exception:
                _release_slot(attempt, 0, None, audit_backoff=False)
                raise
            log_fetch(
                session,
                source_id=source_id,
                url=_redact_url(url),
                method="GET",
                fetch_mode="http",
                fetched_at=datetime.now(UTC),
                http_status=response.status,
                from_cache=False,
                byte_size=payload_byte_count(response.body, response.headers),
            )
            if response.status == 429:
                last_error = EcfsPageError("429", retryable=True)
                _release_slot(attempt, 429, parse_retry_after(response.headers), audit_backoff=True)
                continue
            try:
                decoded = decode_ecfs_response(response.status, response.headers, response.body)
            except EcfsPageError as exc:
                last_error = exc
                if exc.format_error or exc.parameter_error or not exc.retryable:
                    _release_slot(attempt, response.status, None, audit_backoff=False)
                    raise
                _release_slot(attempt, response.status, None, audit_backoff=True)
                continue
            _release_slot(attempt, response.status, None, audit_backoff=False)
            return decoded
        raise last_error or EcfsPageError("ECFS request failed", retryable=True)

    def total_of(t0, t1) -> int:
        url = _ecfs_url(docket, api_key, date_window_param(t0, t1), 0, 1, base)
        return _get(url).total

    if cursor.get("phase") == "done" and cursor.get("windows"):
        return {
            "filings": records_done,
            "windows": len(cursor["windows"]),
            "live": True,
            "resumed": "checkpoint_done",
            "frozen_end": cursor.get("frozen_end"),
            "delta": bool(cursor.get("delta")),
            "attachment_urls": list(cursor.get("attachment_urls") or []),
        }

    if not cursor.get("frozen_end"):
        previous = first(
            session,
            """
            SELECT cursor FROM workflow.backfill_checkpoint
             WHERE source_id = :source AND scope_key = :scope AND status = 'completed'
               AND run_id <> :run
             ORDER BY updated_at DESC
             LIMIT 1
            """,
            source=source_id,
            scope=scope_key,
            run=run_id,
        )
        start = datetime(2023, 9, 1, tzinfo=UTC)
        prev_cursor = _cursor_dict(previous["cursor"]) if previous else {}
        if prev_cursor.get("frozen_end"):
            start = parse_ecfs_instant(prev_cursor["frozen_end"])
        frozen = clock()
        if frozen.tzinfo is None:
            frozen = frozen.replace(tzinfo=UTC)
        if frozen <= start:
            frozen = start + timedelta(seconds=1)
        cursor = {
            "start": format_ecfs_instant(start),
            "frozen_end": format_ecfs_instant(frozen),
            "windows": [],
            "window_index": 0,
            "phase": "plan",
            "delta": bool(prev_cursor.get("frozen_end")),
        }
        save_checkpoint(
            session,
            checkpoint_id,
            cursor=cursor,
            records_done=records_done,
            status="running",
            last_natural_key=None,
        )
        session.commit()

    start = parse_ecfs_instant(cursor["start"])
    frozen_end = parse_ecfs_instant(cursor["frozen_end"])
    if not cursor.get("windows"):
        planned = split_windows(start, frozen_end, total_of)
        cursor["windows"] = [
            {
                "start": format_ecfs_instant(t0),
                "end": format_ecfs_instant(t1),
                "total": total,
                "next_offset": 0,
            }
            for t0, t1, total in planned
        ]
        cursor["phase"] = "fetch"
        cursor["window_index"] = 0
        save_checkpoint(
            session,
            checkpoint_id,
            cursor=cursor,
            records_done=records_done,
            status="running",
            last_natural_key=None,
        )
        session.commit()

    if only_plan:
        return {
            "windows": cursor["windows"],
            "frozen_end": cursor.get("frozen_end"),
            "live": True,
            "planned": True,
        }

    gaps: list[dict] = []
    filer_gaps: list[dict] = []
    proceedings: dict[str, UUID] = {}
    windows = cursor["windows"]
    window_index = int(cursor.get("window_index") or 0)
    pending = 0
    for index in range(window_index, len(windows)):
        if only_page is not None and index != only_page[0]:
            continue
        window = windows[index]
        total = int(window["total"])
        if total > 10_000:
            gaps.append(
                {
                    "what": f"ECFS window {window['start']}..{window['end']} still over the 10000 cap",
                    "why": "date window could not be split under the API cap",
                    "host": ecfs_host,
                }
            )
            cursor["window_index"] = index + 1
            continue
        offsets = [
            item
            for item in offsets_for_total(total, limit=ECFS_PAGE_LIMIT)
            if item >= int(window.get("next_offset") or 0)
        ]
        for offset in offsets:
            if only_page is not None and offset != only_page[1]:
                continue
            url = _ecfs_url(
                docket,
                api_key,
                date_window_param(parse_ecfs_instant(window["start"]), parse_ecfs_instant(window["end"])),
                offset,
                ECFS_PAGE_LIMIT,
                base,
            )
            try:
                page = _get(url)
            except EcfsPageError as exc:
                if exc.parameter_error:
                    gaps.append(
                        {
                            "what": f"ECFS parameter error at offset {offset}",
                            "why": str(exc),
                            "host": ecfs_host,
                            "http_status": 200,
                        }
                    )
                    break
                if exc.format_error:
                    gaps.append(
                        {
                            "what": f"ECFS date window rejected at offset {offset}",
                            "why": str(exc),
                            "host": ecfs_host,
                            "http_status": 400,
                        }
                    )
                    save_checkpoint(
                        session,
                        checkpoint_id,
                        cursor=cursor,
                        records_done=records_done,
                        status="failed",
                        last_natural_key=f"{window['start']}:{offset}",
                    )
                    session.commit()
                raise
            require_filter_echo(page.filings, {"proceedings.name": docket})
            raw = json.dumps({"filing": page.filings}).encode()
            raw_sha = _store_bytes(session, store, raw, "application/json")
            # Stay on this page offset until every filing in it is stored, so a
            # mid-page commit resumes by re-reading the page and skipping rows.
            window["next_offset"] = offset
            page_urls = []
            for filing_index, filing in enumerate(page.filings):
                for src in attachment_srcs(filing):
                    if src not in page_urls:
                        page_urls.append(src)
                created = _one_filing(
                    session,
                    platform,
                    filing,
                    raw_sha,
                    ingest_id,
                    proceedings,
                    filer_gaps,
                    filing_index,
                    spec=spec,
                )
                if only_page:
                    if created:
                        records_done += 1
                        pending += 1
                else:
                    records_done += 1
                    pending += 1
                if pending >= commit_every:
                    cursor["window_index"] = index
                    cursor["windows"] = windows
                    save_checkpoint(
                        session,
                        checkpoint_id,
                        cursor=cursor,
                        records_done=records_done,
                        status="running",
                        last_natural_key=f"{window['start']}:{offset}:{filing_index}",
                    )
                    session.commit()
                    pending = 0
            _remember_urls(cursor, page_urls)
            stored_parents = dict(cursor.get("attachment_parents") or {})
            for filing in page.filings:
                parent = filing.get("_source_record_id")
                if not parent:
                    continue
                for src in attachment_srcs(filing):
                    stored_parents[src] = parent
            if stored_parents:
                cursor["attachment_parents"] = stored_parents
            window["next_offset"] = offset + ECFS_PAGE_LIMIT
            cursor["window_index"] = index
            cursor["windows"] = windows
            save_checkpoint(
                session,
                checkpoint_id,
                cursor=cursor,
                records_done=records_done,
                status="running",
                last_natural_key=f"{window['start']}:{offset}",
            )
            session.commit()
            pending = 0
            if only_page is not None:
                return {
                    "page": True,
                    "filings": records_done,
                    "attachment_urls": list(cursor.get("attachment_urls") or []),
                    "attachment_parents": dict(cursor.get("attachment_parents") or {}),
                    "live": True,
                }
        cursor["window_index"] = index + 1
        save_checkpoint(
            session,
            checkpoint_id,
            cursor=cursor,
            records_done=records_done,
            status="running",
            last_natural_key=window["end"],
        )
        session.commit()

    if only_page is not None:
        return {
            "page": True,
            "filings": records_done,
            "attachment_urls": list(cursor.get("attachment_urls") or []),
            "attachment_parents": dict(cursor.get("attachment_parents") or {}),
            "live": True,
            "skipped": True,
        }

    if record_planned_gap and filer_gaps:
        gaps.append(planned_browser_download_gap([gap["url"] for gap in filer_gaps]))
    reported = sum(int(window.get("total") or 0) for window in (cursor.get("windows") or []))
    cursor["source_reported"] = reported
    cursor["phase"] = "done"
    save_checkpoint(
        session,
        checkpoint_id,
        cursor=cursor,
        records_done=records_done,
        status="completed",
        last_natural_key=cursor.get("frozen_end"),
    )
    _finish_ingest(
        session,
        ingest_id,
        {"filings": records_done, "windows": len(windows), "live": True, "frozen_end": cursor["frozen_end"]},
    )
    write_coverage(
        session,
        run_id=run_id,
        source_id=source_id,
        scope_key=scope_key,
        history_mode=mode,
        summary={
            "filings_loaded": records_done,
            "records_loaded": records_done,
            "records_reported": reported,
            "windows": len(windows),
            "frozen_end": cursor["frozen_end"],
        },
        gaps=gaps,
    )
    _stamp_reported(session, run_id, reported)
    session.commit()
    return {
        "filings": records_done,
        "windows": len(windows),
        "live": True,
        "frozen_end": cursor["frozen_end"],
        "delta": bool(cursor.get("delta")),
        "attachment_urls": list(cursor.get("attachment_urls") or []),
        "attachment_parents": dict(cursor.get("attachment_parents") or {}),
    }


def ingest_ecfs(
    session: Session,
    settings: Settings,
    platform: PlatformIds,
    spec: dict,
    store: ObjectStore,
    run_id: UUID,
    policy: FetchPolicy,
    transport=None,
    *,
    record_planned_gap: bool = True,
) -> dict:
    if settings.live_http:
        return ingest_ecfs_live(
            session,
            settings,
            platform,
            spec,
            store,
            run_id,
            policy,
            transport,
            record_planned_gap=record_planned_gap,
        )
    source_id = platform.sources[spec["source"]["key"]]
    version_id = platform.versions[spec["scope"]["key"]]
    ingest_id = _ingest_run(session, version_id, run_id)
    key = ecfs_api_key(settings)
    docket = spec["_params"]["docket"]
    fixtures = spec.get("fixtures") or {}
    base = _filings_base(spec)
    method, url = build_filings_request(
        docket=docket, offset=0, limit=25, api_key=key, extra={"express_comment": "0"}, base_url=base
    )
    check_request(policy, method, url)
    page_path = settings.fixtures_dir / fixtures["page"]
    payload = _load_json(page_path)
    require_filter_echo(payload["filing"], {"proceedings.name": docket, "express_comment": "0"})
    recon = reconcile_docket_aggregations(payload, docket)
    if not recon["ok"]:
        raise RuntimeError(f"ECFS aggregation reconcile failed: {recon}")
    raw = page_path.read_bytes()
    raw_sha = _store_bytes(session, store, raw, "application/json")
    log_fetch(
        session,
        source_id=source_id,
        url=url.split("api_key=")[0] + "api_key=REDACTED",
        method="GET",
        fetch_mode="http",
        fetched_at=datetime.now(UTC),
        sha=raw_sha,
    )
    proc_path = settings.fixtures_dir / fixtures["proceedings"]
    proc_payload = _load_json(proc_path) if proc_path.exists() else {}
    proceedings: dict[str, UUID] = {}
    for proc in proc_payload.get("proceeding") or []:
        proceedings[str(proc["name"])] = _proceeding(session, platform, proc, raw_sha, ingest_id, spec=spec)
    filer_gaps: list[dict] = []
    filing_count = 0
    for index, filing in enumerate(payload["filing"]):
        _one_filing(session, platform, filing, raw_sha, ingest_id, proceedings, filer_gaps, index, spec=spec)
        filing_count += 1
    for extra in fixtures.get("supplemental") or []:
        when = {str(key): str(value) for key, value in (extra.get("when") or {}).items()}
        if any(spec.get("_params", {}).get(key) != value for key, value in when.items()):
            continue
        extra_path = (repo_root() if extra.get("root") == "repo" else settings.fixtures_dir) / extra["path"]
        if not extra_path.exists():
            continue
        named = set(extra.get("party_names") or [])
        for filing in (_load_json(extra_path).get("filing") or []):
            if named:
                filers = [f.get("name") for f in filing.get("filers") or [] if isinstance(f, dict)]
                if not any(name in named for name in filers):
                    continue
            _one_filing(
                session,
                platform,
                filing,
                raw_sha,
                ingest_id,
                proceedings,
                filer_gaps,
                0,
                parties_only_names=named or None,
                spec=spec,
            )
            if not named:
                filing_count += 1
    reported = recon["expected"]
    _finish_ingest(
        session,
        ingest_id,
        {"filings": filing_count, "reported_nonexpress": reported, "reconcile": recon},
    )
    urls = [gap["url"] for gap in filer_gaps]
    gaps = [planned_browser_download_gap(urls)] if record_planned_gap and urls else []
    write_coverage(
        session,
        run_id=run_id,
        source_id=source_id,
        scope_key=spec["scope"]["key"],
        history_mode="sample",
        summary={
            "filings_loaded": filing_count,
            "records_loaded": filing_count,
            "records_reported": reported,
            "aggregation_nonexpress": reported,
        },
        gaps=gaps,
    )
    _stamp_reported(session, run_id, reported)
    return {
        "filings": filing_count,
        "filer_upload_urls": len(filer_gaps),
        "attachment_urls": urls,
        "attachment_parents": {
            gap["url"]: gap["parent_record_id"] for gap in filer_gaps if gap.get("parent_record_id")
        },
        "reported": reported,
        "reconcile": recon,
    }


def _stamp_reported(session, run_id, reported) -> None:
    """Keep the API total on the run so a later coverage query can see it."""
    if reported is None:
        return
    exec_(
        session,
        """
        UPDATE workflow.workflow_run
           SET context = COALESCE(context, '{}'::jsonb) || CAST(:extra AS jsonb)
         WHERE run_id = :run
        """,
        extra=json.dumps({"source_reported": int(reported)}),
        run=run_id,
    )


def _proceeding(session, platform, proc: dict, raw_sha: str, ingest_id: UUID, spec: dict | None = None) -> UUID:
    spec = spec or _spec_for_docket(str(proc["name"]))
    source_id = platform.sources[spec["source"]["key"]]
    name = str(proc["name"])
    record_id, created = insert_source_record_ex(
        session,
        source_id=source_id,
        ingest_run_id=ingest_id,
        raw_sha=raw_sha,
        locator={"json_pointer": f"/proceeding/{name}"},
        record_type="proceeding",
        natural_key=f"docket:{name}",
        raw=json.dumps({"name": name}),
    )
    if not created:
        existing = find_by_identifier(session, "fcc.docket", name)
        if existing is not None:
            return existing
    prov = insert_provenance(
        session,
        source_id=source_id,
        source_record_id=record_id,
        method="template_rest",
        source_identifier=f"docket:{name}",
        integration_version_id=platform.versions[spec["scope"]["key"]],
    )
    entity = find_by_identifier(session, "fcc.docket", name)
    if entity is None:
        entity = ensure_entity(session, "Proceeding", authority_id=platform.authority_id)
    opened = _iso(proc.get("date_proceeding_created") or proc.get("created_date"))
    valid_from = opened or datetime(1970, 1, 1, tzinfo=UTC)
    add_identifier(session, entity, "fcc.docket", name, prov, valid_from)
    if proc.get("id_proceeding"):
        add_identifier(
            session, entity, "fcc.ecfs_proceeding_id", str(proc["id_proceeding"]), prov, valid_from
        )
    write_proceeding(
        session,
        entity_id=entity,
        title=proc.get("description") or name,
        provenance_id=prov,
        valid_from=valid_from,
        opened_at=opened,
        status="open" if not proc.get("date_closed") else "closed",
        ext={
            "docket_name": name,
            "id_proceeding": int(proc["id_proceeding"]),
            "bureau_code": (proc.get("bureau") or {}).get("code")
            if isinstance(proc.get("bureau"), dict)
            else proc.get("bureau_code"),
            "flag": proc.get("flag_rulemaking_or_docket"),
        }
        if proc.get("id_proceeding")
        else None,
    )
    return entity


def _has_provenance(session, record_id: int) -> bool:
    row = first(
        session,
        "SELECT 1 AS ok FROM evidence.provenance WHERE source_record_id = :id LIMIT 1",
        id=record_id,
    )
    return row is not None


def map_ecfs_filing(session, *, platform, spec, ingest_id, parsed, raw, store=None) -> dict:
    """Map one filing dict from an import file. One natural key, one source row."""
    if not isinstance(parsed, dict) or not parsed.get("id_submission"):
        return {"record_id": None, "mapped": False, "skipped": False, "gap": "no_record_key"}
    docket = str((spec.get("_params") or {}).get("docket") or "")
    names = [
        str(proc.get("name"))
        for proc in (parsed.get("proceedings") or [])
        if isinstance(proc, dict) and proc.get("name")
    ]
    if docket and names and docket not in names:
        return {"record_id": None, "mapped": False, "skipped": True, "gap": None}
    sid = str(parsed["id_submission"])
    source_id = platform.sources[spec["source"]["key"]]
    existing = record_by_natural_key(session, source_id, f"ecfs:{sid}")
    if existing is not None and int(existing["mapped"]):
        return {
            "record_id": int(existing["source_record_id"]),
            "mapped": False,
            "skipped": True,
            "gap": None,
        }
    body = raw if isinstance(raw, (bytes, bytearray)) else json.dumps(parsed).encode()
    raw_sha = _store_bytes(session, store, body, "application/json") if store is not None else sha256_text(sid)
    override = int(existing["source_record_id"]) if existing is not None else None
    if override is not None and store is not None:
        exec_(
            session,
            "UPDATE raw.source_record SET raw_sha256 = :sha WHERE source_record_id = :id",
            sha=raw_sha,
            id=override,
        )
    wrote = _one_filing(
        session,
        platform,
        parsed,
        raw_sha,
        ingest_id,
        {},
        [],
        0,
        spec=spec,
        record_id_override=override,
    )
    record_id = parsed.get("_source_record_id")
    if not wrote:
        return {"record_id": record_id, "mapped": False, "skipped": True, "gap": None}
    return {"record_id": record_id, "mapped": True, "skipped": False, "gap": None}


def _one_filing(
    session,
    platform,
    filing: dict,
    raw_sha: str,
    ingest_id: UUID,
    proceedings: dict[str, UUID],
    filer_gaps: list[dict],
    index: int,
    parties_only_names: set[str] | None = None,
    spec: dict | None = None,
    record_id_override: int | None = None,
) -> bool:
    if spec is None:
        names = []
        for proc in filing.get("proceedings") or []:
            if isinstance(proc, dict) and proc.get("name"):
                names.append(str(proc["name"]))
        spec = _spec_for_docket(names[0] if names else "")
    source_id = platform.sources[spec["source"]["key"]]
    sid = str(filing["id_submission"])
    if record_id_override is not None:
        record_id, created = record_id_override, False
    else:
        record_id, created = insert_source_record_ex(
            session,
            source_id=source_id,
            ingest_run_id=ingest_id,
            raw_sha=raw_sha,
            locator={"json_pointer": f"/filing/{index}", "id_submission": sid},
            record_type="filing",
            natural_key=f"ecfs:{sid}",
            raw=sid,
        )
    filing["_source_record_id"] = record_id
    if not created and parties_only_names is None and _has_provenance(session, record_id):
        return False
    prov = insert_provenance(
        session,
        source_id=source_id,
        source_record_id=record_id,
        method="template_rest",
        source_identifier=f"ecfs:{sid}",
        integration_version_id=platform.versions[spec["scope"]["key"]],
    )
    short = ((filing.get("submissiontype") or {}).get("short")) or "OTHER"
    disseminated = _iso(filing.get("date_disseminated"))
    received = _iso(filing.get("date_received"))
    valid_from = disseminated or received or datetime(1970, 1, 1, tzinfo=UTC)
    entity = find_by_identifier(session, "fcc.ecfs_submission", sid)
    if entity is None:
        entity = ensure_entity(session, "Filing", authority_id=platform.authority_id)
        add_identifier(session, entity, "fcc.ecfs_submission", sid, prov, valid_from)
    names = [f.get("name") for f in filing.get("filers") or [] if isinstance(f, dict) and f.get("name")]
    if parties_only_names is not None:
        names = [n for n in names if n in parties_only_names]
    express = int(filing.get("express_comment") or 0) == 1
    write_filing(
        session,
        entity_id=entity,
        filing_kind=ECFS_FILING_KIND.get(short, "other"),
        provenance_id=prov,
        valid_from=valid_from,
        received_at=received,
        disseminated_at=disseminated,
        status="disseminated",
        is_mass_duplicate=express,
        ecfs={
            "id_submission": sid,
            "submission_type": short,
            "express_comment": express,
            "filer_names": names,
        },
    )
    for proc in filing.get("proceedings") or []:
        if not isinstance(proc, dict) or not proc.get("name"):
            continue
        name = str(proc["name"])
        if name not in proceedings and proc.get("id_proceeding"):
            proceedings[name] = _proceeding(session, platform, proc, raw_sha, ingest_id, spec=spec)
        if name in proceedings:
            link_relationship(
                session,
                rel_type="filed_in",
                from_id=entity,
                to_id=proceedings[name],
                provenance_id=prov,
                valid_from=valid_from,
            )
    for name in names:
        party = _ecfs_party(session, platform, name, prov, valid_from)
        link_relationship(
            session,
            rel_type="filed_by",
            from_id=party,
            to_id=entity,
            provenance_id=prov,
            valid_from=valid_from,
        )
    for doc in filing.get("documents") or []:
        src = doc.get("src") or ""
        if is_filer_upload(src):
            filer_gaps.append({"url": src, "stance": "browser_download", "parent_record_id": record_id})
            continue
        if src and not is_fcc_issued(src):
            filer_gaps.append({"url": src, "stance": "out_of_host", "parent_record_id": record_id})
    return True


def _remember_urls(cursor: dict, urls: list[str]) -> None:
    known = list(cursor.get("attachment_urls") or [])
    for url in urls:
        if url not in known:
            known.append(url)
    if known:
        cursor["attachment_urls"] = known


def _ecfs_party(session, platform, name: str, prov: UUID, valid_from: datetime) -> UUID:
    norm = normalize_name(name)
    kind, is_pii = classify_party(name)
    entity = find_by_identifier(session, "fcc.ecfs_filer_name", norm)
    if entity is None:
        entity = ensure_entity(session, "Party", authority_id=platform.authority_id)
        add_identifier(session, entity, "fcc.ecfs_filer_name", norm, prov, valid_from)
    write_party(
        session,
        entity_id=entity,
        party_kind=kind,
        display_name=name,
        normalized_name=norm,
        provenance_id=prov,
        valid_from=valid_from,
        is_pii=is_pii,
        attrs={"source": "fcc.ecfs", "party_kind": kind},
    )
    return entity


def harvest_official_pdfs(
    session, settings: Settings, platform: PlatformIds, spec: dict, store: ObjectStore
) -> list[str]:
    """FCC-issued docs.fcc.gov PDFs from fixtures.

    Filer-upload URLs are left for the planned browser_download harvest. This
    fixture path does not open them and does not treat that as the policy.
    """
    source_id = platform.sources[spec["source"]["key"]]
    stored: list[str] = []
    documents = (spec.get("fixtures") or {}).get("documents") or "ecfs/documents.meta.tsv"
    meta = (settings.fixtures_dir / documents).read_text(encoding="utf-8")
    for line in meta.splitlines():
        if not line.strip():
            continue
        filename, url, _when = line.split("\t")
        if is_filer_upload(url):
            continue
        if document_host(url) != "docs.fcc.gov":
            continue
        store_pdf(
            session,
            store,
            source_id=source_id,
            path=settings.fixtures_dir / "ecfs" / filename,
            source_url=url,
            title=filename,
            doc_kind="order",
        )
        stored.append(filename)
    return stored


def ingest_els_name_mentions(session: Session, settings: Settings, platform: PlatformIds) -> int:
    """Read the saved ELS RSS locally. This is not a connector fetch and is not onboard(fcc.els)."""
    from regintel.connectors.spec_loader import find_spec

    spec = find_spec("fcc.els")
    fixtures = spec.get("fixtures") or {}
    text = (settings.fixtures_dir / fixtures.get("rss", "els/rss_NewGrants.webfetch.txt")).read_text(
        encoding="utf-8", errors="replace"
    )
    names = re.findall(r"to (.+?), experiment type:", text)
    needles = [item.lower() for item in fixtures.get("name_substrings") or []]
    source_id = platform.sources[spec["source"]["key"]]
    count = 0
    for name in names:
        lowered = name.lower()
        if needles and not any(needle in lowered for needle in needles):
            continue
        prov = insert_provenance(
            session,
            source_id=source_id,
            source_record_id=None,
            method="human",
            source_identifier=f"els-rss:{name}",
        )
        norm = normalize_name(name)
        entity = find_by_identifier(session, "fcc.els_applicant_name", norm)
        if entity is None:
            entity = ensure_entity(session, "Party", authority_id=platform.authority_id)
            add_identifier(
                session, entity, "fcc.els_applicant_name", norm, prov, datetime(2026, 12, 4, tzinfo=UTC)
            )
        write_party(
            session,
            entity_id=entity,
            party_kind="organization",
            display_name=name,
            normalized_name=norm,
            provenance_id=prov,
            valid_from=datetime(2026, 12, 4, tzinfo=UTC),
            attrs={"source": "fcc.els", "frn": None, "note": "saved RSS mention, no FRN, not a live fetch"},
        )
        count += 1
    return count


def ecfs_fetch_policy(spec: dict) -> FetchPolicy:
    # A scripted 403 on www.fcc.gov/ecfs/document is the first rung of
    # browser_download. It does not mark the whole host egress-blocked.
    return FetchPolicy(
        source_key="fcc.ecfs",
        allowed_methods=tuple(spec["access"]["allowed_methods"]),
        egress_allowlist=tuple(spec["access"]["egress_allowlist"]),
        robots=spec["access"].get("robots") or "unknown",
        override_approved=False,
        max_requests_per_min=int(spec["fetch"]["politeness"]["max_requests_per_min"]),
        min_delay_ms=int(spec["fetch"]["politeness"]["min_delay_ms"]),
        blocked_hosts={},
    )


def recorded_from_fixture(settings: Settings) -> tuple[RecordedWidgetCall, ...]:
    path = settings.fixtures_dir / "icfs" / "sat_loa_summary_network.json"
    if not path.exists():
        return ()
    return load_recorded_widgets(_load_json(path))


def fetch_count(session: Session, source_id: UUID) -> int:
    return int(scalar(session, "SELECT count(*) FROM raw.fetch WHERE source_id = :id", id=source_id))


def sha256_of(text: str) -> str:
    return sha256_text(text)


