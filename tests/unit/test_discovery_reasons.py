"""Reasons come from a span that is actually in the page."""

from regintel.agents.runtime import AgentCompletion
from regintel.workflow.reasons import reason_for


class _Agent:
    def __init__(self, text: str) -> None:
        self.text = text

    def complete(self, session, task):
        del session, task
        return AgentCompletion(
            ok=True,
            text=self.text,
            error=None,
            exit_code=0,
            duration_ms=1,
            tokens_in=None,
            tokens_out=None,
            prompt_hash="abc",
            output_sha256=None,
        )


def test_licence_exempt_quotes_the_sentence():
    body = b"<html><p>These frequencies are licence-exempt and are not sold.</p></html>"
    found = reason_for(body, "text/html", role="index_item")
    assert found is not None
    assert found["why"] == "licence-exempt"
    assert found["basis"] == "inferred"
    assert found["span"] in "These frequencies are licence-exempt and are not sold."
    assert "licence-exempt" in found["span"]


def test_a_quoted_sentence_is_documented():
    body = (
        b"<html><p>The annual report names the winner and does not state the fee for this award.</p></html>"
    )
    found = reason_for(body, "text/html", role="index_item")
    assert found is not None
    assert found["basis"] == "documented"
    assert found["why"] == found["span"]
    assert "does not state the fee" in found["span"]


def test_no_reason_is_invented_without_a_span():
    body = b"<html>listed</html>"
    assert reason_for(body, "text/html", role="index_item") is None
    invented = reason_for(
        b"<html>fee unpublished today</html>",
        "text/html",
        role="index_item",
        session=object(),
        agent=_Agent('{"reason": "no fee", "span": "this span was not on the page"}'),
    )
    assert invented is None


def test_agent_reason_is_kept_only_when_the_span_is_on_the_page():
    found = reason_for(
        b"<html>fee unpublished today</html>",
        "text/html",
        role="index_item",
        session=object(),
        agent=_Agent('{"reason": "no fee", "span": "fee unpublished today"}'),
    )
    assert found == {"why": "no fee", "span": "fee unpublished today", "basis": "inferred"}
