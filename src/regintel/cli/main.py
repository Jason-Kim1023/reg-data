"""Command line. `regintel onboard --fixtures --confirm-sample-backfill` runs the slice."""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import replace
from datetime import UTC, datetime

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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="regintel", description="Regulatory intelligence tools.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    onboard = sub.add_parser(
        "onboard",
        help="run onboard for one source, or the checked-in sources when no target is given",
        description="Run onboard for one source. Parameters use source:name=value, for example fcc.ecfs:docket=26-302.",
    )
    onboard.add_argument("target", nargs="?", help="scope or source key; default is every active source")
    onboard.add_argument(
        "--fixtures", action="store_true", help="read samples/ and allow DEMO_KEY; no live HTTP"
    )
    onboard.add_argument(
        "--confirm-sample-backfill",
        action="store_true",
        help="operator confirmation for the pilot backfill_start gate in sample mode",
    )
    onboard.add_argument("--stop-after", type=int, default=None, help="pause ULS backfill after N records")
    onboard.add_argument("--limit", type=int, default=None, help="stop a tabular or portal onboard after N records")
    onboard.add_argument(
        "--approve-backfill",
        default=None,
        help="optional audit note approver=reason; full_history starts without it",
    )

    qa = sub.add_parser(
        "qa",
        help="alias of search: cited passages from stored chunks",
        description="Search stored chunks and return a cited answer. Same index as search.",
    )
    qa.add_argument("question")

    search = sub.add_parser(
        "search",
        help="Postgres full-text search over stored chunks",
        description="Postgres full-text search over document chunks, with page and box.",
    )
    search.add_argument("query")
    search.add_argument("--scope", default=None, help="workflow.harvest_item scope_key")
    search.add_argument("--limit", type=int, default=10)

    tools = sub.add_parser(
        "tools",
        help="list every command as JSON",
        description="List every regintel command, its verbs, and the description of each.",
    )
    tools.add_argument("--json", action="store_true", help="print JSON; this is already the only format")

    enqueue = sub.add_parser(
        "enqueue",
        help="queue an onboard for regintel worker",
        description="Queue an onboard. A completed live run starts an incremental refresh.",
    )
    enqueue.add_argument("target", help="scope key or source:name=value")
    enqueue.add_argument("--max-filings", type=int, default=None, help="cap records for this run")
    enqueue.add_argument("--max-documents", type=int, default=None, help="cap attachment jobs for this run")

    worker = sub.add_parser(
        "worker",
        help="claim queued jobs until stopped",
        description="Claim queued jobs until stopped. --ensure starts python -m regintel worker.",
    )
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

    sub.add_parser(
        "status",
        help="queue depth, running jobs, progress, and gaps",
        description="Queue depth, running jobs, per-source progress, and coverage gaps.",
    )

    extract = sub.add_parser(
        "extract",
        help="native text, OCR, and locator backfill",
        description="Re-extract a document, OCR empty PDF text, or backfill missing locators.",
    )
    extract_sub = extract.add_subparsers(dest="extract_cmd", required=True)
    extract_run = extract_sub.add_parser(
        "run",
        help="re-extract one stored document",
        description="Re-extract one stored document into a new text version.",
    )
    extract_run.add_argument("--document", required=True, help="doc.document id")
    extract_run.add_argument("--dry-run", action="store_true")
    extract_ocr = extract_sub.add_parser(
        "ocr",
        help="OCR stored PDFs whose active text is empty",
        description="OCR stored PDFs whose active text is empty, using Tesseract word boxes.",
    )
    extract_ocr.add_argument(
        "--scope",
        default=None,
        help="source_key, integration scope_key, or harvest scope_key; default is every source",
    )
    extract_ocr.add_argument("--only-low-text", action="store_true", help="also OCR text at or below --max-chars")
    extract_ocr.add_argument("--max-chars", type=int, default=80, help="with --only-low-text, the character ceiling")
    extract_ocr.add_argument("--per-minute", type=int, default=30, help="pause between documents; 0 does not pause")
    extract_ocr.add_argument("--limit", type=int, default=None, help="stop after this many documents in this process")
    extract_ocr.add_argument(
        "--shard",
        default=None,
        help="i/n: this process claims documents whose id hashes to i. Other shards can run beside it",
    )
    extract_ocr.add_argument(
        "--workers",
        type=int,
        default=1,
        help="run this many shards together; each commits its own documents",
    )
    extract_ocr.add_argument("--dry-run", action="store_true")
    extract_backfill = extract_sub.add_parser(
        "backfill-locators",
        help="write loc_ordinal=1 for chunks that have none",
        description="Write a locator for every chunk that does not have one.",
    )
    extract_backfill.add_argument("--scope", default=None, help="registry.source source_key")
    extract_backfill.add_argument("--dry-run", action="store_true")

    harvest = sub.add_parser(
        "harvest",
        help="plan and download attachments through the ledger",
        description="Plan attachment URLs into the ledger, then download them through the one store path.",
    )
    harvest_sub = harvest.add_subparsers(dest="harvest_cmd", required=True)
    harvest_plan = harvest_sub.add_parser(
        "plan",
        help="record expected attachment URLs",
        description="Record expected attachment URLs on workflow.harvest_item.",
    )
    harvest_plan.add_argument("--scope", required=True)
    harvest_plan.add_argument("--url", action="append", default=None, help="URL to plan; repeatable")
    harvest_run = harvest_sub.add_parser(
        "run",
        help="download planned URLs and bind each file to its URL",
        description="Download planned URLs and bind each file to its URL when the bytes are saved.",
    )
    harvest_run.add_argument("--scope", required=True)
    harvest_run.add_argument("--source", required=True, help="registry.source source_key, for example fcc.ecfs")
    harvest_run.add_argument("--limit", type=int, default=None)
    harvest_run.add_argument("--dry-run", action="store_true")

    ingest = sub.add_parser(
        "ingest",
        help="write records or one downloaded file",
        description="Store one downloaded file against a harvest item. Record ingest runs inside onboard.",
    )
    ingest_sub = ingest.add_subparsers(dest="ingest_cmd", required=True)
    ingest_doc = ingest_sub.add_parser(
        "document",
        help="store a file against a harvest_item",
        description="Store a file against a harvest item. The item's URL is the link.",
    )
    ingest_doc.add_argument("--file", required=True)
    ingest_doc.add_argument("--item", required=True, help="workflow.harvest_item id")
    ingest_doc.add_argument("--source", required=True, help="registry.source source_key")
    ingest_doc.add_argument("--dry-run", action="store_true")

    audit_cmd = sub.add_parser(
        "audit",
        help="compare stored attachments with their filing metadata",
        description="Compare stored attachments with filing metadata. Suspicious files are quarantined, never deleted.",
    )
    audit_sub = audit_cmd.add_subparsers(dest="audit_cmd", required=True)
    audit_attachments = audit_sub.add_parser(
        "attachments",
        help="score ok, weak, and suspicious files",
        description="Score each stored file ok, weak, or suspicious.",
    )
    audit_attachments.add_argument("--scope", required=True)
    audit_attachments.add_argument("--dry-run", action="store_true")
    audit_moves = audit_sub.add_parser(
        "apply-moves",
        help="quarantine suspicious files; never delete",
        description="Quarantine suspicious files. Rows are never deleted.",
    )
    audit_moves.add_argument("--scope", default=None)
    audit_moves.add_argument("--report", default=None, help="JSON report from audit attachments")
    audit_moves.add_argument("--dry-run", action="store_true")

    coverage = sub.add_parser(
        "coverage",
        help="expected vs stored vs extracted vs gaps",
        description="Count records against the source total and attachments downloaded, extracted, OCR'd, and gapped.",
    )
    coverage.add_argument("--run", default=None, help="workflow.workflow_run id; omit to list every onboarded source")
    coverage.add_argument("--dry-run", action="store_true")

    report = sub.add_parser(
        "report",
        help="check definition_of_done and write workflow.completion",
        description="Check definition_of_done, including zero suspicious files and a locator on every chunk.",
    )
    report.add_argument("--run", required=True, help="workflow.workflow_run id")
    report.add_argument("--dry-run", action="store_true")

    crawl = sub.add_parser(
        "crawl",
        help="enumerate a JavaScript portal through its public UI",
        description="Enumerate a JavaScript portal through its public UI at the pace declared in the spec.",
    )
    crawl_sub = crawl.add_subparsers(dest="crawl_cmd", required=True)
    crawl_portal = crawl_sub.add_parser(
        "portal",
        help="render public pages and download exhibits",
        description="Render public pages and download exhibits through the harvest ledger.",
    )

    spec_cmd = sub.add_parser(
        "spec",
        help="check a source spec",
        description="Validate a spec, or probe one sample of the records it would load.",
    )
    spec_sub = spec_cmd.add_subparsers(dest="spec_cmd", required=True)
    spec_validate = spec_sub.add_parser(
        "validate",
        help="validate a spec against the source schema",
        description="Validate a spec against the source schema. Placeholders stay in the file.",
    )
    spec_validate.add_argument("target", help="source key, scope key, or source:name=value")
    spec_probe = spec_sub.add_parser(
        "probe",
        help="describe one sample of a source",
        description="Report the sample's reported total, field names, and attachment URL patterns.",
    )
    spec_probe.add_argument("target", help="scope key or source:name=value")

    import_cmd = sub.add_parser(
        "import",
        help="load already-fetched files and existing rows",
        description=(
            "Bring already-fetched raw files and existing document rows into "
            "raw.source_record, harvest_item, and doc without a second active version."
        ),
    )
    import_cmd.add_argument("target", help="scope key or source:name=value")
    import_cmd.add_argument("--raw-dir", default=None, help="directory of already-fetched files, laid out as the spec import block says")
    import_cmd.add_argument("--from-database", action="store_true", help="link existing doc rows to harvest_item; do not write another version")
    import_cmd.add_argument("--file", default=None, help="one file already saved out of band, for a tabular_file spec")
    import_cmd.add_argument("--source-url", default=None, help="original URL of --file")
    import_cmd.add_argument(
        "--obtained-via",
        default=None,
        choices=["http_get", "browser_download", "manual"],
        help="how --file was obtained. browser_download is a real browser save, not a second client",
    )
    import_cmd.add_argument("--dry-run", action="store_true")

    backfill = sub.add_parser(
        "backfill",
        help="fill values the spec now declares onto rows already stored",
        description="Fill values the spec now declares onto rows already stored. No file is read.",
    )
    backfill_sub = backfill.add_subparsers(dest="backfill_cmd", required=True)
    backfill_currency = backfill_sub.add_parser(
        "currency",
        help="set price_currency from the spec on authorizations that have none",
        description="Set price_currency from the spec on current authorizations that have none.",
    )
    backfill_currency.add_argument("--scope", required=True, help="scope key or source:name=value")

    repair = sub.add_parser(
        "repair",
        help="restore rows a parse retired without reading them",
        description=(
            "Restore facts superseded by a parser version bump that did not read their file. "
            "A second run changes nothing."
        ),
    )
    repair_sub = repair.add_subparsers(dest="repair_cmd", required=True)
    repair_parses = repair_sub.add_parser(
        "parses",
        help="un-retire records stamped by a parse of a different file",
        description=(
            "Put back current facts for a file whose rows were all superseded while another "
            "file of the same source and record type is still current. Drop the parser version "
            "stamp on those rows so their own file can be read again."
        ),
    )
    repair_parses.add_argument("--dry-run", action="store_true")

    resolve = sub.add_parser(
        "resolve",
        help="merge parties that are the same organization",
        description="Collapse duplicate parties. Exact normalized names merge. A name resemblance stays queued.",
    )
    resolve_sub = resolve.add_subparsers(dest="resolve_cmd", required=True)
    resolve_parties = resolve_sub.add_parser(
        "parties",
        help="merge current parties that share a normalized name and at most one FRN",
        description=(
            "Supersede duplicate parties, move their identifiers and relationships, "
            "and record same_as. A second run changes nothing."
        ),
    )
    resolve_parties.add_argument("--scheme", default="fcc.frn", help="identifier scheme used to detect conflicting FRNs")
    resolve_parties.add_argument(
        "--batch-size",
        type=int,
        default=2000,
        help="commit after this many merges or review rows so a stopped run can resume",
    )
    resolve_parties.add_argument("--dry-run", action="store_true")
    resolve_parties.add_argument(
        "--withdraw-run",
        default=None,
        help="supersede queue:human rows recorded at or after this UTC timestamp, then resolve again",
    )

    schema = sub.add_parser(
        "schema",
        help="review a proposed table, column, view, or concept",
        description="Print the current schema and concepts, and the overlap with a proposed change.",
    )
    schema_sub = schema.add_subparsers(dest="schema_cmd", required=True)
    schema_review = schema_sub.add_parser(
        "review",
        help="print tables, concepts, and overlap candidates",
        description="Print tables, ontology concepts, extensions, and overlap candidates for a proposal.",
    )
    schema_review.add_argument("--proposal", default=None, help="YAML file: title, target, kind, change_size, why, alternatives, columns")
    schema_review.add_argument("--record", action="store_true", help="write ontology.schema_proposal and ontology.adr")
    schema_review.add_argument("--dry-run", action="store_true")
    crawl_portal.add_argument("--spec", required=True, help="scope key or source:name=value")
    crawl_portal.add_argument("--limit", type=int, default=None)
    crawl_portal.add_argument(
        "--recapture",
        default=None,
        help="text file of record ids to open again, one per line, including empty captures",
    )
    crawl_portal.add_argument("--dry-run", action="store_true")

    source = sub.add_parser(
        "source",
        help="discovery for an unfamiliar regulator",
        description="Record an evidence-backed inventory. The engine does not search and does not open a desktop browser.",
    )
    source_sub = source.add_subparsers(dest="source_cmd", required=True)
    source_discover = source_sub.add_parser(
        "discover",
        help="fetch orchestrator seeds and write one SourceDiscoverySpec per source",
        description=(
            "Open a discover workflow from seed URLs and queries. "
            "A block is a coverage gap and gate:access_block. "
            "The desktop browser rung is the orchestrator's import, obtained_via=browser_download."
        ),
    )
    source_discover.add_argument(
        "target",
        nargs="?",
        default=None,
        help="scope key for this discovery, for example jp.mic",
    )
    source_discover.add_argument(
        "--resume",
        default=None,
        help="continue this discover run id after saved-file imports; does not open a new run",
    )
    source_discover.add_argument(
        "--input", default=None, help="JSON file of jurisdiction, authority, queries, and seeds"
    )
    source_discover.add_argument("--seed", action="append", default=None, help="seed URL; repeatable")
    source_discover.add_argument(
        "--query", action="append", default=None, help="query the orchestrator used; repeatable"
    )
    source_discover.add_argument("--source-key", default=None, help="source key for seeds passed with --seed")
    source_discover.add_argument(
        "--authority", default=None, help="authority name when no --input file is given"
    )
    source_discover.add_argument(
        "--jurisdiction", default=None, help="jurisdiction code when no --input file is given"
    )
    source_discover.add_argument("--jurisdiction-name", default=None)
    source_discover.add_argument(
        "--max-sources", type=int, default=25, help="index fan-out cap; overflow is a gap"
    )
    source_discover.add_argument("--dry-run", action="store_true")
    source_import = source_sub.add_parser(
        "import-saved",
        help="store one file saved in a desktop browser on a discover run",
        description=(
            "Store one saved file as raw.fetch and raw.raw_object for its original URL. "
            "Clears that URL's host_challenged or blocked gap. The same URL and sha256 is a no-op. "
            "Then run regintel source discover --resume."
        ),
    )
    source_import.add_argument("target", help="discover run id, scope key, or source key")
    source_import.add_argument("--file", required=True, help="file saved in a normal browser")
    source_import.add_argument("--source-url", required=True, help="original URL of --file")
    source_import.add_argument(
        "--obtained-via",
        required=True,
        choices=["http_get", "browser_download", "manual"],
        help="how the file was saved. browser_download is a real browser save, not a second client",
    )

    agent = sub.add_parser(
        "agent",
        help="handoff questions for the orchestrator",
        description=(
            "Export pending agent questions and import answers. "
            "Handoff is the runtime when no grok binary and no XAI key are configured. "
            "The fixture runtime is for tests."
        ),
    )
    agent_sub = agent.add_subparsers(dest="agent_cmd", required=True)
    agent_pending = agent_sub.add_parser(
        "pending",
        help="write pending handoff questions as JSONL",
        description="One JSON object per line: request_id, kind, inputs, and output_schema.",
    )
    agent_pending.add_argument("--run", default=None, help="only questions for this discover run id")
    agent_pending.add_argument("--out", required=True, help="JSONL file to write")
    agent_answer = agent_sub.add_parser(
        "answer",
        help="import orchestrator answers and verify spans",
        description=(
            "Each line names request_id and the output. "
            "An award span must be an exact substring of the stored main text."
        ),
    )
    agent_answer.add_argument("--file", required=True, help="JSONL file of answers")

    fetch = sub.add_parser(
        "fetch",
        help="one guarded GET or Playwright download",
        description="Sample one URL. GET, then Playwright when live HTTP is on. A remaining block is not evaded.",
    )
    fetch_sub = fetch.add_subparsers(dest="fetch_cmd", required=True)
    fetch_get = fetch_sub.add_parser(
        "get",
        help="guarded GET of one URL for an existing source",
        description="GET one URL and store the bytes, or record a block. Does not open a desktop browser.",
    )
    fetch_get.add_argument("url")
    fetch_get.add_argument("--source", required=True, help="source key that already exists")
    fetch_get.add_argument("--dry-run", action="store_true")
    fetch_browser = fetch_sub.add_parser(
        "browser-download",
        help="Playwright download of one public URL",
        description="Headless, then headed under a private Xvfb when configured. Not a desktop browser.",
    )
    fetch_browser.add_argument("url")
    fetch_browser.add_argument("--source", required=True, help="source key that already exists")
    fetch_browser.add_argument("--dry-run", action="store_true")

    return parser


def _discover_input(args) -> dict:
    raw: dict = {}
    if args.input:
        from pathlib import Path

        raw = json.loads(Path(args.input).read_text(encoding="utf-8"))
    if args.seed:
        if not args.source_key or not args.authority or not args.jurisdiction:
            raise ValueError("--seed requires --source-key, --authority, and --jurisdiction")
        raw.setdefault("seeds", [])
        for url in args.seed:
            raw["seeds"].append(
                {
                    "basis": "inferred",
                    "role": "other",
                    "source_key": args.source_key,
                    "url": url,
                }
            )
    if args.query:
        raw.setdefault("queries", [])
        raw["queries"].extend(args.query)
    if args.authority:
        raw["authority_name"] = args.authority
    if args.jurisdiction:
        raw["jurisdiction_code"] = args.jurisdiction
    if args.jurisdiction_name:
        raw["jurisdiction_name"] = args.jurisdiction_name
    return raw


def _agent_handoff(session, settings, args) -> int:
    from regintel.agents.handoff import export_pending, import_answers

    if args.agent_cmd == "pending":
        count = export_pending(session, args.out, run_id=args.run)
        print(json.dumps({"ok": True, "pending": count, "out": args.out}))
        return 0
    payload = import_answers(session, settings, args.file)
    print(json.dumps(payload))
    return 0 if payload.get("ok") else 1


def _source_discover(session, settings, args) -> int:
    from uuid import UUID

    from regintel.db import first
    from regintel.workflow.discover import discover_reason, plan_discover, prepare_discover, render_inventory

    if args.source_cmd == "import-saved":
        return _source_import_saved(session, settings, args)
    if args.resume:
        return _source_resume(session, settings, args.resume)
    if not args.target:
        print(json.dumps({"ok": False, "reason": "invalid_input", "detail": "pass a target or --resume"}))
        return 1
    try:
        raw = _discover_input(args)
        if args.dry_run:
            payload = plan_discover(raw, max_sources=args.max_sources)
            print(json.dumps(payload, indent=2))
            return 0
        payload = prepare_discover(
            session,
            args.target,
            raw,
            operator=settings.operator,
            max_sources=args.max_sources,
        )
    except ValueError as exc:
        print(json.dumps({"ok": False, "reason": "invalid_input", "detail": str(exc)}))
        return 1
    session.commit()
    if not settings.live_http:
        payload = {
            **payload,
            "ok": False,
            "reason": "live_http_disabled",
            "status": "running",
            "state": "ACCEPTED",
        }
        print(json.dumps(payload, indent=2))
        return 1
    from regintel.runtime.worker import Worker

    Worker(settings).run_until_idle(session)
    run = first(
        session,
        "SELECT status, state FROM workflow.workflow_run WHERE run_id = :id",
        id=UUID(payload["run_id"]),
    )
    body = {
        "ok": run["status"] == "completed",
        "reason": discover_reason(run["status"], run["state"]),
        "run_id": payload["run_id"],
        "status": run["status"],
        "state": run["state"],
        "workflow_type": "discover",
        "inventory": render_inventory(session, UUID(payload["run_id"])),
    }
    print(json.dumps(body, indent=2))
    return 0 if body["ok"] else 1


def _source_resume(session, settings, run_id: str) -> int:
    from uuid import UUID

    from regintel.db import first
    from regintel.fetch.store import store_for
    from regintel.workflow.discover import execute_discover

    try:
        parsed = UUID(run_id)
    except ValueError:
        print(json.dumps({"ok": False, "reason": "invalid_run", "run_id": run_id}))
        return 1
    row = first(
        session,
        """
        SELECT run_id FROM workflow.workflow_run
         WHERE run_id = :id AND workflow_type = 'discover'
        """,
        id=parsed,
    )
    if row is None:
        print(json.dumps({"ok": False, "reason": "unknown_run", "run_id": run_id}))
        return 1
    transport = None
    browser = None
    delay = 0
    from regintel.agents.runtime import runtime_for

    agent = runtime_for(settings)
    if settings.live_http:
        from regintel.runtime.worker import Worker

        worker = Worker(settings)
        transport = worker.transport
        browser = worker.discover_browser or worker._discover_browser
        delay = worker.discover_host_delay_s
        agent = worker.agent
    result = execute_discover(
        session,
        parsed,
        transport=transport,
        store=store_for(settings),
        egress=settings.egress,
        operator=settings.operator,
        browser=browser,
        host_delay_s=delay,
        finish_stored=True,
        agent=agent,
    )
    print(json.dumps(result, indent=2, default=str))
    return 0 if result.get("ok") else 1


def _source_import_saved(session, settings, args) -> int:
    from regintel.fetch.store import store_for
    from regintel.workflow.saved_import import import_saved

    payload = import_saved(
        session,
        args.target,
        file=args.file,
        source_url=args.source_url,
        obtained_via=args.obtained_via,
        store=store_for(settings),
        egress=settings.egress,
        operator=settings.operator,
    )
    print(json.dumps(payload, indent=2, default=str))
    return 0 if payload.get("ok") else 1


def _fetch_sample(session, settings, args) -> int:
    if args.dry_run:
        print(
            json.dumps(
                {
                    "ok": True,
                    "dry_run": True,
                    "command": args.fetch_cmd,
                    "source": args.source,
                    "url": args.url,
                }
            )
        )
        return 0
    if not settings.live_http:
        print(
            json.dumps(
                {
                    "ok": False,
                    "reason": "live_http_disabled",
                    "source": args.source,
                    "url": args.url,
                }
            )
        )
        return 1
    from datetime import UTC, datetime

    from regintel.db import first
    from regintel.fetch.http import FetchResponse, httpx_transport
    from regintel.fetch.sample import response_from_download, take_sample
    from regintel.fetch.store import store_for

    row = first(session, "SELECT source_id FROM registry.source WHERE source_key = :key", key=args.source)
    if row is None:
        print(json.dumps({"ok": False, "reason": "unknown_source", "source": args.source}))
        return 1
    transport = httpx_transport
    if args.fetch_cmd == "browser-download":
        from regintel.fetch.browser import download_attempts

        def transport(url: str) -> FetchResponse:
            status, data, _challenge, _notes = download_attempts(url, settings.browser_mode)
            return response_from_download(url, int(status), data)

    try:
        result = take_sample(
            session,
            source_id=row["source_id"],
            source_key=args.source,
            url=args.url,
            transport=transport,
            store=store_for(settings),
            egress=settings.egress,
            fetched_at=datetime.now(UTC).replace(microsecond=0),
            browser=None,
            rung="browser" if args.fetch_cmd == "browser-download" else "http",
        )
    except Exception as exc:
        print(json.dumps({"ok": False, "reason": "browser_unavailable", "detail": type(exc).__name__}))
        return 1
    session.commit()
    payload = {
        "ok": result.outcome == "ok",
        "reason": result.reason,
        "outcome": result.outcome,
        "http_status": result.http_status,
        "sha256": result.sha256,
        "media_type": result.media_type,
        "url": result.url,
    }
    print(json.dumps(payload, indent=2))
    return 0 if payload["ok"] else 1


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.cmd == "tools":
        from regintel.cli.registry import tool_catalog

        print(json.dumps(tool_catalog(parser), indent=2))
        return 0
    settings = _settings(getattr(args, "fixtures", False))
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
        if args.cmd == "spec":
            from regintel.connectors.spec_check import probe_target, validate_target

            try:
                if args.spec_cmd == "validate":
                    payload = validate_target(args.target, settings)
                else:
                    payload = probe_target(args.target, settings, session=session)
            except KeyError as exc:
                print(json.dumps({"ok": False, "reason": str(exc)}))
                return 1
            print(json.dumps(payload, indent=2, default=str))
            return 0 if payload.get("ok") else 1
        if args.cmd == "import":
            from regintel.runtime.import_existing import import_existing

            payload = import_existing(
                session,
                args.target,
                settings=settings,
                raw_dir=args.raw_dir,
                from_database=bool(args.from_database),
                dry_run=bool(args.dry_run),
                file=args.file,
                source_url=args.source_url,
                obtained_via=args.obtained_via,
            )
            print(json.dumps(payload, indent=2, default=str))
            return 0 if payload.get("ok") else 1
        if args.cmd == "backfill":
            from regintel.ingest.tabular import backfill_declared_currency

            payload = backfill_declared_currency(session, args.scope, settings)
            print(json.dumps(payload, indent=2, default=str))
            return 0 if payload.get("ok") else 1
        if args.cmd == "repair":
            from regintel.ingest.repair import restore_retired_parses

            payload = restore_retired_parses(session, dry_run=bool(args.dry_run))
            print(json.dumps(payload, indent=2, default=str))
            return 0 if payload.get("ok") else 1
        if args.cmd == "resolve":
            from regintel.resolution.entities import resolve_parties
            from regintel.workflow.engine import audit

            withdraw_after = None
            if args.withdraw_run:
                raw = args.withdraw_run.replace("Z", "+00:00")
                withdraw_after = datetime.fromisoformat(raw)
                if withdraw_after.tzinfo is None:
                    withdraw_after = withdraw_after.replace(tzinfo=UTC)
            payload = resolve_parties(
                session,
                scheme=args.scheme,
                batch_size=args.batch_size,
                dry_run=bool(args.dry_run),
                commit=not bool(args.dry_run),
                withdraw_after=withdraw_after,
            )
            payload["ok"] = True
            payload["dry_run"] = bool(args.dry_run)
            if not args.dry_run:
                audit(
                    session,
                    "regintel",
                    "resolve.parties",
                    args.scheme,
                    {"merged": payload.get("merged", 0), "queued": payload.get("queued", 0)},
                )
            print(json.dumps(payload, indent=2, default=str))
            return 0
        if args.cmd == "schema":
            from pathlib import Path

            import yaml

            from regintel.validation.schema_review import review_schema

            proposal = None
            if args.proposal:
                proposal = yaml.safe_load(Path(args.proposal).read_text(encoding="utf-8"))
            payload = review_schema(session, proposal, record=bool(args.record) and not args.dry_run)
            payload["dry_run"] = bool(args.dry_run)
            print(json.dumps(payload, indent=2, default=str))
            return 0
        if args.cmd == "onboard":
            if args.approve_backfill:
                approver, _, reason = args.approve_backfill.partition("=")
                if not approver or not reason:
                    raise SystemExit("--approve-backfill must be approver=reason")
                from sqlalchemy import text

                from regintel.connectors.spec_loader import load_specs
                from regintel.runtime.onboard import _pilot_targets

                scopes = [args.target] if args.target else _pilot_targets(load_specs(settings.specs_dir))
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
                    limit=args.limit,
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
            from regintel.extract.service import (
                backfill_locators,
                extract_document,
                ocr_documents,
                parse_shard,
            )

            if args.extract_cmd == "run":
                payload = extract_document(session, settings, args.document, dry_run=args.dry_run)
            elif args.extract_cmd == "ocr":
                payload = ocr_documents(
                    session,
                    settings,
                    scope=args.scope,
                    dry_run=args.dry_run,
                    only_low_text=bool(args.only_low_text),
                    max_chars=args.max_chars,
                    per_minute=0 if args.dry_run else args.per_minute,
                    limit=args.limit,
                    shard=parse_shard(args.shard),
                    workers=args.workers,
                )
            else:
                payload = backfill_locators(session, scope=args.scope, dry_run=args.dry_run)
            print(json.dumps(payload, indent=2, default=str))
            return 0 if payload.get("ok", True) else 1
        if args.cmd == "harvest":
            from regintel.fetch.ledger import plan_scope
            from regintel.runtime.platform import seed_platform

            if args.harvest_cmd == "plan":
                payload = plan_scope(session, args.scope, args.url)
                print(json.dumps(payload, indent=2))
                return 0
            if not args.dry_run and not settings.live_http:
                print(json.dumps({"ok": False, "reason": "live_http_disabled"}))
                return 1
            from regintel.connectors.spec_loader import load_specs
            from regintel.fetch.harvest import run_harvest
            from regintel.fetch.http import httpx_transport

            platform = seed_platform(session, load_specs(settings.specs_dir))
            if args.source not in platform.sources:
                print(json.dumps({"ok": False, "reason": "unknown_source", "source": args.source}))
                return 1

            def _browser(url: str):
                from regintel.fetch.browser import download_attempts

                status, body, challenge, notes = download_attempts(url, settings.browser_mode)
                return status, body, challenge, notes

            payload = run_harvest(
                session,
                settings,
                args.scope,
                source_id=platform.sources[args.source],
                get=httpx_transport,
                browser=_browser,
                dry_run=args.dry_run,
                limit=args.limit,
            )
            print(json.dumps(payload, indent=2, default=str))
            return 0 if payload.get("ok", True) else 1
        if args.cmd == "ingest":
            from pathlib import Path

            from regintel.connectors.spec_loader import load_specs
            from regintel.ingest.documents import ingest_document_file
            from regintel.runtime.platform import seed_platform

            platform = seed_platform(session, load_specs(settings.specs_dir))
            if args.source not in platform.sources:
                print(json.dumps({"ok": False, "reason": "unknown_source"}))
                return 1
            payload = ingest_document_file(
                session,
                settings,
                item_id=args.item,
                path=Path(args.file),
                source_id=platform.sources[args.source],
                dry_run=args.dry_run,
            )
            print(json.dumps(payload, indent=2, default=str))
            return 0 if payload.get("ok") else 1
        if args.cmd == "audit":
            from regintel.validation.audit import apply_moves, audit_attachments, latest_audit

            if args.audit_cmd == "attachments":
                payload = audit_attachments(session, args.scope, dry_run=args.dry_run)
            else:
                if args.report:
                    from pathlib import Path

                    body = json.loads(Path(args.report).read_text(encoding="utf-8"))
                elif args.scope:
                    body = latest_audit(session, args.scope)
                    if body is None:
                        print(json.dumps({"ok": False, "reason": "no_audit", "scope": args.scope}))
                        return 1
                else:
                    print(json.dumps({"ok": False, "reason": "need_scope_or_report"}))
                    return 1
                payload = apply_moves(session, body, dry_run=args.dry_run)
            print(json.dumps(payload, indent=2, default=str))
            return 0 if payload.get("ok", True) else 1
        if args.cmd == "coverage":
            from regintel.validation.report import coverage_by_source, coverage_for_run

            try:
                if args.run:
                    payload = coverage_for_run(session, args.run, dry_run=args.dry_run)
                else:
                    payload = coverage_by_source(session)
            except ValueError as exc:
                print(json.dumps({"ok": False, "reason": str(exc)}))
                return 1
            print(json.dumps(payload, indent=2, default=str))
            return 0
        if args.cmd == "report":
            from regintel.validation.report import report_run

            try:
                payload = report_run(session, args.run, dry_run=args.dry_run)
            except ValueError as exc:
                print(json.dumps({"ok": False, "reason": str(exc)}))
                return 1
            print(json.dumps(payload, indent=2, default=str))
            return 0 if payload.get("ok") else 1
        if args.cmd == "crawl":
            from regintel.connectors.spec_loader import find_spec
            from regintel.connectors.templates.portal_crawl import icfs_profile, portal_plan

            try:
                spec = find_spec(args.spec)
            except KeyError as exc:
                print(json.dumps({"ok": False, "reason": "unknown_spec", "detail": str(exc)}))
                return 1
            if spec["fetch"]["template"] != "custom_plugin" and spec["fetch"].get("mode") != "browser":
                print(json.dumps({"ok": False, "reason": "unsupported_spec", "spec": args.spec}))
                return 1
            profile = icfs_profile(spec)
            if args.dry_run or not settings.live_http:
                payload = portal_plan(profile, limit=args.limit)
                if not args.dry_run and not settings.live_http:
                    payload = {"ok": False, "reason": "live_http_disabled", "plan": payload}
                print(json.dumps(payload, indent=2))
                return 0 if payload.get("ok") else 1
            recapture = None
            if args.recapture:
                from pathlib import Path

                recapture = [
                    line.strip()
                    for line in Path(args.recapture).read_text(encoding="utf-8").splitlines()
                    if line.strip() and not line.strip().startswith("#")
                ]
            result = onboard_target(
                session,
                args.spec,
                settings=settings,
                confirm_sample_backfill=True,
                limit=args.limit,
                recapture=recapture,
            )
            payload = {"ok": result.status == "completed", "status": result.status, "detail": result.detail}
            print(json.dumps(payload, indent=2, default=str))
            return 0 if payload["ok"] else 1
        if args.cmd == "agent":
            return _agent_handoff(session, settings, args)
        if args.cmd == "source":
            return _source_discover(session, settings, args)
        if args.cmd == "fetch":
            return _fetch_sample(session, settings, args)
        from regintel.search.fts import search_chunks

        question = args.question if args.cmd == "qa" else args.query
        payload = search_chunks(
            session,
            question,
            scope=getattr(args, "scope", None),
            limit=getattr(args, "limit", 10) or 10,
        )
        print(json.dumps(payload, indent=2, default=str))
        return 0 if payload.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
