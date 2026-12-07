"""Command line. `regintel onboard --fixtures --confirm-sample-backfill` runs the slice."""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import replace

from regintel.config import load_settings
from regintel.db import session_scope, settings_engine
from regintel.runtime.onboard import onboard_pilot, onboard_target


def _settings(fixtures: bool):
    settings = load_settings()
    if fixtures:
        os.environ["REGINTEL_ALLOW_DEMO_KEY"] = "1"
        os.environ["REGINTEL_LIVE_HTTP"] = "0"
        os.environ["AGENT_RUNTIME"] = "fixture"
        settings = replace(
            load_settings(),
            live_http=False,
            allow_demo_key=True,
            agent_runtime="fixture",
            history_mode="sample",
        )
    return settings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="regintel")
    sub = parser.add_subparsers(dest="cmd", required=True)

    onboard = sub.add_parser("onboard", help="run onboard(target) against fixtures or one scope")
    onboard.add_argument("target", nargs="?", help="scope or source key; default is the three active sources")
    onboard.add_argument(
        "--fixtures", action="store_true", help="read samples/ and allow DEMO_KEY; no live HTTP"
    )
    onboard.add_argument(
        "--confirm-sample-backfill",
        action="store_true",
        help="operator confirmation for the pilot backfill_start gate in sample mode",
    )
    onboard.add_argument("--stop-after", type=int, default=None, help="pause ULS backfill after N records")
    onboard.add_argument(
        "--approve-backfill",
        default=None,
        help="optional audit note approver=reason; full_history starts without it",
    )

    qa = sub.add_parser("qa", help="answer from document_text_chunk via FixtureRunner")
    qa.add_argument("question")

    enqueue = sub.add_parser("enqueue", help="queue an onboard for regintel worker")
    enqueue.add_argument("target", help="scope key, for example ecfs.docket.23-320")
    enqueue.add_argument("--max-filings", type=int, default=None, help="cap records for this run")
    enqueue.add_argument("--max-documents", type=int, default=None, help="cap attachment jobs for this run")

    worker = sub.add_parser("worker", help="claim queued jobs until stopped")
    worker.add_argument("--once", action="store_true", help="claim and finish a single job, then exit")
    worker.add_argument("--id", default=None, help="worker id recorded on the lease")
    worker.add_argument(
        "--ensure",
        action="store_true",
        help="test-box convenience: start the background worker when the pidfile is not live. Production liveness is systemd",
    )
    worker.add_argument(
        "--pidfile",
        default=None,
        help="pidfile path (default /workspace/regintel/worker.pid)",
    )

    sub.add_parser("status", help="queue depth, running jobs, progress, and gaps")

    extract = sub.add_parser("extract", help="native text, OCR, and locator backfill")
    extract_sub = extract.add_subparsers(dest="extract_cmd", required=True)
    extract_run = extract_sub.add_parser("run", help="re-extract one stored document")
    extract_run.add_argument("--document", required=True, help="doc.document id")
    extract_run.add_argument("--dry-run", action="store_true")
    extract_ocr = extract_sub.add_parser("ocr", help="OCR stored PDFs whose active text is empty")
    extract_ocr.add_argument("--scope", default=None, help="registry.source source_key; default is every source")
    extract_ocr.add_argument("--dry-run", action="store_true")
    extract_backfill = extract_sub.add_parser(
        "backfill-locators", help="write loc_ordinal=1 for chunks that have none"
    )
    extract_backfill.add_argument("--scope", default=None, help="registry.source source_key")
    extract_backfill.add_argument("--dry-run", action="store_true")

    args = parser.parse_args(argv)
    settings = _settings(getattr(args, "fixtures", False) or args.cmd == "qa")
    if args.cmd == "worker":
        from pathlib import Path

        from regintel.runtime.supervise import (
            adopt_pidfile,
            default_log,
            default_pidfile,
            ensure_worker,
            pid_is_worker,
            read_pid,
        )

        pidfile = Path(args.pidfile) if args.pidfile else default_pidfile()
        if args.ensure:
            print(
                json.dumps(
                    ensure_worker(pidfile=pidfile, log_path=default_log(), worker_id=args.id)
                )
            )
            return 0
        if not args.once:
            current = read_pid(pidfile)
            if current is not None and pid_is_worker(current) and current != os.getpid():
                print(json.dumps({"status": "running", "pid": current}))
                return 0
            adopt_pidfile(pidfile)
        from regintel.runtime.worker import Worker

        Worker(settings, worker_id=args.id).run(once=args.once)
        return 0
    engine = settings_engine(settings)
    with session_scope(engine) as session:
        if args.cmd == "onboard":
            if args.approve_backfill:
                approver, _, reason = args.approve_backfill.partition("=")
                if not approver or not reason:
                    raise SystemExit("--approve-backfill must be approver=reason")
                from sqlalchemy import text

                scopes = [args.target] if args.target else ["uls.microwave", "ecfs.docket.23-320", "icfs.sat"]
                for scope in scopes:
                    session.execute(
                        text(
                            """
                            INSERT INTO audit.event (actor, action, subject, detail)
                            VALUES (:actor, 'gate.approve', :subject, CAST(:detail AS jsonb))
                            """
                        ),
                        {
                            "actor": f"human:{approver}",
                            "subject": f"backfill_start:{scope}",
                            "detail": __import__("json").dumps(
                                {"approver": approver, "reason": reason, "approved_at": "cli"}
                            ),
                        },
                    )
            if args.target:
                result = onboard_target(
                    session,
                    args.target,
                    settings=settings,
                    confirm_sample_backfill=args.confirm_sample_backfill,
                    stop_after=args.stop_after,
                )
                payload = [result]
            else:
                payload = onboard_pilot(
                    session, settings=settings, confirm_sample_backfill=args.confirm_sample_backfill
                )
            print(json.dumps([r.__dict__ for r in payload], indent=2, default=str))
            if any(r.status in {"failed", "blocked"} for r in payload):
                return 1
            return 0
        if args.cmd == "enqueue":
            from regintel.runtime.worker import enqueue_onboard

            print(json.dumps(enqueue_onboard(
                session,
                args.target,
                settings=settings,
                filing_cap=args.max_filings,
                document_cap=args.max_documents,
            ), indent=2))
            return 0
        if args.cmd == "status":
            from regintel.runtime.worker import status_report

            print(json.dumps(status_report(session), indent=2, default=str))
            return 0
        if args.cmd == "extract":
            from regintel.extract.service import backfill_locators, extract_document, ocr_documents

            if args.extract_cmd == "run":
                payload = extract_document(session, settings, args.document, dry_run=args.dry_run)
            elif args.extract_cmd == "ocr":
                payload = ocr_documents(session, settings, scope=args.scope, dry_run=args.dry_run)
            else:
                payload = backfill_locators(session, scope=args.scope, dry_run=args.dry_run)
            print(json.dumps(payload, indent=2, default=str))
            return 0 if payload.get("ok", True) else 1
        from regintel.agents.runner import FixtureRunner

        _result, answer = FixtureRunner().answer_dockets(session, args.question)
        print(json.dumps(answer, indent=2))
        return 0 if answer.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
