"""Always-on onboarding worker.

`regintel worker` claims workflow.job rows and runs one source onboard to a
single completion record: full-history records, attachment harvest, native
then OCR then a vision gate, a coverage report, and `workflow.completion`.
A human gate parks that job. Every other job keeps going.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from uuid import UUID

from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.orm import Session

from regintel.agents.notify import deliver_notice
from regintel.agents.runtime import AgentTask, runtime_for
from regintel.config import Settings, load_settings
from regintel.connectors.document_fetch import harvest_one
from regintel.connectors.document_harvest import observation_egress, observation_note, vm_needs_allowlist
from regintel.connectors.ecfs_paging import ECFS_PAGE_LIMIT, offsets_for_total
from regintel.connectors.spec_loader import find_spec, is_parked, load_specs
from regintel.db import all_, exec_, first, scalar, session_scope, settings_engine
from regintel.extract.ocr import ocr_pdf
from regintel.extract.pdf import ChunkDraft, Extraction, PageText
from regintel.extract.persist import supersede_text
from regintel.fetch.guard import host_of
from regintel.fetch.http import httpx_transport
from regintel.fetch.ledger import bind_download, plan_item, sha256_bytes
from regintel.fetch.store import store_for
from regintel.policy.loader import load_policy
from regintel.runtime.pipelines import (
    ecfs_fetch_policy,
    icfs_fetch_policy,
    ingest_ecfs,
    ingest_ecfs_live,
    ingest_icfs,
    recorded_from_fixture,
    write_coverage,
)
from regintel.runtime.platform import seed_platform
from regintel.workflow.engine import (
    audit,
    create_request,
    create_run,
    enqueue_step,
    ensure_checkpoint,
    finish_step,
    save_checkpoint,
    set_run,
)
from regintel.workflow.gates import evaluate_gate
from regintel.workflow.queue import (
    beat_until,
    claim_next,
    merge_payload,
    park_job,
    reclaim_expired,
    release_host_slot,
    release_job,
    reserve_host_slot,
    retry_job,
)


@dataclass
class Outcome:
    kind: str
    reason: str = ""
    policy_key: str = ""
    delay_s: float | None = None
    when: datetime | None = None
    detail: dict[str, Any] = field(default_factory=dict)


def _json(value: Any) -> dict:
    if value is None:
        return {}
    if isinstance(value, str):
        return json.loads(value)
    return dict(value)


def _extraction_from_markdown(text: str) -> Extraction:
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return Extraction(
        markdown=text,
        markdown_sha256=digest,
        char_count=len(text),
        native_char_count=len(text),
        page_count=1,
        pages=[PageText(page=1, text=text, char_count=len(text), x0=0, y0=0, x1=612, y1=792)],
        chunks=[
            ChunkDraft(
                ordinal=0,
                page_start=1,
                page_end=1,
                char_start=0,
                char_end=len(text),
                markdown=text,
                locators=[(1, 0.0, 0.0, 612.0, 792.0)],
            )
        ],
        quality_score=0.5,
        method="vision",
    )


def browser_attempt_result(notes: list[dict]) -> str:
    """One document is `ok`, `blocked`, or `none`.

    Headless and headed notes on the same document count once. A 2xx from
    either attempt is a success.
    """
    blocked = False
    for note in notes:
        if str(note.get("mode")) != "browser":
            continue
        status = int(note.get("status") or 0)
        if 200 <= status < 300:
            return "ok"
        if status in (401, 403):
            blocked = True
    return "blocked" if blocked else "none"


def browser_403_gap_reason(host: str, streak: int) -> str:
    return (
        f"browser returned HTTP 403 for {host} {streak} times in a row in this run; "
        "remaining documents on that host are coverage gaps"
    )


def _document_ref(url: str) -> str:
    parts = [part for part in urlparse(url).path.split("/") if part]
    if len(parts) >= 2:
        return "/".join(parts[-2:])
    return "/".join(parts) or url


class Worker:
    def __init__(
        self,
        settings: Settings | None = None,
        worker_id: str | None = None,
        *,
        transport=None,
        document_get=None,
        browser=None,
        ocr=None,
        notify=None,
        agent=None,
        lease_s: int | None = None,
        poll_s: float = 2.0,
    ) -> None:
        self.settings = settings or load_settings()
        self.worker_id = worker_id or f"worker-{os.getpid()}"
        self.transport = transport or httpx_transport
        self.document_get = document_get or httpx_transport
        self.browser = browser or self._playwright
        self.discover_browser = None
        self.discover_host_delay_s = 2.0
        self.ocr = ocr_pdf if ocr is None else ocr
        self.notify = notify
        self.agent = agent or runtime_for(self.settings)
        self.lease_s = lease_s if lease_s is not None else self.settings.worker_lease_s
        self.poll_s = poll_s
        self.engine = settings_engine(self.settings)

    def _playwright(self, url: str):
        from regintel.fetch.browser import download_attempts

        return download_attempts(url, self.settings.browser_mode)

    def _discover_browser(self, url: str):
        """Headless page, then headed under Xvfb. Not a desktop browser."""
        from regintel.fetch.browser import page_attempts
        from regintel.fetch.http import FetchResponse
        from regintel.fetch.sample import media_type_of

        status, body, notes = page_attempts(url)
        media = media_type_of({}, body)
        rung = str(notes[-1]["mode"]) if notes else None
        return FetchResponse(
            status=int(status),
            headers={"content-type": media},
            body=body,
            url=url,
            rung=rung,
            ladder=tuple(notes),
        )

    def _close_dead_discover(self, session: Session, job: dict, error: str) -> None:
        """A discover job that will not be retried closes the run and records a gap."""
        if str(job.get("step_name")) != "discover":
            return
        run = first(
            session,
            """
            SELECT workflow_type, source_id, scope_key, status
              FROM workflow.workflow_run WHERE run_id = :id
            """,
            id=job["run_id"],
        )
        if run is None or run["workflow_type"] != "discover":
            return
        if run["status"] in {"completed", "waiting", "failed"}:
            return
        set_run(session, job["run_id"], state="FAILED", status="failed")
        if run["source_id"] is None:
            return
        write_coverage(
            session,
            run_id=job["run_id"],
            source_id=run["source_id"],
            scope_key=str(run["scope_key"] or job["run_id"]),
            history_mode="reachable_plus_gap_report",
            summary={"gaps": 1, "job_failed": True},
            gaps=[{"what": str(run["scope_key"] or ""), "why": "job_failed", "note": error[:500]}],
        )

    def run(self, *, once: bool = False) -> str:
        """Claim until stopped. A dropped database connection does not exit.

        The box sleeps and wakes with dead sockets. The pool pings on checkout,
        and a failed loop waits and tries again. A dead process leaves its
        lease to expire; the next `regintel worker --ensure` reclaims the job.
        """
        last = "idle"
        while True:
            try:
                with session_scope(self.engine) as session:
                    last = self.run_once(session)
            except (OperationalError, InterfaceError):
                self.engine.dispose()
                time.sleep(self.poll_s)
                if once:
                    return "db_unavailable"
                continue
            if once or last == "idle":
                if once:
                    return last
                if last == "idle":
                    time.sleep(self.poll_s)
            if once:
                return last

    def run_until_idle(self, session: Session, *, limit: int = 100) -> int:
        """Drain ready jobs. Used by tests that share one session."""
        done = 0
        for _ in range(limit):
            kind = self.run_once(session)
            if kind == "idle":
                return done
            done += 1
        return done

    def run_once(self, session: Session) -> str:
        reclaim_expired(session)
        job = claim_next(session, self.worker_id, self.lease_s)
        session.commit()
        if job is None:
            return "idle"
        stop = threading.Event()
        beater = threading.Thread(
            target=beat_until,
            args=(self.engine, int(job["job_id"]), self.worker_id, self.lease_s, stop),
            daemon=True,
        )
        beater.start()
        try:
            outcome = self.dispatch(session, job)
        except Exception as exc:
            session.rollback()
            delay = min(300.0, max(self.settings.worker_retry_s, 0.0) * (2 ** max(int(job["attempts"]) - 1, 0)))
            message = f"{type(exc).__name__}: {exc}"
            state = retry_job(session, int(job["job_id"]), message, delay)
            if state == "dead":
                self._close_dead_discover(session, job, message)
            session.commit()
            return state
        finally:
            stop.set()
            beater.join(timeout=1)
        self._apply(session, job, outcome)
        session.commit()
        return outcome.kind

    def dispatch(self, session: Session, job: dict) -> Outcome:
        """Route a step name to the one handler that owns it."""
        name = str(job["step_name"])
        exact = {
            "onboard": self.handle_onboard,
            "records": self.handle_records,
            "settle": self.handle_settle,
            "complete": self.handle_complete,
            "gate:schema_change": self.handle_schema_gate,
            "gate:fcc_access_request": self.handle_fcc_access_request,
            "discover": self.handle_discover,
        }
        prefixes = (
            ("page:", self.handle_page),
            ("document:", self.handle_document),
        )
        handler = exact.get(name)
        if handler is None:
            handler = next((method for prefix, method in prefixes if name.startswith(prefix)), None)
        if handler is None:
            raise RuntimeError(f"no handler for {name}")
        return handler(session, job)

    def handle_discover(self, session: Session, job: dict) -> Outcome:
        """Resume a discover run from its checkpoint. No desktop browser."""
        from regintel.fetch.store import store_for
        from regintel.workflow.discover import execute_discover

        if self.transport is httpx_transport and not self.settings.live_http:
            raise RuntimeError("live_http_disabled")
        detail = execute_discover(
            session,
            job["run_id"],
            transport=self.transport,
            store=store_for(self.settings),
            egress=self.settings.egress,
            operator=self.settings.operator,
            browser=self.discover_browser or self._discover_browser,
            host_delay_s=self.discover_host_delay_s,
            agent=self.agent,
        )
        return Outcome(kind="ok", detail=detail)

    def _apply(self, session: Session, job: dict, outcome: Outcome) -> None:
        if outcome.kind == "defer":
            release_job(session, int(job["job_id"]), outcome.when or datetime.now(UTC))
            return
        if outcome.kind == "retry":
            retry_job(
                session,
                int(job["job_id"]),
                outcome.reason or "retry",
                float(outcome.delay_s or 0),
            )
            return
        if outcome.kind == "park":
            park_job(
                session,
                int(job["job_id"]),
                job["step_id"],
                outcome.policy_key or "human",
                outcome.reason or "waiting",
                outcome.detail,
            )
            return
        if outcome.detail:
            merge_payload(session, int(job["job_id"]), outcome.detail)
        finish_step(
            session,
            job_id=int(job["job_id"]),
            step_id=job["step_id"],
            status="succeeded",
            decision="auto",
        )

    def handle_onboard(self, session: Session, job: dict) -> Outcome:
        payload = job["payload"] or self._input(session, job["run_id"])
        self._enqueue(
            session,
            job["run_id"],
            "records",
            "ingest",
            payload,
            priority=80,
        )
        return Outcome("done", detail={"enqueued": "records"})

    def handle_records(self, session: Session, job: dict) -> Outcome:
        payload = {**self._input(session, job["run_id"]), **(job["payload"] or {})}
        scope = payload["scope_key"]
        specs = load_specs(self.settings.specs_dir)
        spec = find_spec(scope, specs)
        platform = seed_platform(session, specs)
        from regintel.runtime.platform import ensure_scope

        platform = ensure_scope(session, platform, spec)
        template = spec["fetch"]["template"]
        if template == "rest_paged" and self.settings.live_http:
            return self._ecfs_pages(session, job, spec, platform, payload)
        if template == "rest_paged":
            return self._ecfs_fixture(session, job, spec, platform, payload)
        if template == "custom_plugin" or spec["fetch"].get("mode") == "browser":
            recorded = recorded_from_fixture(self.settings)
            detail = ingest_icfs(
                session,
                self.settings,
                platform,
                spec,
                store_for(self.settings),
                job["run_id"],
                icfs_fetch_policy(spec, recorded, approved=True),
                self.transport,
                limit=payload.get("limit"),
            )
            from regintel.runtime.onboard import _access_stop

            if isinstance(detail, dict) and _access_stop(detail):
                set_run(session, job["run_id"], state="BLOCKED_NEEDS_HUMAN", status="waiting")
                return Outcome(
                    "park",
                    reason=str(detail.get("blocked") or detail.get("reason") or "access_block"),
                    policy_key="hard_rules.no_access_bypass",
                    detail={**detail, "gate": "access_block"},
                )
        elif template == "tabular_file":
            from regintel.ingest.tabular import ingest_tabular

            detail = ingest_tabular(
                session,
                self.settings,
                platform,
                spec,
                job["run_id"],
                limit=payload.get("limit"),
                transport=self.transport,
            )
            if detail.get("reason") in {"http_status", "captcha"}:
                set_run(session, job["run_id"], state="BLOCKED_NEEDS_HUMAN", status="waiting")
                return Outcome(
                    "park",
                    reason=str(detail.get("reason") or "access_block"),
                    policy_key="hard_rules.no_access_bypass",
                    detail={**detail, "gate": "access_block"},
                )
        elif template == "bulk_file":
            from regintel.runtime.onboard import _continue_uls

            _continue_uls(
                    session,
                    self.settings,
                    platform,
                    spec,
                    job["run_id"],
                    platform.sources[spec["source"]["key"]],
                    None,
                    self.transport,
                )
        else:
            raise RuntimeError(f"no records handler for {template}")
        self._enqueue(session, job["run_id"], "settle", "onboard", payload, priority=0)
        return Outcome("done")

    def _ecfs_pages(self, session, job, spec, platform, payload) -> Outcome:
        plan = ingest_ecfs_live(
            session,
            self.settings,
            platform,
            spec,
            store_for(self.settings),
            job["run_id"],
            ecfs_fetch_policy(spec),
            self.transport,
            only_plan=True,
            record_planned_gap=False,
        )
        windows = list(plan.get("windows") or [])
        cap = payload.get("filing_cap")
        scheduled = 0
        interval_ms = int(spec["fetch"]["politeness"]["min_delay_ms"])
        from urllib.parse import urlparse

        host = urlparse(spec["access"]["base_url"]).hostname or ""
        stop = False
        for index, window in enumerate(windows):
            total = int(window["total"])
            for offset in offsets_for_total(total, limit=ECFS_PAGE_LIMIT):
                if cap is not None and scheduled >= int(cap):
                    stop = True
                    break
                # The cap is page-granular: the page that crosses it is fetched whole.
                page_payload = {
                    **payload,
                    "window_index": index,
                    "offset": offset,
                    "host": host,
                    "min_interval_ms": interval_ms,
                }
                self._enqueue(
                    session,
                    job["run_id"],
                    f"page:{index}:{offset}",
                    "ingest",
                    page_payload,
                    priority=70,
                )
                scheduled += min(ECFS_PAGE_LIMIT, max(total - offset, 0))
            if stop:
                break
        reported = sum(int(window["total"]) for window in windows)
        self._merge_context(session, job["run_id"], {"source_reported": reported, "capped": cap is not None})
        self._enqueue(session, job["run_id"], "settle", "onboard", payload, priority=0)
        return Outcome("done", detail={"pages": scheduled, "source_reported": reported})

    def _ecfs_fixture(self, session, job, spec, platform, payload) -> Outcome:
        result = ingest_ecfs(
            session,
            self.settings,
            platform,
            spec,
            store_for(self.settings),
            job["run_id"],
            ecfs_fetch_policy(spec),
            self.transport,
            record_planned_gap=False,
        )
        urls = list(result.get("attachment_urls") or [])
        self._enqueue_documents(
            session, job["run_id"], urls, payload, parents=result.get("attachment_parents") or {}
        )
        reported = int(result.get("reported") or result.get("filings") or 0)
        self._merge_context(session, job["run_id"], {"source_reported": reported})
        source_id = platform.sources[spec["source"]["key"]]
        mode = self.settings.history_mode if self.settings.history_mode in {"sample", "full_history"} else "full_history"
        checkpoint = ensure_checkpoint(
            session,
            run_id=job["run_id"],
            source_id=source_id,
            scope_key=payload["scope_key"],
            mode=mode,
            sample_limit=None,
        )
        save_checkpoint(
            session,
            checkpoint,
            cursor={
                "phase": "done",
                "attachment_urls": urls,
                "attachment_parents": result.get("attachment_parents") or {},
            },
            records_done=int(result.get("filings") or 0),
            status="completed",
            last_natural_key=None,
        )
        self._enqueue(session, job["run_id"], "settle", "onboard", payload, priority=0)
        return Outcome("done", detail={"filings": result.get("filings"), "source_reported": reported})

    def handle_page(self, session: Session, job: dict) -> Outcome:
        payload = job["payload"]
        # The ECFS GET, including a 429 retry, takes the shared host slot inside
        # ingest. Reserving here would start the interval before the request.
        specs = load_specs(self.settings.specs_dir)
        spec = find_spec(payload["scope_key"], specs)
        platform = seed_platform(session, specs)
        result = ingest_ecfs_live(
            session,
            self.settings,
            platform,
            spec,
            store_for(self.settings),
            job["run_id"],
            ecfs_fetch_policy(spec),
            self.transport,
            only_page=(int(payload["window_index"]), int(payload["offset"])),
            record_planned_gap=False,
        )
        self._enqueue_documents(
            session,
            job["run_id"],
            list(result.get("attachment_urls") or []),
            payload,
            parents=result.get("attachment_parents") or {},
        )
        return Outcome("done", detail={"filings": result.get("filings")})

    def handle_document(self, session: Session, job: dict) -> Outcome:
        payload = job["payload"]
        url = str(payload["url"])
        host = payload.get("host") or host_of(url)
        cooled = self._cooled_reason(session, job["run_id"], host)
        if cooled:
            run = self._run(session, job["run_id"])
            self._ledger(session, run, url, status="gap", reason=cooled, parent_record_id=payload.get("parent_record_id"))
            return Outcome(
                "done",
                detail={"url": url, "host": host, "outcome": "gap", "reason": cooled},
            )
        interval_ms = int(payload.get("min_interval_ms") or 0)
        wait = reserve_host_slot(session, host, interval_ms)
        session.commit()
        if wait is not None:
            return Outcome("defer", when=wait)
        try:
            harvested = harvest_one(url, self.document_get, self.browser)
        except Exception:
            release_host_slot(session, host, interval_ms)
            session.commit()
            raise
        release_host_slot(
            session,
            host,
            interval_ms,
            retry_after_s=harvested.retry_after if harvested.action == "retry" else None,
        )
        session.commit()
        run = self._run(session, job["run_id"])
        for note in harvested.notes:
            mode = str(note["mode"])
            if mode == "browser":
                mode = "headless" if self.settings.browser_mode == "headless" else "headed"
            self._observe(
                session,
                run["source_id"],
                url,
                mode,
                int(note["status"] or 0),
                note.get("challenge"),
            )
        detail = {"url": url, "host": host, "reason": harvested.reason}
        body = harvested.body or b""
        body_ready = harvested.action == "store" and bool(body)
        download_method = "browser" if any(
            str(note.get("mode")) == "browser" and 200 <= int(note.get("status") or 0) < 300
            for note in harvested.notes
        ) else "get"
        self._note_browser_streak(session, run, host, harvested.notes, stored=body_ready)
        if harvested.action == "retry":
            floor = max(interval_ms / 1000.0, float(harvested.retry_after or 0))
            delay = harvested.retry_after if harvested.retry_after is not None else self.settings.worker_retry_s
            return Outcome("retry", reason=harvested.reason, delay_s=max(delay, floor), detail=detail)
        if harvested.action == "park":
            detail["outcome"] = "parked"
            self._ledger(
                session,
                run,
                url,
                status="gap",
                method=download_method,
                reason=harvested.reason,
                parent_record_id=payload.get("parent_record_id"),
            )
            return Outcome(
                "park",
                reason=harvested.reason,
                policy_key="hard_rules.no_access_bypass",
                detail=detail,
            )
        if harvested.action != "store" or not body:
            detail["outcome"] = "gap"
            self._ledger(
                session,
                run,
                url,
                status="gap",
                method=download_method,
                reason=harvested.reason or "not_stored",
                parent_record_id=payload.get("parent_record_id"),
            )
            if vm_needs_allowlist(self.settings.egress, harvested.notes, stored=False):
                self._enqueue_fcc_access_request(session, job["run_id"])
            return Outcome("done", detail=detail)
        if body.startswith(b"%PDF"):
            version_id, method = self._store_attachment(
                session, run, url, body, parent_record_id=payload.get("parent_record_id")
            )
        else:
            version_id, method = self._store_office(
                session, run, url, body, parent_record_id=payload.get("parent_record_id")
            )
        if version_id is None:
            detail["outcome"] = "gap"
            detail["reason"] = method if method not in {"", "gap"} else "attachment was not stored"
            self._ledger(
                session,
                run,
                url,
                status="gap",
                method=download_method,
                reason=detail["reason"],
                parent_record_id=payload.get("parent_record_id"),
            )
            return Outcome("done", detail=detail)
        if method == "needs_vision":
            policy = load_policy(self.settings.policy_path)
            gate = evaluate_gate(policy, "document_vision_fallback", {"spends_money": True})
            if gate.decision != "auto":
                detail["outcome"] = "parked"
                detail["reason"] = "vision fallback spends money"
                detail["agent_runtime"] = "not_called"
                self._ledger(
                    session,
                    run,
                    url,
                    status="stored",
                    method=download_method,
                    body=body,
                    version_id=version_id,
                    parent_record_id=payload.get("parent_record_id"),
                )
                return Outcome("park", reason=gate.reason, policy_key=gate.policy_key, detail=detail)
            completion = self.agent.complete(
                session,
                AgentTask(
                    task="extraction_fallback",
                    prompt=f"Extract markdown from attachment {url}. The bytes are already stored.",
                    agent="reasoning",
                    step_id=job.get("step_id"),
                    timeout_s=self.settings.grok_timeout_s,
                ),
            )
            if not completion.ok or not completion.text.strip():
                detail["outcome"] = "gap"
                detail["reason"] = completion.error or "extraction fallback returned no text"
                self._ledger(
                    session,
                    run,
                    url,
                    status="stored",
                    method=download_method,
                    body=body,
                    version_id=version_id,
                    reason=detail["reason"],
                    parent_record_id=payload.get("parent_record_id"),
                )
                return Outcome("done", detail=detail)
            supersede_text(
                session,
                version_id,
                _extraction_from_markdown(completion.text),
                method="vision",
                extractor=self.settings.agent_runtime,
            )
            detail["outcome"] = "stored"
            detail["method"] = "vision"
            self._ledger(
                session,
                run,
                url,
                status="stored",
                method=download_method,
                body=body,
                version_id=version_id,
                parent_record_id=payload.get("parent_record_id"),
            )
            return Outcome("done", detail=detail)
        detail["outcome"] = "stored"
        detail["method"] = method
        self._ledger(
            session,
            run,
            url,
            status="stored",
            method=download_method,
            body=body,
            version_id=version_id,
            parent_record_id=payload.get("parent_record_id"),
        )
        return Outcome("done", detail=detail)

    def _ledger(
        self,
        session,
        run,
        url: str,
        *,
        status: str,
        method: str | None = None,
        body: bytes | None = None,
        version_id: UUID | None = None,
        reason: str | None = None,
        parent_record_id: int | None = None,
    ) -> None:
        bind_download(
            session,
            scope_key=run["scope_key"],
            url=url,
            status=status,
            method=method,
            sha256=sha256_bytes(body) if status == "stored" and body else None,
            document_version_id=version_id,
            gap_reason=reason,
            parent_record_id=parent_record_id,
        )

    def _store_attachment(
        self, session, run, url: str, body: bytes, parent_record_id: int | None = None
    ) -> tuple[UUID | None, str]:
        from regintel.ingest.documents import save_downloaded_body

        saved = save_downloaded_body(
            session,
            self.settings,
            source_id=run["source_id"],
            scope_key=run["scope_key"],
            url=url,
            body=body,
            parent_record_id=parent_record_id,
            run_id=run["run_id"],
            doc_kind="attachment",
        )
        if not saved.get("ok"):
            return None, saved.get("reason") or "gap"
        version_id = saved["document_version_id"]
        active = first(
            session,
            """
            SELECT char_count FROM doc.document_text
             WHERE document_version_id = :version AND role = 'active'
             ORDER BY created_at DESC
             LIMIT 1
            """,
            version=version_id,
        )
        if active and int(active["char_count"] or 0) > 0:
            return version_id, "native"
        handle = tempfile.NamedTemporaryFile(prefix="regintel-", suffix=".pdf", delete=False)
        path = Path(handle.name)
        handle.close()
        path.write_bytes(body)
        try:
            extracted = self.ocr(path)
        finally:
            path.unlink(missing_ok=True)
        if extracted is not None and extracted.native_char_count > 0:
            supersede_text(session, version_id, extracted, method="ocr", extractor="tesseract")
            return version_id, "ocr"
        return version_id, "needs_vision"

    def _store_office(
        self, session, run, url: str, body: bytes, parent_record_id: int | None = None
    ) -> tuple[UUID | None, str]:
        from regintel.ingest.documents import save_downloaded_body

        saved = save_downloaded_body(
            session,
            self.settings,
            source_id=run["source_id"],
            scope_key=run["scope_key"],
            url=url,
            body=body,
            parent_record_id=parent_record_id,
            run_id=run["run_id"],
            doc_kind="attachment",
            method="get",
        )
        if not saved.get("ok"):
            return None, saved.get("reason") or "gap"
        return saved["document_version_id"], "native"

    def handle_settle(self, session: Session, job: dict) -> Outcome:
        pending = int(
            scalar(
                session,
                """
                SELECT count(*)
                  FROM workflow.job j
                  JOIN workflow.workflow_step s ON s.step_id = j.step_id
                 WHERE s.run_id = :run
                   AND j.job_id <> :self
                   AND j.status IN ('ready', 'claimed')
                """,
                run=job["run_id"],
                self=int(job["job_id"]),
            )
        )
        if pending:
            return Outcome("defer", when=datetime.now(UTC) + timedelta(seconds=1))
        payload = self._input(session, job["run_id"])
        run = self._run(session, job["run_id"])
        rows = all_(
            session,
            """
            SELECT s.step_name, s.status, s.gate_policy_key, j.payload, j.last_error, j.status AS job_status
              FROM workflow.workflow_step s
              JOIN workflow.job j ON j.step_id = s.step_id
             WHERE s.run_id = :run
            """,
            run=job["run_id"],
        )
        documents = [row for row in rows if str(row["step_name"]).startswith("document:")]
        gaps = []
        downloaded = extracted = ocr = 0
        for row in documents:
            body = _json(row["payload"])
            outcome = body.get("outcome")
            if outcome == "stored":
                downloaded += 1
                extracted += 1
                if body.get("method") == "ocr":
                    ocr += 1
            else:
                gaps.append(
                    {
                        "what": body.get("url") or row["step_name"],
                        "why": body.get("reason") or row["last_error"] or outcome or "gap",
                        "host": body.get("host"),
                        "stance": "browser_download",
                        "gate": row["gate_policy_key"],
                    }
                )
        checkpoint = first(
            session,
            "SELECT records_done, cursor FROM workflow.backfill_checkpoint WHERE run_id = :run",
            run=job["run_id"],
        )
        loaded = int(checkpoint["records_done"]) if checkpoint else 0
        context = _json(run.get("context"))
        reported = context.get("source_reported")
        attachments = {
            "total": len(documents),
            "downloaded": downloaded,
            "extracted": extracted,
            "ocr": ocr,
            "gaps": len(gaps),
        }
        history = self.settings.history_mode if self.settings.history_mode in {"sample", "full_history"} else "full_history"
        write_coverage(
            session,
            run_id=job["run_id"],
            source_id=run["source_id"],
            scope_key=run["scope_key"],
            history_mode=history,
            summary={
                "worker": True,
                "records_loaded": loaded,
                "records_reported": reported,
                "attachments": attachments,
            },
            gaps=gaps,
        )
        self._merge_context(session, job["run_id"], {"attachments": attachments, "records_loaded": loaded})
        self._enqueue(session, job["run_id"], "complete", "onboard", payload, priority=0)
        return Outcome("done", detail=attachments)

    def handle_complete(self, session: Session, job: dict) -> Outcome:
        run = self._run(session, job["run_id"])
        context = _json(run.get("context"))
        parked_rows = all_(
            session,
            """
            SELECT s.step_name, s.gate_policy_key, j.last_error
              FROM workflow.workflow_step s
              JOIN workflow.job j ON j.step_id = s.step_id
             WHERE s.run_id = :run AND j.status = 'waiting'
            """,
            run=job["run_id"],
        )
        parked = [
            {"step": row["step_name"], "gate": row["gate_policy_key"], "reason": row["last_error"]}
            for row in parked_rows
        ]
        checkpoint = first(
            session,
            "SELECT records_done FROM workflow.backfill_checkpoint WHERE run_id = :run",
            run=job["run_id"],
        )
        loaded = int(checkpoint["records_done"]) if checkpoint else int(context.get("records_loaded") or 0)
        coverage_id = scalar(
            session,
            """
            SELECT coverage_report_id FROM quality.coverage_report
             WHERE run_id = :run
             ORDER BY generated_at DESC
             LIMIT 1
            """,
            run=job["run_id"],
        )
        exec_(
            session,
            """
            INSERT INTO workflow.completion (
                run_id, source_id, scope_key, records_loaded, records_reported,
                attachments, coverage_report_id, parked, notify_hook
            ) VALUES (
                :run, :source, :scope, :loaded, :reported,
                CAST(:attachments AS jsonb), :coverage, CAST(:parked AS jsonb), :hook
            )
            ON CONFLICT (run_id) DO NOTHING
            """,
            run=job["run_id"],
            source=run["source_id"],
            scope=run["scope_key"],
            loaded=loaded,
            reported=context.get("source_reported"),
            attachments=json.dumps(context.get("attachments") or {}),
            coverage=coverage_id,
            parked=json.dumps(parked),
            hook=self.settings.notify_url or "audit.event",
        )
        notice = {
            "run_id": str(job["run_id"]),
            "scope_key": run["scope_key"],
            "records_loaded": loaded,
            "records_reported": context.get("source_reported"),
            "attachments": context.get("attachments") or {},
            "parked": parked,
        }
        summary = self.agent.complete(
            session,
            AgentTask(
                task="summary",
                prompt=json.dumps(notice, default=str),
                agent="reasoning",
                step_id=job.get("step_id"),
                timeout_s=self.settings.grok_timeout_s,
            ),
        )
        notice["summary"] = summary.text
        if summary.error:
            notice["summary_error"] = summary.error
        audit(session, self.worker_id, "onboard.complete", run["scope_key"], notice)
        self._deliver(session, run["scope_key"], notice)
        if parked:
            set_run(session, job["run_id"], state="WAITING_HUMAN", status="waiting")
            request_status = "partially_completed"
        else:
            set_run(session, job["run_id"], state="COMPLETED", status="completed")
            request_status = "completed"
        self._finish_checkpoint(session, job["run_id"], context)
        exec_(
            session,
            """
            UPDATE workflow.onboard_request
               SET status = :status, finished_at = now()
             WHERE request_id = :id
            """,
            status=request_status,
            id=run["request_id"],
        )
        return Outcome("done", detail={"parked": len(parked)})

    def handle_schema_gate(self, session: Session, job: dict) -> Outcome:
        policy = load_policy(self.settings.policy_path)
        size = (job["payload"] or {}).get("change_size") or "large"
        task = "schema_inference" if size == "small" else "ontology_proposal"
        proposal = self.agent.complete(
            session,
            AgentTask(
                task=task,
                prompt=json.dumps({"change_size": size, "step": job.get("step_name")}),
                agent="ontology",
                step_id=job.get("step_id"),
                timeout_s=self.settings.grok_timeout_s,
            ),
        )
        gate = evaluate_gate(policy, "schema_change", {"change_size": size})
        detail = {
            "change_size": size,
            "proposal": proposal.text,
            "proposal_ok": proposal.ok,
        }
        if gate.decision != "auto":
            detail["outcome"] = "parked"
            return Outcome("park", reason=gate.reason, policy_key=gate.policy_key, detail=detail)
        return Outcome("done", detail=detail)

    def handle_fcc_access_request(self, _session: Session, job: dict) -> Outcome:
        """Park one request for an FCC allowlist. Do not change the client."""
        return Outcome(
            "park",
            reason=(
                "Automated browser got HTTP 403 for www.fcc.gov/ecfs/document on the "
                "production VM network. The remedy is an access request to the FCC "
                "for an allowlist of a declared bot user-agent and IP. Do not imitate "
                "a human or hide automation."
            ),
            policy_key="human.fcc_allowlist_request",
            detail={
                "outcome": "parked",
                "network": self.settings.egress,
                "host": "www.fcc.gov",
                "step": job.get("step_name"),
            },
        )

    def _enqueue_fcc_access_request(self, session, run_id: UUID) -> None:
        self._enqueue(
            session,
            run_id,
            "gate:fcc_access_request",
            "onboard",
            {"host": "www.fcc.gov", "path_prefix": "/ecfs/document", "network": "vm"},
            priority=90,
            idempotency_key=f"{run_id}:gate:fcc_access_request",
        )

    def _deliver(self, session: Session, scope: str, notice: dict) -> None:
        if self.notify is not None:
            self.notify(notice)
            return
        try:
            sink = deliver_notice(self.settings, notice)
        except Exception as exc:
            audit(session, self.worker_id, "onboard.notify_failed", scope, {"error": str(exc)})
            return
        audit(session, self.worker_id, "onboard.notify", scope, {"sink": sink})

    def _finish_checkpoint(self, session, run_id, context: dict) -> None:
        """A finished run is not left `running`.

        A filing cap stops between pages, so that checkpoint is `capped` and is
        not the watermark a later full onboard resumes from. An uncapped finish
        is `completed`.
        """
        capped = bool(context.get("capped"))
        exec_(
            session,
            """
            UPDATE workflow.backfill_checkpoint
               SET status = :status,
                   cursor = COALESCE(cursor, '{}'::jsonb) || CAST(:extra AS jsonb),
                   updated_at = clock_timestamp()
             WHERE run_id = :run
               AND status = 'running'
            """,
            run=run_id,
            status="capped" if capped else "completed",
            extra=json.dumps({"phase": "done", "capped": capped}),
        )

    def _cooled_reason(self, session, run_id, host: str) -> str | None:
        cooled = self._run(session, run_id)["context"].get("browser_403_cooled") or {}
        reason = cooled.get(host)
        return str(reason) if reason else None

    def _note_browser_streak(self, session, run: dict, host: str, notes: list[dict], *, stored: bool) -> None:
        limit = int(self.settings.browser_403_streak)
        result = browser_attempt_result(notes)
        if stored or result == "ok":
            self._write_streak(session, run["run_id"], host, 0, reason=None)
            return
        if result != "blocked" or limit < 1:
            return
        context = self._run(session, run["run_id"])["context"]
        streaks = dict(context.get("browser_403_streak") or {})
        streak = int(streaks.get(host) or 0) + 1
        reason = browser_403_gap_reason(host, streak) if streak >= limit else None
        if reason:
            self._observe(session, run["source_id"], f"https://{host}/", "cooldown", 403, None)
        self._write_streak(session, run["run_id"], host, streak, reason=reason)

    def _write_streak(self, session, run_id, host: str, streak: int, *, reason: str | None) -> None:
        context = self._run(session, run_id)["context"]
        streaks = dict(context.get("browser_403_streak") or {})
        streaks[host] = streak
        extra: dict[str, Any] = {"browser_403_streak": streaks}
        if reason:
            cooled = dict(context.get("browser_403_cooled") or {})
            cooled[host] = reason
            extra["browser_403_cooled"] = cooled
        elif streak == 0 and host in dict(context.get("browser_403_cooled") or {}):
            cooled = dict(context.get("browser_403_cooled") or {})
            cooled.pop(host, None)
            extra["browser_403_cooled"] = cooled
        self._merge_context(session, run_id, extra)

    def _observe(self, session, source_id, url: str, mode: str, status: int, challenge: str | None) -> None:
        if challenge == "captcha":
            outcome = "captcha"
        elif challenge == "login":
            outcome = "login_required"
        elif status == 429:
            outcome = "rate_limited"
        elif status in (401, 403):
            outcome = "http_block"
        elif 200 <= status < 300:
            outcome = "ok"
        else:
            outcome = "error"
        network = self.settings.egress or "box"
        exec_(
            session,
            """
            INSERT INTO registry.access_observation (source_id, host, url, egress, http_status, outcome, note)
            VALUES (:source, :host, :url, :egress, :status, :outcome, :note)
            """,
            source=source_id,
            host=host_of(url),
            url=url,
            egress=observation_egress(network),
            status=status,
            outcome=outcome,
            note=observation_note(network, mode),
        )

    def _enqueue_documents(
        self, session, run_id: UUID, urls: list[str], payload: dict, parents: dict | None = None
    ) -> None:
        cap = payload.get("document_cap")
        existing = int(
            scalar(
                session,
                """
                SELECT count(*) FROM workflow.workflow_step
                 WHERE run_id = :run AND step_name LIKE 'document:%'
                """,
                run=run_id,
            )
            or 0
        )
        for url in urls:
            if cap is not None and existing >= int(cap):
                return
            digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
            key = f"{run_id}:document:{digest}"
            before = first(session, "SELECT job_id FROM workflow.job WHERE idempotency_key = :key", key=key)
            self._enqueue(
                session,
                run_id,
                f"document:{digest}",
                "browser",
                {
                    "url": url,
                    "scope_key": payload.get("scope_key"),
                    "host": host_of(url),
                    "min_interval_ms": int(payload.get("document_interval_ms") or 0),
                    "parent_record_id": (parents or {}).get(url),
                },
                priority=50,
                idempotency_key=key,
            )
            scope = payload.get("scope_key")
            if scope:
                plan_item(
                    session,
                    scope_key=str(scope),
                    url=url,
                    parent_record_id=(parents or {}).get(url),
                )
            if before is None:
                existing += 1

    def _enqueue(
        self,
        session,
        run_id,
        name: str,
        queue: str,
        payload: dict,
        *,
        priority: int,
        idempotency_key: str | None = None,
    ) -> None:
        enqueue_step(
            session,
            run_id=run_id,
            step_name=name,
            queue=queue,
            idempotency_key=idempotency_key or f"{run_id}:{name}",
            priority=priority,
            payload=payload,
        )

    def _run(self, session, run_id) -> dict:
        row = dict(
            first(
                session,
                """
                SELECT run_id, request_id, source_id, scope_key, input, context
                  FROM workflow.workflow_run WHERE run_id = :id
                """,
                id=run_id,
            )
        )
        row["input"] = _json(row.get("input"))
        row["context"] = _json(row.get("context"))
        return row

    def _input(self, session, run_id) -> dict:
        return self._run(session, run_id)["input"]

    def _merge_context(self, session, run_id, extra: dict) -> None:
        exec_(
            session,
            """
            UPDATE workflow.workflow_run
               SET context = COALESCE(context, '{}'::jsonb) || CAST(:extra AS jsonb),
                   updated_at = now()
             WHERE run_id = :id
            """,
            id=run_id,
            extra=json.dumps(extra),
        )


def enqueue_onboard(
    session: Session,
    target: str,
    *,
    settings: Settings | None = None,
    filing_cap: int | None = None,
    document_cap: int | None = None,
) -> dict:
    """Queue one source onboard. The worker runs it. A second call resumes the same run.

    A filing cap stops between pages. The page that crosses the cap is stored
    in full, so the loaded count can exceed the cap by less than one page.
    """
    settings = settings or load_settings()
    specs = load_specs(settings.specs_dir)
    spec = find_spec(target, specs)
    from regintel.runtime.platform import ensure_scope

    platform = ensure_scope(session, seed_platform(session, specs), spec)
    source_key = spec["source"]["key"]
    scope_key = spec["scope"]["key"]
    source_id = platform.sources[source_key]
    mode = settings.history_mode if settings.history_mode in {"sample", "full_history"} else "full_history"
    cap_key = f"{filing_cap or 'all'}:{document_cap or 'all'}"
    request_id = create_request(
        session,
        target_ref=f"{source_key}/{scope_key}",
        idempotency_key=f"worker-onboard:{scope_key}:{mode}:{cap_key}",
        history_mode=mode,
        requested_by=settings.operator,
    )
    run_id = create_run(
        session,
        request_id=request_id,
        source_id=source_id,
        scope_key=scope_key,
        idempotency_key=f"worker-run:{scope_key}:{mode}:{cap_key}",
    )
    if is_parked(spec):
        set_run(session, run_id, state="PARKED", status="parked")
        return {"run_id": str(run_id), "status": "parked", "scope_key": scope_key}
    existing = first(
        session,
        "SELECT status FROM workflow.workflow_run WHERE run_id = :id",
        id=run_id,
    )
    payload = {
        "target": target,
        "source_key": source_key,
        "scope_key": scope_key,
        "filing_cap": filing_cap,
        "document_cap": document_cap,
    }
    exec_(
        session,
        """
        UPDATE workflow.workflow_run
           SET input = CAST(:payload AS jsonb)
         WHERE run_id = :id
        """,
        id=run_id,
        payload=json.dumps(payload),
    )
    if existing and existing["status"] == "parked":
        return {"run_id": str(run_id), "status": "parked", "scope_key": scope_key}
    if existing and existing["status"] == "completed":
        if not settings.live_http:
            return {"run_id": str(run_id), "status": "completed", "scope_key": scope_key}
        from uuid import uuid4

        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%f") + uuid4().hex[:8]
        request_id = create_request(
            session,
            target_ref=f"{source_key}/{scope_key}",
            idempotency_key=f"worker-onboard:{scope_key}:{mode}:{cap_key}:delta:{stamp}",
            history_mode=mode,
            requested_by=settings.operator,
        )
        run_id = create_run(
            session,
            request_id=request_id,
            source_id=source_id,
            scope_key=scope_key,
            idempotency_key=f"worker-run:{scope_key}:{mode}:{cap_key}:delta:{stamp}",
        )
        exec_(
            session,
            """
            UPDATE workflow.workflow_run
               SET input = CAST(:payload AS jsonb)
             WHERE run_id = :id
            """,
            id=run_id,
            payload=json.dumps(payload),
        )
    enqueue_step(
        session,
        run_id=run_id,
        step_name="onboard",
        queue="onboard",
        idempotency_key=f"{run_id}:onboard",
        priority=100,
        payload=payload,
    )
    return {"run_id": str(run_id), "status": "queued", "scope_key": scope_key}


def status_report(session: Session) -> dict:
    """Queue depth, running jobs, per-source progress, and gaps."""
    depth = {
        row["status"]: int(row["n"])
        for row in all_(session, "SELECT status, count(*) AS n FROM workflow.job GROUP BY status")
    }
    running = [
        dict(row)
        for row in all_(
            session,
            """
            SELECT j.job_id, j.queue, j.claimed_by, s.step_name, r.scope_key
              FROM workflow.job j
              JOIN workflow.workflow_step s ON s.step_id = j.step_id
              JOIN workflow.workflow_run r ON r.run_id = s.run_id
             WHERE j.status = 'claimed'
             ORDER BY j.job_id
            """,
        )
    ]
    progress = [
        dict(row)
        for row in all_(
            session,
            """
            SELECT scope_key, status, records_done
              FROM workflow.backfill_checkpoint
             ORDER BY updated_at DESC
             LIMIT 20
            """,
        )
    ]
    gaps = []
    for row in all_(
        session,
        """
        SELECT scope_key, gaps
          FROM quality.coverage_report
         ORDER BY generated_at DESC
         LIMIT 10
        """,
    ):
        body = row["gaps"]
        if isinstance(body, str):
            body = json.loads(body)
        gaps.append({"scope_key": row["scope_key"], "gaps": body})
    completions = [
        {
            "scope_key": row["scope_key"],
            "records_loaded": int(row["records_loaded"]),
            "records_reported": row["records_reported"],
            "attachments": _json(row["attachments"]),
            "parked": row["parked"] if not isinstance(row["parked"], str) else json.loads(row["parked"]),
        }
        for row in all_(
            session,
            """
            SELECT scope_key, records_loaded, records_reported, attachments, parked
              FROM workflow.completion
             ORDER BY created_at DESC
             LIMIT 10
            """,
        )
    ]
    return {
        "queue": depth,
        "running": running,
        "progress": progress,
        "gaps": gaps,
        "completions": completions,
    }
