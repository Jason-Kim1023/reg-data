"""QA helper. Model steps go through regintel.agents.runtime, not this module.

`FixtureRunner.answer_dockets` is the chunk query behind `regintel qa`.
Schema inference, page understanding, extraction fallback, ontology proposals,
and summaries use `runtime_for` so production invokes the Grok CLI.
"""

from __future__ import annotations

from uuid import uuid4

from sqlalchemy.orm import Session

from regintel.contracts.artifacts import AgentRunRequest, AgentRunResult
from regintel.db import exec_
from regintel.search.qa import answer_from_chunks


class FixtureRunner:
    runtime = "fixture"

    def answer_dockets(self, session: Session, question: str) -> tuple[AgentRunResult, dict]:
        request = AgentRunRequest(
            agent="reasoning",
            agent_version="phase4",
            expected_artifact_type="CoverageReport",
            input_artifact_ids=(),
            working_dir=".",
            runtime="fixture",
        )
        # CoverageReport is a stand-in only for the request envelope; the answer is the chunk query.
        # The reasoning result is not stored as a CoverageReport.
        del request
        started = uuid4()
        answer = answer_from_chunks(session, question)
        exec_(
            session,
            """
            INSERT INTO audit.agent_run (
                agent_run_id, runtime, agent, agent_version, exit_code, duration_ms, started_at, finished_at
            ) VALUES (
                :id, 'fixture', 'reasoning', 'phase4', 0, 1, now(), now()
            )
            """,
            id=started,
        )
        result = AgentRunResult(
            request_fingerprint="fixture:qa:fcc-24-52",
            runtime="fixture",
            ok=bool(answer.get("ok")),
            artifact_id=None,
            exit_code=0,
            duration_ms=1,
            error=None if answer.get("ok") else "no chunk",
        )
        return result, answer


class XAIAPIRunner:
    runtime = "xai_api"

    def run(self, request: AgentRunRequest) -> AgentRunResult:
        raise NotImplementedError(
            "xAI API is not called from the fixture runtime. Set a key only for a live, opted-in run."
        )


class GrokCLIRunner:
    """Retained name. Call `runtime_for(settings).complete`, which runs the CLI."""

    runtime = "grok_cli"

    def run(self, request: AgentRunRequest) -> AgentRunResult:
        raise RuntimeError(
            "Use regintel.agents.runtime.runtime_for(settings).complete. "
            "The Grok CLI argv contract is documented on that module."
        )


def runner_for(name: str):
    if name == "fixture":
        return FixtureRunner()
    if name == "xai_api":
        return XAIAPIRunner()
    if name == "grok_cli":
        return GrokCLIRunner()
    raise KeyError(name)
