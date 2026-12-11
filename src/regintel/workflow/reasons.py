"""A reason for one award, quoted from that award's own main text.

The agent sees the isolated text and the award name. A keyword hit is only a
hint in that prompt. The span is kept when it is a whitespace-normalised
substring of that text, at most 400 characters, and it does not cut a decimal
such as 2.6 GHz. Otherwise the award has no reason.
"""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit

_SPACE = re.compile(r"\s+")
_HEURISTICS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("licence-exempt", re.compile(r"licence[- ]exempt", re.I)),
    ("no auction", re.compile(r"\bno auction\b|\bnot an auction\b|\bnot auctioned\b", re.I)),
    ("awarded by beauty contest", re.compile(r"beauty contest", re.I)),
    ("withdrawn", re.compile(r"\bwithdrawn\b", re.I)),
    ("superseded", re.compile(r"\bsuperseded\b", re.I)),
    ("not yet awarded", re.compile(r"not yet awarded|yet to be awarded|has not been awarded", re.I)),
    ("future", re.compile(r"\bfuture award\b|\bexpected in 20\d\d\b", re.I)),
)
_DROP_TAGS = frozenset(
    {"script", "style", "noscript", "nav", "header", "footer", "aside", "template", "svg", "form"}
)
_VOID_TAGS = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
)
_ROLE_DROP = frozenset({"navigation", "banner", "contentinfo"})
_BLOCK_TAGS = frozenset({"div", "section"})
_HEADINGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
_COOKIE = re.compile(r"cookie|consent|onetrust|cookiebot", re.I)
_SITEWIDE = re.compile(r"site[-_ ]?wide|global[-_ ]?(?:footer|banner|nav)|skip[-_ ]?link|breadcrumb", re.I)
_GENERIC_LINK = re.compile(
    r"^(read more|find out more|more information|more|home|contact|contact us|search|privacy|"
    r"privacy policy|cookies?|skip to content|next|previous|back|download|pdf)$",
    re.I,
)
_FILE_SUFFIX = re.compile(r"\.(pdf|csv|zip|xlsx?|docx?)$", re.I)
_SPAN_LIMIT = 400
_BOILER_MIN = 40


def normalise(text: str) -> str:
    return _SPACE.sub(" ", text).strip()


def sentences(text: str) -> list[str]:
    """Split on . ! ? that end a sentence. A dot inside 2.6 is not a split."""
    parts: list[str] = []
    start = 0
    length = len(text)
    for index, char in enumerate(text):
        if char not in ".!?":
            continue
        if _decimal_dot(text, index):
            continue
        nxt = text[index + 1] if index + 1 < length else ""
        if nxt and not nxt.isspace():
            continue
        sentence = text[start : index + 1].strip()
        if sentence:
            parts.append(sentence)
        start = index + 1
    tail = text[start:].strip()
    if tail:
        parts.append(tail)
    return parts


def _decimal_dot(text: str, index: int) -> bool:
    if text[index] != ".":
        return False
    prev = text[index - 1] if index else ""
    nxt = text[index + 1] if index + 1 < len(text) else ""
    return prev.isdigit() and nxt.isdigit()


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
    return normalise(completed.stdout.decode("utf-8", "replace"))


def _kind(media: str | None) -> str:
    return (media or "").split(";", 1)[0].strip().lower()


def is_html(body: bytes, media: str | None) -> bool:
    kind = _kind(media)
    if kind == "application/pdf" or body.startswith(b"%PDF"):
        return False
    return "html" in kind or body.lstrip()[:1] == b"<"


def _is_pdf(body: bytes, media: str | None) -> bool:
    return _kind(media) == "application/pdf" or body.startswith(b"%PDF")


class _RegionParser(HTMLParser):
    """Keep main text and its links. Drop chrome, cookies, and site-wide blocks."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[dict] = []
        self.heading = ""
        self.mains: list[tuple[str, list[tuple[str, str]]]] = []
        self.roles: list[tuple[str, list[tuple[str, str]]]] = []
        self.articles: list[tuple[str, list[tuple[str, str]]]] = []
        self.blocks: list[tuple[str, list[tuple[str, str]]]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._start(tag, attrs)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "br" and self.stack and not self.stack[-1]["skip"]:
            self.stack[-1]["chunks"].append(" ")

    def handle_endtag(self, tag: str) -> None:
        self._pop(tag.lower())

    def handle_data(self, data: str) -> None:
        if self.stack and not self.stack[-1]["skip"] and data:
            self.stack[-1]["chunks"].append(data)

    def close(self) -> None:
        super().close()
        while self.stack:
            self._pop(self.stack[-1]["tag"])

    def _start(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in _VOID_TAGS:
            if tag == "br" and self.stack and not self.stack[-1]["skip"]:
                self.stack[-1]["chunks"].append(" ")
            return
        attr = {key.lower(): (value or "") for key, value in attrs}
        role = attr.get("role", "").lower().strip()
        blob = " ".join(f"{key} {value}" for key, value in attr.items())
        parent_skip = bool(self.stack and self.stack[-1]["skip"])
        skip = parent_skip or tag in _DROP_TAGS or role in _ROLE_DROP
        if not skip and (_COOKIE.search(blob) or _SITEWIDE.search(blob)):
            skip = True
        kind = ""
        if tag == "main":
            kind = "main"
        elif role == "main":
            kind = "role"
        elif tag == "article":
            kind = "article"
        self.stack.append(
            {
                "tag": tag,
                "skip": skip,
                "kind": kind,
                "href": attr.get("href", "") if tag == "a" else "",
                "chunks": [],
                "links": [],
            }
        )

    def _pop(self, tag: str) -> None:
        frame = None
        while self.stack:
            frame = self.stack.pop()
            if frame["tag"] == tag:
                break
        if frame is None:
            return
        self._finish(frame)

    def _finish(self, frame: dict) -> None:
        text = normalise(" ".join(frame["chunks"]))
        if frame["tag"] == "a" and not frame["skip"]:
            name = text
            if _GENERIC_LINK.match(name) and self.heading:
                name = self.heading
            href = str(frame.get("href") or "").strip()
            if name and href:
                frame["links"].append((name, href))
        if frame["skip"]:
            return
        if self.stack and not self.stack[-1]["skip"]:
            parent = self.stack[-1]
            if text:
                parent["chunks"].append(text)
            parent["links"].extend(frame["links"])
        links = list(frame["links"])
        region = (text, links)
        if frame["kind"] == "main" and text:
            self.mains.append(region)
        elif frame["kind"] == "role" and text:
            self.roles.append(region)
        elif frame["kind"] == "article" and text:
            self.articles.append(region)
        elif frame["tag"] in _BLOCK_TAGS and text:
            self.blocks.append(region)
        if frame["tag"] in _HEADINGS and text:
            self.heading = text

    def chosen(self) -> tuple[str, list[tuple[str, str]]]:
        if self.mains:
            return _join_regions(self.mains)
        if self.roles:
            return _join_regions(self.roles)
        if self.articles:
            return max(self.articles, key=lambda item: len(item[0]))
        if self.blocks:
            return max(self.blocks, key=lambda item: len(item[0]))
        return "", []


def _join_regions(regions: list[tuple[str, list[tuple[str, str]]]]) -> tuple[str, list[tuple[str, str]]]:
    texts = [text for text, _links in regions if text]
    links: list[tuple[str, str]] = []
    seen: set[str] = set()
    for _text, region_links in regions:
        for name, href in region_links:
            if href in seen:
                continue
            seen.add(href)
            links.append((name, href))
    return normalise(" ".join(texts)), links


def _html_main(body: bytes) -> tuple[str, list[tuple[str, str]]]:
    parser = _RegionParser()
    parser.feed(body.decode("utf-8", "replace"))
    parser.close()
    return parser.chosen()


def isolate_main(body: bytes, media: str | None) -> str:
    """Main content. PDF and plain text stay whole. HTML drops chrome first."""
    if _is_pdf(body, media):
        return pdf_text(body)
    if is_html(body, media):
        text, _links = _html_main(body)
        return text
    return normalise(body.decode("utf-8", "replace"))


def links_in_main(body: bytes, page_url: str) -> list[tuple[str, str]]:
    """Absolute links from the isolated region. Empty for a non-HTML body."""
    if not is_html(body, "text/html"):
        return []
    _text, links = _html_main(body)
    resolved: list[tuple[str, str]] = []
    seen: set[str] = set()
    for name, href in links:
        absolute = _resolve(page_url, href)
        if absolute is None or absolute in seen:
            continue
        seen.add(absolute)
        resolved.append((normalise(name), absolute))
    return resolved


def url_key(url: str) -> str:
    parts = urlsplit(url.strip())
    host = parts.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    path = parts.path.rstrip("/") or "/"
    if parts.query:
        return f"{host}{path}?{parts.query}"
    return f"{host}{path}"


def same_url(left: str, right: str) -> bool:
    return url_key(left) == url_key(right)


def _resolve(base: str, href: str) -> str | None:
    raw = href.strip()
    if not raw or raw.startswith(("#", "mailto:", "javascript:", "tel:")):
        return None
    absolute = urljoin(base, raw)
    if not absolute.startswith(("https://", "http://")):
        return None
    return absolute


def _host(url: str) -> str:
    host = urlsplit(url).netloc.lower()
    if host.startswith("www."):
        return host[4:]
    return host


def _is_file(url: str) -> bool:
    return bool(_FILE_SUFFIX.search(urlsplit(url).path))


def _award_link(index_url: str, href: str) -> bool:
    """An award page on the same host, under the spectrum awards path."""
    if _is_file(href) or same_url(href, index_url) or _host(href) != _host(index_url):
        return False
    path = urlsplit(href).path.lower()
    return "spectrum-awards" in path or "/spectrum/awards" in path


def is_spectrum_awards_index(url: str) -> bool:
    """The awards list itself, not an award page under that path."""
    path = urlsplit(url).path.rstrip("/").lower()
    return path.endswith("/spectrum-awards") or path.endswith("/spectrum/awards")


def awards_from_index(body: bytes, page_url: str) -> list[dict[str, str]]:
    """Award name and absolute link from the index main content."""
    awards: list[dict[str, str]] = []
    seen: set[str] = set()
    for name, href in links_in_main(body, page_url):
        if len(name) < 3 or _GENERIC_LINK.match(name) or not _award_link(page_url, href):
            continue
        key = url_key(href)
        if key in seen:
            continue
        seen.add(key)
        awards.append({"name": name, "url": href})
    return awards


def map_award_pages(
    awards: list[dict[str, str]],
    fetched: list[dict],
    bodies: dict[str, bytes],
) -> list[dict]:
    """Each award's own fetched pages: its link, plus documents that page links to."""
    by_key: dict[str, dict] = {}
    for row in fetched:
        by_key.setdefault(url_key(str(row["url"])), row)
    award_keys = {url_key(award["url"]) for award in awards}
    mapped: list[dict] = []
    for award in awards:
        pages: list[dict] = []
        seen: set[str] = set()
        primary = by_key.get(url_key(award["url"]))
        if primary is not None:
            pages.append(primary)
            seen.add(str(primary["url"]))
            raw = bodies.get(str(primary["url"]))
            if raw and is_html(raw, primary.get("media_type")):
                for _name, href in links_in_main(raw, str(primary["url"])):
                    if url_key(href) in award_keys or is_spectrum_awards_index(href):
                        continue
                    child = by_key.get(url_key(href))
                    if child is None or str(child["url"]) in seen:
                        continue
                    pages.append(child)
                    seen.add(str(child["url"]))
        mapped.append({"name": award["name"], "url": award["url"], "pages": pages})
    return mapped


def repeated_sentences(pages: list[tuple[str, str]]) -> dict[str, set[str]]:
    """Sentences that appear on three or more pages of one host."""
    by_host: dict[str, list[set[str]]] = {}
    for host, text in pages:
        found: set[str] = set()
        for sentence in sentences(text):
            clean = normalise(sentence)
            if len(clean) >= _BOILER_MIN:
                found.add(clean)
        by_host.setdefault(host, []).append(found)
    banned: dict[str, set[str]] = {}
    for host, groups in by_host.items():
        counts: dict[str, int] = {}
        for group in groups:
            for sentence in group:
                counts[sentence] = counts.get(sentence, 0) + 1
        banned[host] = {sentence for sentence, count in counts.items() if count >= 3}
    return banned


def drop_sentences(text: str, banned: set[str]) -> str:
    if not text or not banned:
        return normalise(text)
    kept = [sentence for sentence in sentences(text) if normalise(sentence) not in banned]
    return normalise(" ".join(kept))


def _bisects_decimal(page: str, start: int, end: int) -> bool:
    """True when the match cuts through a number such as 2.6."""
    if start >= 2 and page[start - 1] == "." and page[start - 2].isdigit() and page[start : start + 1].isdigit():
        return True
    if start > 0 and page[start - 1].isdigit() and page[start : start + 1] == ".":
        nxt = page[start + 1 : start + 2]
        if nxt.isdigit():
            return True
    if end < len(page) and page[end - 1].isdigit() and page[end : end + 1] == ".":
        nxt = page[end + 1 : end + 2]
        if nxt.isdigit():
            return True
    if end < len(page) and end >= 2 and page[end - 1] == "." and page[end - 2].isdigit() and page[end].isdigit():
        return True
    return False


def verify_span(span: str, text: str) -> str | None:
    """The span, whitespace-normalised, when it sits inside text and is at most 400 characters."""
    clean = normalise(span)
    page = normalise(text)
    if not clean or len(clean) > _SPAN_LIMIT:
        return None
    start = page.find(clean)
    while start != -1:
        end = start + len(clean)
        if not _bisects_decimal(page, start, end):
            return clean
        start = page.find(clean, start + 1)
    return None


def keyword_hints(text: str) -> list[str]:
    return [label for label, pattern in _HEURISTICS if pattern.search(text)]


def _basis(label: str, reason: str, span: str) -> str:
    """documented when the span itself states the reason. A paraphrase is inferred."""
    reason_n = normalise(reason).casefold()
    span_n = normalise(span).casefold()
    label_n = normalise(label).casefold()
    if reason_n and reason_n in span_n:
        return "documented"
    for name, pattern in _HEURISTICS:
        named = name.casefold()
        if pattern.search(span) and (named == label_n or named in reason_n):
            return "documented"
    return "inferred"


def _prompt(award_name: str, text: str) -> str:
    hints = keyword_hints(text)
    lines = [
        f"Award: {award_name}",
        "Read only the page text below. Do not search. WebFetch and WebSearch stay denied.",
        'Reply with JSON only: {"label": "...", "reason": "...", "span": "..."}.',
        "span must be copied exactly from the page text, at most 400 characters,",
        "and must not split a number such as 2.6 GHz.",
        "label is a short category. reason is one sentence on how this award was made,",
        "or why it has no winners-and-fees file.",
        'If the page text does not state a reason, reply {"label": null, "reason": null, "span": null}.',
    ]
    if hints:
        lines.append("Keyword hints, not reasons: " + "; ".join(hints) + ".")
    lines.append("")
    lines.append(text[:16000])
    return "\n".join(lines)


def _payload(completion_text: str) -> dict | None:
    start = completion_text.find("{")
    end = completion_text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        payload = json.loads(completion_text[start : end + 1])
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    return payload


def reason_for_award(text: str, award_name: str, *, session, agent) -> dict | None:
    """Ask the agent. None when the span is not in the text or the agent finds nothing.

    The return is {label, why, span, basis}. why is the agent's reason.
    """
    page = normalise(text)
    if not page or agent is None or session is None or not normalise(award_name):
        return None
    from regintel.agents.runtime import AgentTask

    completion = agent.complete(
        session,
        AgentTask(task="page_understanding", prompt=_prompt(award_name, page), agent="reasoning"),
    )
    if not completion.ok or not completion.text:
        return None
    payload = _payload(completion.text)
    if payload is None:
        return None
    label = payload.get("label")
    reason = payload.get("reason")
    span = payload.get("span")
    if not isinstance(label, str) or not isinstance(reason, str) or not isinstance(span, str):
        return None
    label = normalise(label)
    reason = normalise(reason)
    verified = verify_span(span, page)
    if not label or not reason or verified is None:
        return None
    return {
        "label": label[:120],
        "why": reason[:500],
        "span": verified,
        "basis": _basis(label, reason, verified),
    }


# Kept so a caller that still imports the old name fails closed instead of quoting chrome.
def reason_for(
    body: bytes,
    media: str | None,
    *,
    role: str,
    session=None,
    agent=None,
    url: str = "",
    award_name: str = "",
) -> dict | None:
    """Reason for one page. The index role is never a reason. There is no keyword fallback."""
    del url
    if role == "index":
        return None
    text = isolate_main(body, media)
    return reason_for_award(text, award_name or role, session=session, agent=agent)
