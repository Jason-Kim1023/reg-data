"""Capped live onboard of ECFS 23-320. Not part of CI.

Kills the worker after the first stored filings and starts another process.
A browser 403, CAPTCHA, or login wall is recorded as a gap. It is not evaded.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time

import pytest
from sqlalchemy import text

from regintel.db import settings_engine

pytestmark = pytest.mark.live

_RESUME = """
from sqlalchemy.orm import Session
from regintel.db import settings_engine
from regintel.runtime.worker import Worker

session = Session(settings_engine())
try:
    Worker(worker_id="live-2").run_until_idle(session, limit=500)
finally:
    session.close()
"""


def test_capped_ecfs_onboard_resumes_after_kill():
    key = os.environ.get("FCC_API_DATA_GOV_KEY", "")
    if not key or key == "DEMO_KEY":
        pytest.skip("FCC_API_DATA_GOV_KEY is not set")
    env = os.environ.copy()
    env.update(
        {
            "REGINTEL_LIVE_HTTP": "1",
            "REGINTEL_HISTORY_MODE": "full_history",
            "REGINTEL_ALLOW_DEMO_KEY": "0",
            "REGINTEL_BROWSER_MODE": "headless_then_headed",
            "AGENT_RUNTIME": "fixture",
            "REGINTEL_ECFS_MIN_INTERVAL_S": "7.2",
            "REGINTEL_WORKER_RETRY_S": "1",
        }
    )
    enqueue = subprocess.run(
        [
            sys.executable,
            "-m",
            "regintel.cli",
            "enqueue",
            "ecfs.docket.23-320",
            "--max-filings",
            "200",
            "--max-documents",
            "20",
        ],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert enqueue.returncode == 0, enqueue.stderr
    queued = json.loads(enqueue.stdout)
    worker = subprocess.Popen(
        [sys.executable, "-m", "regintel.cli", "worker", "--id", "live-1"],
        env=env,
    )
    engine = settings_engine()
    started = time.monotonic()
    loaded = 0
    try:
        while time.monotonic() - started < 600:
            with engine.connect() as conn:
                loaded = conn.execute(
                    text(
                        """
                        SELECT COALESCE(MAX(records_done), 0)
                          FROM workflow.backfill_checkpoint
                         WHERE scope_key = 'ecfs.docket.23-320'
                        """
                    )
                ).scalar_one()
            if int(loaded) > 0:
                break
            if worker.poll() is not None:
                break
            time.sleep(5)
    finally:
        worker.kill()
        worker.wait(timeout=30)
    assert int(loaded) > 0, "worker stored no filings before it was killed"
    driver = subprocess.run(
        [sys.executable, "-c", _RESUME],
        check=False,
        capture_output=True,
        text=True,
        env=env,
        timeout=3600,
    )
    assert driver.returncode == 0, driver.stderr
    with engine.connect() as conn:
        dupes = conn.execute(
            text(
                """
                SELECT count(*) FROM (
                    SELECT natural_key
                      FROM raw.source_record
                     WHERE record_type = 'filing'
                     GROUP BY natural_key
                    HAVING count(*) > 1
                ) d
                """
            )
        ).scalar_one()
        completion = conn.execute(
            text(
                """
                SELECT records_loaded, attachments, parked
                  FROM workflow.completion
                 WHERE run_id = :run
                """
            ),
            {"run": queued["run_id"]},
        ).mappings().one()
    assert int(dupes) == 0
    attachments = completion["attachments"]
    if isinstance(attachments, str):
        attachments = json.loads(attachments)
    assert int(completion["records_loaded"]) >= 1
    # Twenty extracted attachments, or an honest gap when the browser is blocked.
    assert attachments["downloaded"] == 20 or attachments["gaps"] > 0
