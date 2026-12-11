"""A short reason for a fetched award page, only when the page text contains the span."""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
from html import unescape
from pathlib import Path

_TAG_BLOCK = re.compile(r"(?is)<(script|style).*?>.*?</\1>")
_TAGS = re.compile(r"(?s)<[^>]+>")
_SPACE = re.compile(r"\s+")
_BOILER = re.compile(
    r"cookie|javascript|privacy policy|skip to|all rights reserved|subscribe|enable javascript",
    re.I,
)
_HEURISTICS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("licence-exempt", re.compile(r"licence[- ]exempt", re.I)),
    ("no auction", re.compile(r"\bno auction\b|\bnot an auction\b|\bnot auctioned\b", re.I)),
    ("awarded by beauty contest", re.compile(r"beauty contest", re.I)),
    ("withdrawn", re.compile(r"\bwithdrawn\b", re.I)),
    ("superseded", re.compile(r"\bsuperseded\b", re.I)),
    ("not yet awarded", re.compile(r"not yet awarded|yet to be awarded|has not been awarded", re.I)),
    ("future", re.compile(r"\bfuture award\b|\bexpected in 20\d\d\b", re.I)),
)
_AWARD_ROLES = frozenset({"index_item", "other"})


def html_text(body: bytes) -> str:
    raw = body.decode("utf-8", "replace")
    raw = _TAG_BLOCK.sub(" ", raw)
    raw = _TAGS.sub(" ", raw)
    return _SPACE.sub(" ", unescape(raw)).strip()


def pdf_text(body: bytes) -> str:
    """Text from pdftotext. An empty string when the tool is missing or the file is not a PDF."""
    if not body.startswith(b"%PDF"):
        return ""
    try:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "page.pdf"
            path.write_bytes(body)
            completed = subprocess.run(
                ["pdftotext", "-layout", str(path), "-"],
                capture_output=True,
                timeout=30,
                check=False,
            )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if completed.returncode != 0:
        return ""
    return _SPACE.sub(" ", completed.stdout.decode("utf-8", "replace")).strip()


def page_text(body: bytes, media: str | None) -> str:
    kind = (media or "").split(";", 1)[0].strip().lower()
    if kind == "application/pdf" or body.startswith(b"%PDF"):
        return pdf_text(body)
    if "html" in kind or body.lstrip()[:1] == b"<":
        return html_text(body)
    return _SPACE.sub(" ", body.decode("utf-8", "replace")).strip()


def _sentence(text: str, start: int, end: int) -> str:
    left = 0
    for mark in (".", "!", "?"):
        found = text.rfind(mark, 0, start)
        if found >= left:
            left = found + 1
    right = len(text)
    for mark in (".", "!", "?"):
        found = text.find(mark, end)
        if found != -1 and found + 1 < right:
            right = found + 1
    span = text[left:right].strip()
    if span and span in text:
        return span
    raw = text[start:end].strip()
    return raw if raw and raw in text else ""


def _distinctive_sentence(text: str) -> str | None:
    for part in re.split(r"(?<=[.!?])\s+", text):
        sentence = part.strip()
        if len(sentence) < 40 or len(sentence) > 220:
            continue
        if _BOILER.search(sentence):
            continue
        if sentence in text:
            return sentence
    return None


def _from_agent(session, agent, text: str) -> tuple[str, str] | None:
    from regintel.agents.runtime import AgentTask

    prompt = (
        "Quote one short reason this page gives for the award or source. "
        'Reply with JSON only: {"reason": "...", "span": "..."}. '
        "span must be copied exactly from the page text. "
        'If the page does not support a reason, reply {"reason": null, "span": null}.\n\n'
        + text[:6000]
    )
    completion = agent.complete(
        session,
        AgentTask(task="page_understanding", prompt=prompt, agent="reasoning"),
    )
    if not completion.ok or not completion.text:
        return None
    start = completion.text.find("{")
    end = completion.text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        payload = json.loads(completion.text[start : end + 1])
    except json.JSONDecodeError:
        return None
    reason = payload.get("reason")
    span = payload.get("span")
    if not isinstance(reason, str) or not isinstance(span, str):
        return None
    reason = _SPACE.sub(" ", reason).strip()
    span = _SPACE.sub(" ", span).strip()
    if not reason or not span or span not in text:
        return None
    return reason[:240], span[:500]


def reason_for(
    body: bytes,
    media: str | None,
    *,
    role: str,
    session=None,
    agent=None,
    url: str = "",
) -> dict | None:
    """A reason and the verbatim span it quotes. None when the page does not contain one.

    `url` is unused. It is accepted so a caller can log which page was read without
    putting that URL into the quoted span.
    """
    del url
    text = page_text(body, media)
    if not text:
        return None
    for label, pattern in _HEURISTICS:
        match = pattern.search(text)
        if match is None:
            continue
        span = _sentence(text, match.start(), match.end())
        if not span or span not in text:
            continue
        return {"why": label, "span": span[:500], "basis": "inferred"}
    if role in _AWARD_ROLES:
        sentence = _distinctive_sentence(text)
        if sentence:
            return {"why": sentence, "span": sentence, "basis": "documented"}
    if agent is None or session is None or role not in _AWARD_ROLES or len(text) < 20:
        return None
    quoted = _from_agent(session, agent, text)
    if quoted is None:
        return None
    reason, span = quoted
    basis = "documented" if reason == span else "inferred"
    return {"why": reason, "span": span, "basis": basis}
