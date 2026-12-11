"""Pluggable agent runtime. Production invokes the Grok CLI when it is installed.

A box with no grok binary and no XAI key uses the handoff runtime: the question
is stored as a pending audit.agent_run and the orchestrator answers it.
CI uses the fixture.

Every model step (schema inference, page understanding, extraction fallback,
ontology proposals, summaries) goes through `AgentRuntime.complete`. The
worker does not call an assistant, a chat, or a second agent product.

Grok CLI contract, taken from the headless guide published at
https://docs.grok.com/build/cli/headless-scripting and the grok-build user
guide `14-headless-mode.md` (read 2026-12-06). The binary was not executed
in CI. Flags that the short docs page does not list are marked ASSUMED.

    {REGINTEL_GROK_BIN} --no-auto-update \\
        --cwd {workdir} \\
        -m {REGINTEL_GROK_MODEL} \\
        --output-format json \\
        --prompt-file {file} \\
        --max-turns 8 \\
        --disallowed-tools WebFetch,WebSearch

Documented on the short page: `--no-auto-update`, `-m` / `--model`,
`--cwd`, `--output-format json`. ASSUMED from the longer user guide, and
not re-checked against a binary: `--prompt-file` (so the prompt is not on
the command line), `--max-turns`, and `--disallowed-tools`.

ASSUMED output: one JSON object with `text`, `stopReason`, and
`usage.input_tokens` / `usage.output_tokens`. Any other stdout is stored
and the run is an error.

ASSUMED process status: exit 0 means the CLI finished the prompt. Any other
exit code is a failed run. The worker enforces the timeout itself; there is
no timeout flag in this contract.

Not passed, on purpose: `--always-approve`, `--yolo`, a custom user agent,
and the API key. Authentication is the VM user's existing `grok login` or
`XAI_API_KEY` in the environment, never an argv argument. WebFetch and
WebSearch stay denied. Bash is allowed only for the regintel commands in
`ALLOWED_REGINTEL`. `--max-turns 8` is enough to call those tools. The
`grok` binary was not installed on the machine that set this contract
(2026-12-07), so the flags were not re-checked against `--help`.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol
from uuid import UUID, uuid4

from sqlalchemy.orm import Session

from regintel.config import Settings
from regintel.db import exec_
from regintel.fetch.store import store_for
from regintel.ingest.canonical import ensure_raw_object

TASKS = (
    "schema_inference",
    "page_understanding",
    "extraction_fallback",
    "ontology_proposal",
    "summary",
    "discovery",
)

# Web tools stay denied. Bash is how a step runs an allow-listed regintel command.
_DENIED_TOOLS = "WebFetch,WebSearch"
_MAX_TURNS = "8"

# Worker Grok steps may call these commands and no others.
ALLOWED_REGINTEL = (
    "regintel tools",
    "regintel status",
    "regintel search",
    "regintel qa",
    "regintel coverage",
    "regintel report",
    "regintel audit attachments",
    "regintel audit apply-moves",
    "regintel harvest plan",
    "regintel harvest run",
    "regintel extract run",
    "regintel extract ocr",
    "regintel extract backfill-locators",
    "regintel crawl portal",
    "regintel ingest document",
    "regintel resolve parties",
    "regintel schema review",
    "regintel spec validate",
    "regintel spec probe",
    "regintel import",
    "regintel backfill currency",
    "regintel repair parses",
    "regintel source discover",
    "regintel source import-saved",
    "regintel fetch get",
    "regintel fetch browser-download",
    "regintel agent pending",
    "regintel agent answer",
)


def discovery_prompt(target: str) -> str:
    """Task text for the shared runtime. It does not name the answer key or the facts files as sources."""
    return (
        f"Discover sources for {target}. "
        "The orchestrator already supplied seed URLs and the queries on this run. "
        "Do not search. WebFetch and WebSearch stay denied. "
        "Skip playbooks/sources/fcc.md, playbooks/sources/ofcom.md, "
        "and docs/history/fcc_source_research.md. "
        "Do not read tests/golden/discovery/. "
        "Use regintel source discover. "
        "After a desktop-browser save, use regintel source import-saved and then "
        "regintel source discover --resume. "
        "When regintel agent pending writes questions, answer them with "
        "regintel agent answer and then regintel source discover --resume."
    )


def command_allowed(line: str) -> bool:
    """True when the line is exactly one allow-listed regintel command."""
    text = " ".join((line or "").strip().split())
    if not text:
        return False
    return any(text == command or text.startswith(command + " ") for command in ALLOWED_REGINTEL)


def allowlist_preamble() -> str:
    commands = "\n".join(f"- {command}" for command in ALLOWED_REGINTEL)
    return f"You may run only these commands, and no other shell command:\n{commands}\n\n"


@dataclass(frozen=True)
class AgentTask:
    task: str
    prompt: str
    agent: str = "reasoning"
    agent_version: str = "phase4"
    step_id: UUID | None = None
    timeout_s: int = 600
    working_dir: str = ""
    kind: str = ""
    inputs: dict[str, Any] | None = None
    run_id: str = ""


@dataclass(frozen=True)
class AgentCompletion:
    ok: bool
    text: str
    error: str | None
    exit_code: int | None
    duration_ms: int
    tokens_in: int | None
    tokens_out: int | None
    prompt_hash: str
    output_sha256: str | None


class AgentRuntime(Protocol):
    runtime: str

    def complete(self, session: Session, task: AgentTask) -> AgentCompletion: ...


def grok_argv(*, binary: str, model: str, working_dir: str, prompt_file: str) -> list[str]:
    """The argv above. The prompt is a file, not an argument."""
    return [
        binary,
        "--no-auto-update",
        "--cwd",
        working_dir,
        "-m",
        model,
        "--output-format",
        "json",
        "--prompt-file",
        prompt_file,
        "--max-turns",
        _MAX_TURNS,
        "--disallowed-tools",
        _DENIED_TOOLS,
    ]


def _prompt_hash(prompt: str) -> str:
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()


def _audit(
    session: Session,
    settings: Settings,
    task: AgentTask,
    *,
    runtime: str,
    model: str,
    provider: str,
    started_at_perf: float,
    exit_code: int | None,
    text: str,
    error: str | None,
    tokens_in: int | None,
    tokens_out: int | None,
    stdout: str,
) -> AgentCompletion:
    duration_ms = int((time.monotonic() - started_at_perf) * 1000)
    prompt_hash = _prompt_hash(task.prompt)
    blob = json.dumps(
        {"task": task.task, "prompt": task.prompt, "output": text, "stdout": stdout, "error": error},
        ensure_ascii=False,
    ).encode("utf-8")
    output_sha = None
    try:
        digest, uri = store_for(settings).put(blob, "application/json")
        ensure_raw_object(session, digest, uri, len(blob), "application/json")
        output_sha = digest
    except Exception:
        output_sha = None
    run_id = uuid4()
    exec_(
        session,
        """
        INSERT INTO audit.agent_run (
            agent_run_id, step_id, runtime, agent, agent_version, working_dir,
            timeout_seconds, exit_code, logs_sha256, tokens_in, tokens_out,
            duration_ms, error, started_at, finished_at
        ) VALUES (
            :id, :step, :runtime, :agent, :version, :workdir,
            :timeout, :exit_code, :logs, :tokens_in, :tokens_out,
            :duration, :error, now(), now()
        )
        """,
        id=run_id,
        step=task.step_id,
        runtime=runtime,
        agent=task.agent,
        version=task.agent_version,
        workdir=task.working_dir or None,
        timeout=task.timeout_s,
        exit_code=exit_code,
        logs=output_sha,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        duration=duration_ms,
        error=error,
    )
    status = "ok" if error is None else "error"
    exec_(
        session,
        """
        INSERT INTO audit.llm_call (
            provider, model, workflow_step_id, prompt_hash,
            tokens_in, tokens_out, latency_ms, status
        ) VALUES (
            :provider, :model, :step, :prompt_hash,
            :tokens_in, :tokens_out, :latency, :status
        )
        """,
        provider=provider,
        model=model,
        step=task.step_id,
        prompt_hash=prompt_hash,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        latency=duration_ms,
        status=status,
    )
    return AgentCompletion(
        ok=error is None,
        text=text,
        error=error,
        exit_code=exit_code,
        duration_ms=duration_ms,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        prompt_hash=prompt_hash,
        output_sha256=output_sha,
    )


def _check_task(task: AgentTask) -> None:
    if task.task not in TASKS:
        raise ValueError(f"unknown agent task {task.task}")


class FixtureRuntime:
    """Canned answers for CI. No subprocess and no network."""

    runtime = "fixture"
    _TEXT = {
        "schema_inference": "fixture schema inference",
        "page_understanding": "fixture page understanding",
        "extraction_fallback": "",
        "ontology_proposal": "fixture ontology proposal",
        "summary": "fixture summary",
        "discovery": "fixture discovery inventory",
    }

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def complete(self, session: Session, task: AgentTask) -> AgentCompletion:
        _check_task(task)
        text = self._TEXT[task.task]
        return _audit(
            session,
            self.settings,
            task,
            runtime="fixture",
            model="fixture",
            provider="fixture",
            started_at_perf=time.monotonic(),
            exit_code=0,
            text=text,
            error=None,
            tokens_in=None,
            tokens_out=None,
            stdout=text,
        )


class GrokCLIRuntime:
    """Subprocess backend. See the module docstring for the argv contract."""

    runtime = "grok_cli"

    def __init__(self, settings: Settings, *, run=None) -> None:
        self.settings = settings
        self._run = run or subprocess.run

    def complete(self, session: Session, task: AgentTask) -> AgentCompletion:
        _check_task(task)
        started = time.monotonic()
        timeout = task.timeout_s or self.settings.grok_timeout_s
        workdir = (
            Path(task.working_dir) if task.working_dir else Path(tempfile.mkdtemp(prefix="regintel-agent-"))
        )
        cleanup = not task.working_dir
        workdir.mkdir(parents=True, exist_ok=True)
        prompt_file = workdir / "prompt.txt"
        prompt_file.write_text(allowlist_preamble() + task.prompt, encoding="utf-8")
        argv = grok_argv(
            binary=self.settings.grok_bin,
            model=self.settings.grok_model,
            working_dir=str(workdir),
            prompt_file=str(prompt_file),
        )
        stdout = ""
        exit_code: int | None = None
        error: str | None = None
        text = ""
        tokens_in = None
        tokens_out = None
        try:
            completed = self._run(
                argv,
                cwd=str(workdir),
                env=None,
                capture_output=True,
                timeout=timeout,
                check=False,
            )
            exit_code = int(completed.returncode)
            stdout = completed.stdout.decode("utf-8", "replace")
            if exit_code != 0:
                error = f"grok exit {exit_code}"
            else:
                text, tokens_in, tokens_out, error = _parse_grok_json(stdout)
        except subprocess.TimeoutExpired as exc:
            exit_code = None
            stdout = (exc.stdout or b"").decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else ""
            error = "grok timeout"
        finally:
            if cleanup:
                prompt_file.unlink(missing_ok=True)
                try:
                    workdir.rmdir()
                except OSError:
                    pass
        return _audit(
            session,
            self.settings,
            task,
            runtime="grok_cli",
            model=self.settings.grok_model,
            provider="xai",
            started_at_perf=started,
            exit_code=exit_code,
            text=text,
            error=error,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            stdout=stdout,
        )


def _parse_grok_json(stdout: str) -> tuple[str, int | None, int | None, str | None]:
    """ASSUMED shape: {text, usage.input_tokens, usage.output_tokens}."""
    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError:
        return "", None, None, "grok stdout was not the assumed JSON object"
    if not isinstance(payload, dict) or "text" not in payload:
        return "", None, None, "grok JSON has no text field"
    usage = payload.get("usage") or {}
    if not isinstance(usage, dict):
        usage = {}
    tokens_in = usage.get("input_tokens")
    tokens_out = usage.get("output_tokens")
    return str(payload.get("text") or ""), _int_or_none(tokens_in), _int_or_none(tokens_out), None


def _int_or_none(value: object) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    return None


def grok_available(settings: Settings) -> bool:
    """True when the Grok CLI binary is present or an XAI key is set."""
    if os.environ.get("XAI_API_KEY", "").strip():
        return True
    binary = settings.grok_bin
    return bool(binary and (Path(binary).is_file() or shutil.which(binary)))


def _fixture_runtime_requested() -> bool:
    """Fixture answers stay in pytest and in a process that is not on live HTTP."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return True
    return os.environ.get("REGINTEL_LIVE_HTTP", "0") != "1"


def runtime_for(settings: Settings) -> AgentRuntime:
    """The runtime that can actually run. Handoff is the default without one."""
    name = settings.agent_runtime
    if name == "fixture" and _fixture_runtime_requested():
        return FixtureRuntime(settings)
    if name == "grok_cli" and grok_available(settings):
        return GrokCLIRuntime(settings)
    if name == "xai_api":
        raise RuntimeError("AGENT_RUNTIME=xai_api is not the production path. The VM runs grok_cli.")
    if name in {"fixture", "handoff", "grok_cli"}:
        from regintel.agents.handoff import HandoffRuntime

        return HandoffRuntime(settings)
    raise KeyError(name)
