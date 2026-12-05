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

    qa = sub.add_parser("qa", help="answer from document_text_chunk via FixtureRunner")
    qa.add_argument("question")

    args = parser.parse_args(argv)
    settings = _settings(getattr(args, "fixtures", False) or args.cmd == "qa")
    engine = settings_engine(settings)
    with session_scope(engine) as session:
        if args.cmd == "onboard":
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
        from regintel.agents.runner import FixtureRunner

        _result, answer = FixtureRunner().answer_dockets(session, args.question)
        print(json.dumps(answer, indent=2))
        return 0 if answer.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
