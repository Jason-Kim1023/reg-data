"""Grok CLI contract, fixture audit rows, browser mode order, and notify sinks."""

from __future__ import annotations

import json
import os
import stat
from dataclasses import replace
from pathlib import Path

from sqlalchemy import text

from regintel.agents.notify import deliver_notice
from regintel.agents.runtime import (
    AgentTask,
    command_allowed,
    grok_argv,
    runtime_for,
)
from regintel.config import load_settings
from regintel.fetch.browser import browser_modes, download_attempts


def test_grok_argv_keeps_the_prompt_off_the_command_line():
    argv = grok_argv(
        binary="/usr/local/bin/grok",
        model="grok-4.6",
        working_dir="/tmp/regintel-agent",
        prompt_file="/tmp/regintel-agent/prompt.txt",
    )
    assert argv[:2] == ["/usr/local/bin/grok", "--no-auto-update"]
    assert "--prompt-file" in argv
    assert argv[argv.index("--max-turns") + 1] == "8"
    assert "--disallowed-tools" in argv
    assert "WebFetch,WebSearch" in argv
    denied = argv[argv.index("--disallowed-tools") + 1]
    assert "Bash" not in denied
    assert "--always-approve" not in argv
    assert "--yolo" not in argv
    assert "-p" not in argv
    joined = " ".join(argv)
    assert "prompt body" not in joined


def test_fake_grok_cli_is_limited_to_regintel_commands(db, tmp_path: Path):
    binary = tmp_path / "grok"
    binary.write_text(
        "#!/bin/sh\n"
        "printf '%s\\n' \"$@\" > \"$PWD/argv.txt\"\n"
        "printf '%s' '{\"text\":\"ok\"}'\n",
        encoding="utf-8",
    )
    binary.chmod(binary.stat().st_mode | stat.S_IEXEC)
    work = tmp_path / "work"
    work.mkdir()
    settings = replace(
        load_settings(),
        agent_runtime="grok_cli",
        grok_bin=str(binary),
        grok_timeout_s=10,
        object_store_url=f"file://{tmp_path / 'objects'}",
    )
    result = runtime_for(settings).complete(
        db,
        AgentTask(task="summary", prompt="Summarize the run.", working_dir=str(work)),
    )
    assert result.ok is True
    argv = (work / "argv.txt").read_text(encoding="utf-8").splitlines()
    assert argv[argv.index("--max-turns") + 1] != "1"
    denied = argv[argv.index("--disallowed-tools") + 1]
    assert denied == "WebFetch,WebSearch"
    prompt = (work / "prompt.txt").read_text(encoding="utf-8")
    assert "regintel search" in prompt
    assert prompt.endswith("Summarize the run.")
    assert command_allowed("regintel search --scope icfs.sat xylophone")
    assert command_allowed("regintel audit attachments --scope icfs.sat")
    assert command_allowed("regintel agent pending --out questions.jsonl")
    assert command_allowed("regintel agent answer --file answers.jsonl")
    assert command_allowed("curl https://example.test") is False
    assert command_allowed("bash -c regintel status") is False


def test_grok_cli_audits_prompt_and_output(db, tmp_path: Path):
    binary = tmp_path / "grok"
    binary.write_text(
        "#!/bin/sh\n"
        "printf '%s' '{\"text\":\"counted\",\"stopReason\":\"end_turn\","
        "\"usage\":{\"input_tokens\":4,\"output_tokens\":2}}'\n",
        encoding="utf-8",
    )
    binary.chmod(binary.stat().st_mode | stat.S_IEXEC)
    settings = replace(
        load_settings(),
        agent_runtime="grok_cli",
        grok_bin=str(binary),
        grok_model="grok-4.6",
        grok_timeout_s=10,
        object_store_url=f"file://{tmp_path / 'objects'}",
    )
    prompt = "Summarize the onboard. Do not browse."
    result = runtime_for(settings).complete(db, AgentTask(task="summary", prompt=prompt))
    assert result.ok is True
    assert result.text == "counted"
    assert result.tokens_in == 4
    assert result.tokens_out == 2
    run = db.execute(
        text(
            """
            SELECT runtime, exit_code, logs_sha256, tokens_in, tokens_out
              FROM audit.agent_run
             WHERE runtime = 'grok_cli'
             ORDER BY started_at DESC
             LIMIT 1
            """
        )
    ).mappings().one()
    assert run["exit_code"] == 0
    assert run["logs_sha256"] == result.output_sha256
    stored = json.loads((tmp_path / "objects" / run["logs_sha256"][:2] / run["logs_sha256"][2:4] / run["logs_sha256"]).read_text())
    assert stored["prompt"] == prompt
    assert stored["output"] == "counted"
    call = db.execute(
        text(
            """
            SELECT provider, model, prompt_hash, status, tokens_out
              FROM audit.llm_call
             ORDER BY llm_call_id DESC
             LIMIT 1
            """
        )
    ).mappings().one()
    assert call["provider"] == "xai"
    assert call["model"] == "grok-4.6"
    assert call["prompt_hash"] == result.prompt_hash
    assert call["status"] == "ok"
    assert call["tokens_out"] == 2


def test_grok_cli_rejects_unexpected_stdout(db, tmp_path: Path):
    binary = tmp_path / "grok"
    binary.write_text("#!/bin/sh\nprintf '%s' 'not-json'\n", encoding="utf-8")
    binary.chmod(binary.stat().st_mode | stat.S_IEXEC)
    settings = replace(
        load_settings(),
        agent_runtime="grok_cli",
        grok_bin=str(binary),
        object_store_url=f"file://{tmp_path / 'objects'}",
    )
    result = runtime_for(settings).complete(db, AgentTask(task="page_understanding", prompt="page"))
    assert result.ok is False
    assert result.error == "grok stdout was not the assumed JSON object"
    status = db.execute(text("SELECT status FROM audit.llm_call ORDER BY llm_call_id DESC LIMIT 1")).scalar()
    assert status == "error"


def test_fixture_runtime_audits_every_task(db):
    runtime = runtime_for(load_settings())
    assert runtime.runtime == "fixture"
    for task in (
        "schema_inference",
        "page_understanding",
        "extraction_fallback",
        "ontology_proposal",
        "summary",
        "discovery",
    ):
        result = runtime.complete(db, AgentTask(task=task, prompt=task))
        assert result.ok is True
        assert result.prompt_hash
    count = db.execute(text("SELECT count(*) FROM audit.llm_call WHERE provider = 'fixture'")).scalar()
    assert int(count) == 6


def test_handoff_is_the_default_without_a_live_runtime(monkeypatch):
    monkeypatch.delenv("AGENT_RUNTIME", raising=False)
    monkeypatch.delenv("XAI_API_KEY", raising=False)
    monkeypatch.delenv("REGINTEL_GROK_BIN", raising=False)
    monkeypatch.setattr("regintel.config.shutil.which", lambda _name: None)
    assert load_settings().agent_runtime == "handoff"


def test_missing_grok_hands_off_and_pytest_keeps_fixture(monkeypatch, tmp_path: Path):
    monkeypatch.delenv("XAI_API_KEY", raising=False)
    missing = str(tmp_path / "missing-grok")
    grok = replace(load_settings(), agent_runtime="grok_cli", grok_bin=missing)
    assert runtime_for(grok).runtime == "handoff"
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("REGINTEL_LIVE_HTTP", "1")
    live_fixture = replace(load_settings(), agent_runtime="fixture", grok_bin=missing, live_http=True)
    assert runtime_for(live_fixture).runtime == "handoff"
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "tests/test_agent_runtime.py::test (call)")
    assert runtime_for(live_fixture).runtime == "fixture"


def test_handoff_pending_is_one_row_and_a_bad_span_is_cached(db, tmp_path: Path):
    from regintel.agents.handoff import HandoffRuntime, export_pending, import_answers

    settings = replace(
        load_settings(),
        object_store_url=f"file://{tmp_path}/objects",
        agent_runtime="handoff",
    )
    agent = HandoffRuntime(settings)
    task = AgentTask(
        task="page_understanding",
        prompt="Award: 800 MHz\nThese frequencies are licence-exempt.",
        kind="award_reason",
        inputs={
            "award_name": "800 MHz",
            "main_text": "These frequencies are licence-exempt.",
            "hints": ["licence-exempt"],
        },
        run_id="run-1",
    )
    first = agent.complete(db, task)
    second = agent.complete(db, task)
    assert first.error == "pending"
    assert second.error == "pending"
    assert second.prompt_hash == first.prompt_hash
    count = db.execute(text("SELECT count(*) FROM audit.agent_run WHERE runtime = 'handoff'")).scalar()
    assert int(count) == 1
    out = tmp_path / "pending.jsonl"
    assert export_pending(db, out, run_id="run-1") == 1
    assert export_pending(db, tmp_path / "other.jsonl", run_id="run-2") == 0
    line = json.loads(out.read_text(encoding="utf-8").splitlines()[0])
    assert line["kind"] == "award_reason"
    assert line["inputs"]["award_name"] == "800 MHz"
    assert "licence-exempt" in line["inputs"]["main_text"]
    assert "explicit" in line["output_schema"]
    bad = tmp_path / "bad.jsonl"
    bad.write_text(
        json.dumps(
            {
                "request_id": line["request_id"],
                "label": "licence-exempt",
                "reason": "not on the page",
                "span": "this span was not on the page",
                "explicit": True,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    rejected = import_answers(db, settings, bad)
    assert rejected["ok"] is False
    assert rejected["applied"] == 0
    assert rejected["rejected"] == 1
    assert rejected["results"][0]["status"] == "span_unverified"
    assert rejected["results"][0]["detail"] == "span_unverified"
    still = db.execute(
        text("SELECT error, finished_at FROM audit.agent_run WHERE runtime = 'handoff'")
    ).mappings().one()
    assert still["error"] == "pending"
    assert still["finished_at"] is None
    assert export_pending(db, tmp_path / "still.jsonl", run_id="run-1") == 1
    third = agent.complete(db, task)
    assert third.ok is False
    assert third.error == "pending"
    assert int(db.execute(text("SELECT count(*) FROM audit.agent_run WHERE runtime = 'handoff'")).scalar()) == 1
    answer = tmp_path / "answer.jsonl"
    answer.write_text(
        json.dumps(
            {
                "request_id": line["request_id"],
                "label": "licence-exempt",
                "reason": "not sold as an auction",
                "span": "licence-exempt",
                "explicit": True,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    applied = import_answers(db, settings, answer)
    assert applied["ok"] is True
    assert applied["applied"] == 1
    assert applied["results"][0]["status"] == "accepted"
    assert applied["results"][0]["detail"] == "ok"
    again = import_answers(db, settings, answer)
    assert again["idempotent"] == 1
    assert export_pending(db, tmp_path / "later.jsonl", run_id="run-1") == 0
    done = agent.complete(db, task)
    assert done.ok is True
    assert "not sold as an auction" in done.text
    assert int(db.execute(text("SELECT count(*) FROM audit.agent_run WHERE runtime = 'handoff'")).scalar()) == 1


def test_a_null_answer_is_completed_and_a_bad_line_stays_pending(db, tmp_path: Path):
    from regintel.agents.handoff import HandoffRuntime, export_pending, import_answers

    settings = replace(
        load_settings(),
        object_store_url=f"file://{tmp_path}/objects",
        agent_runtime="handoff",
    )
    agent = HandoffRuntime(settings)
    task = AgentTask(
        task="page_understanding",
        prompt="Award: 800 MHz\nNo statement on this page.",
        kind="award_reason",
        inputs={"award_name": "800 MHz", "main_text": "No statement on this page.", "hints": []},
        run_id="run-null",
    )
    pending = agent.complete(db, task)
    assert pending.error == "pending"
    out = tmp_path / "pending.jsonl"
    assert export_pending(db, out, run_id="run-null") == 1
    line = json.loads(out.read_text(encoding="utf-8").splitlines()[0])
    broken = tmp_path / "broken.jsonl"
    broken.write_text("{not json}\n", encoding="utf-8")
    invalid = import_answers(db, settings, broken)
    assert invalid["ok"] is False
    assert invalid["results"][0]["status"] == "invalid_output"
    assert export_pending(db, tmp_path / "again.jsonl", run_id="run-null") == 1
    answer = tmp_path / "null.jsonl"
    answer.write_text(
        json.dumps({"request_id": line["request_id"], "label": None, "reason": None, "span": None}) + "\n",
        encoding="utf-8",
    )
    stored = import_answers(db, settings, answer)
    assert stored["ok"] is True
    assert stored["applied"] == 1
    assert stored["results"][0]["status"] == "null"
    row = db.execute(
        text(
            """
            SELECT r.error, c.status
              FROM audit.agent_run r
              JOIN audit.llm_call c ON c.prompt_hash = r.working_dir
             WHERE r.agent_run_id = CAST(:id AS uuid)
            """
        ),
        {"id": line["request_id"]},
    ).mappings().one()
    assert row["error"] is None
    assert row["status"] == "completed"
    assert export_pending(db, tmp_path / "later.jsonl", run_id="run-null") == 0
    done = agent.complete(db, task)
    assert done.ok is True
    assert done.error is None
    assert json.loads(done.text)["reason"] is None


def test_browser_mode_is_headless_unless_headed_is_configured(monkeypatch):
    assert browser_modes("headless") == ["headless"]
    assert browser_modes("headed") == ["headed"]
    assert browser_modes("headless_then_headed") == ["headless", "headed"]
    calls: list[bool] = []

    def fake_download(url: str, *, headless: bool):
        calls.append(headless)
        if headless:
            return 200, b"%PDF-1.4", None
        raise AssertionError("headed ran after a headless PDF")

    monkeypatch.setattr("regintel.fetch.browser.download_public_document", fake_download)
    status, body, _challenge, notes = download_attempts("https://www.fcc.gov/ecfs/document/1/1", "headless_then_headed")
    assert status == 200
    assert body.startswith(b"%PDF")
    assert calls == [True]
    assert [note["mode"] for note in notes] == ["headless"]


def test_headed_attempt_uses_a_private_display(monkeypatch):
    entered: list[str] = []

    class _Display:
        def __enter__(self):
            entered.append("xvfb")
            return ":99"

        def __exit__(self, *_args):
            return False

    def fake_download(url: str, *, headless: bool):
        assert headless is False
        return 403, b"denied", None

    monkeypatch.setattr("regintel.fetch.display.private_xvfb", lambda: _Display())
    monkeypatch.setattr("regintel.fetch.browser.download_public_document", fake_download)
    _status, _body, _challenge, notes = download_attempts("https://www.fcc.gov/ecfs/document/1/1", "headed")
    assert entered == ["xvfb"]
    assert notes == [{"mode": "headed", "status": 403, "challenge": None}]


def test_notify_sinks_are_log_file_webhook_or_email(tmp_path: Path, capsys):
    base = load_settings()
    log_settings = replace(base, notify_sink="log")
    assert deliver_notice(log_settings, {"scope_key": "ecfs.docket.23-320"}) == "log"
    assert "ecfs.docket.23-320" in capsys.readouterr().out

    path = tmp_path / "completion.jsonl"
    file_settings = replace(base, notify_sink="file", notify_file=str(path))
    assert deliver_notice(file_settings, {"scope_key": "icfs.sat"}) == "file"
    assert json.loads(path.read_text())["scope_key"] == "icfs.sat"

    posted: list[str] = []
    hook = replace(base, notify_sink="webhook", notify_url="https://example.test/hook")
    assert deliver_notice(hook, {"ok": True}, post=lambda url, notice: posted.append(url)) == "webhook"
    assert posted == ["https://example.test/hook"]

    sent: list[str] = []
    mail = replace(base, notify_sink="email", notify_email="ops@example.test", smtp_host="localhost")
    assert deliver_notice(mail, {"scope_key": "uls"}, send_email=lambda settings, notice: sent.append(settings.notify_email)) == "email"
    assert sent == ["ops@example.test"]
    assert os.environ.get("REGINTEL_NOTIFY_SINK", "log") in {"log", "file", "webhook", "email"}
