"""A reason for one award, quoted from that award's own main text.

The agent sees the isolated text and the award name. A keyword hit is only a
hint in that prompt. The span is kept when it is a whitespace-normalised
substring of that text, at most 400 characters, and it does not cut a decimal
such as 2.6 GHz. basis documented requires the agent to say the span states
the reason, and that span to pass this check. A keyword alone is inferred.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import tempfile
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit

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
_ROW_TAGS = frozenset({"tr", "li", "article"})
_COOKIE = re.compile(r"cookie|consent|onetrust|cookiebot", re.I)
_SITEWIDE = re.compile(r"site[-_ ]?wide|global[-_ ]?(?:footer|banner|nav)|skip[-_ ]?link|breadcrumb", re.I)
_RELATED_ATTR = re.compile(
    r"related[-_ ]?content|more[-_ ]?news|related[-_ ]?(?:articles?|news|links)|see[-_ ]also|teaser",
    re.I,
)
_RELATED_HEADING = re.compile(
    r"^(related content|related articles|related news|related links|more news|see also|"
    r"you (?:may|might) also like)$",
    re.I,
)
_GENERIC_LINK = re.compile(
    r"^(read more|find out more|more information|more|home|contact|contact us|search|privacy|"
    r"privacy policy|cookies?|skip to content|next|previous|back|download|pdf|completed|"
    r"in progress|view|here|click here|closed|open|ongoing|live|upcoming|consultation|"
    r"awarded|active|pending|current|future|available|historic|historical)$",
    re.I,
)
_TITLE_STOP = frozenset(
    {
        "a",
        "an",
        "and",
        "auction",
        "auctions",
        "award",
        "awards",
        "for",
        "in",
        "of",
        "on",
        "band",
        "consultation",
        "decision",
        "ghz",
        "information",
        "mhz",
        "notice",
        "results",
        "spectrum",
        "statement",
        "the",
        "to",
        "update",
        "with",
    }
)
_HOST_TOKENS = frozenset(
    {
        "gov",
        "htm",
        "html",
        "http",
        "https",
        "index",
        "main",
        "nationalarchives",
        "ofcom",
        "org",
        "pdf",
        "uk",
        "webarchive",
        "www",
    }
)
# Phrases and band tokens in one group are the same band. The table is the only
# special case; matching does not branch on a regulator.
_BAND_GROUPS: tuple[tuple[tuple[str, ...], frozenset[str]], ...] = (
    (("digital dividend", "ddr"), frozenset({"790-862mhz", "800mhz"})),
    (("third generation", "3g"), frozenset({"2100mhz"})),
)
_MATCH_MARGIN = 0.15
_TITLE_TAG = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_UNIT_BAND = re.compile(
    r"(\d+(?:\.\d+)?(?:\s*(?:,|and|to|/|-)\s*\d+(?:\.\d+)?)*)\s*(ghz|mhz)\b",
    re.I,
)
_BARE_RANGE = re.compile(r"\b(\d{3,5})\s*[-/]\s*(\d{3,5})\b")
_SLUG_DECIMAL = re.compile(r"((?:\d+\s+)+\d+)\s*(ghz|mhz)\b", re.I)
_ARCHIVE_HOSTS = frozenset({"webarchive.nationalarchives.gov.uk", "web.archive.org"})
_MATCH_MIN = 0.6
_NEWS_PATH = re.compile(
    r"/(?:news(?:-and-updates)?|press(?:-releases?)?|articles?)(?:/|$)",
    re.I,
)
REASON_DETAILS = frozenset({"not_reached", "pending", "invalid_output", "span_unverified", "agent_null"})
AWARD_REASON_SCHEMA = {
    "label": "string or null",
    "reason": "string or null",
    "span": (
        "string or null. An exact substring of inputs.main_text, at most 400 characters, "
        "that does not bisect a decimal."
    ),
    "explicit": "boolean. true only when the span itself states the reason. A keyword is not enough.",
}
AWARD_MATCH_SCHEMA = {
    "row_ids": "array of ids from inputs.rows, or null. Several ids are allowed when the page names each row.",
    "none": "boolean or null. true when the page is not one of the index rows.",
    "not_an_award": (
        "boolean or null. With none true, false means an award the index does not list "
        "and true means a related document."
    ),
    "evidence_span": (
        "string or null. An exact substring of the title, the URL, or inputs.main_text, "
        "at most 400 characters."
    ),
}
_TITLE_LIMIT = 300
_MATCH_TEXT = 1500
_HEADING_LINE = 100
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


def _pdf_command(body: bytes, argv: list[str]) -> str:
    if not body.startswith(b"%PDF"):
        return ""
    try:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "page.pdf"
            path.write_bytes(body)
            completed = subprocess.run(
                [*argv, str(path)],
                capture_output=True,
                timeout=30,
                check=False,
            )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if completed.returncode != 0:
        return ""
    return completed.stdout.decode("utf-8", "replace")


def pdf_text(body: bytes) -> str:
    """Text from pdftotext. An empty string when the tool is missing or the file is not a PDF."""
    return normalise(_pdf_raw_text(body))


def _pdf_metadata_title(body: bytes) -> str:
    for line in _pdf_command(body, ["pdfinfo"]).splitlines():
        if not line.lower().startswith("title:"):
            continue
        title = normalise(line.split(":", 1)[1])
        if title and title.casefold() not in {"untitled", "(none)"}:
            return title
    return ""


def _pdf_raw_text(body: bytes) -> str:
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
    return completed.stdout.decode("utf-8", "replace")


def heading_lines(text: str, *, limit: int = _TITLE_LIMIT) -> str:
    """The first short lines of extracted text, capped at `limit` characters."""
    chosen: list[str] = []
    for line in text.splitlines():
        clean = normalise(line)
        if not clean:
            continue
        if len(clean) > _HEADING_LINE:
            if chosen:
                break
            return clean[:limit]
        chosen.append(clean)
        if len(normalise(" ".join(chosen))) >= limit:
            break
    return normalise(" ".join(chosen))[:limit]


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
        self.first_heading = ""
        self.saw_main = False
        self.rows: list[dict] = []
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
        parent = self.stack[-1] if self.stack else None
        parent_skip = bool(parent and parent["skip"])
        parent_main = bool(parent and parent.get("in_main"))
        skip = parent_skip or bool(parent and parent.get("drop_rest")) or tag in _DROP_TAGS or role in _ROLE_DROP
        label = " ".join(attr.get(key, "") for key in ("class", "id", "aria-label"))
        if not skip and (_COOKIE.search(blob) or _SITEWIDE.search(blob) or _RELATED_ATTR.search(label)):
            skip = True
        kind = ""
        if tag == "main":
            kind = "main"
        elif role == "main":
            kind = "role"
        elif tag == "article":
            kind = "article"
        if kind in {"main", "role"}:
            self.saw_main = True
        self.stack.append(
            {
                "tag": tag,
                "skip": skip,
                "kind": kind,
                "in_main": parent_main or kind in {"main", "role"},
                "href": attr.get("href", "") if tag == "a" else "",
                "chunks": [],
                "links": [],
                "row_links": [],
                "row_heading": "",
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
            href = str(frame.get("href") or "").strip()
            if href:
                for ancestor in reversed(self.stack):
                    if ancestor["tag"] in _ROW_TAGS and not ancestor["skip"]:
                        ancestor["row_links"].append((text, href))
                        break
            name = text
            if _GENERIC_LINK.match(name) and self.heading:
                name = self.heading
            if name and href:
                frame["links"].append((name, href))
        if frame["tag"] in _ROW_TAGS and not frame["skip"]:
            self.rows.append(
                {
                    "in_main": bool(frame.get("in_main")),
                    "heading": frame.get("row_heading") or "",
                    "text": text,
                    "links": list(frame.get("row_links") or []),
                }
            )
        if frame["skip"]:
            return
        if frame["tag"] in _HEADINGS and _RELATED_HEADING.match(text) and self.stack:
            self.stack[-1]["drop_rest"] = True
            return
        if frame["tag"] in {"p", "article"} and text and _link_fraction(frame, text) <= 0.6 and self.stack:
            self.stack[-1]["saw_prose"] = True
        if frame["tag"] in {"ul", "ol"} and self.stack and self.stack[-1].get("saw_prose"):
            return
        if _teaser_card(frame, text) or _link_heavy(frame, text):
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
            if not self.first_heading and (frame.get("in_main") or not self.saw_main):
                self.first_heading = text
            for ancestor in reversed(self.stack):
                if ancestor["tag"] in _ROW_TAGS and not ancestor.get("row_heading"):
                    ancestor["row_heading"] = text
                    break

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


def _link_fraction(frame: dict, text: str) -> float:
    if not text:
        return 0.0
    link_len = sum(len(normalise(str(name))) for name, _href in frame.get("links") or [])
    return link_len / len(text)


def _link_heavy(frame: dict, text: str) -> bool:
    """A block whose words are mostly the link labels, or a link list after the article."""
    if frame["tag"] not in {"li", "ul", "ol", "div", "section", "aside"}:
        return False
    return bool(text) and _link_fraction(frame, text) > 0.6


def _teaser_card(frame: dict, text: str) -> bool:
    """A sibling card that is only a title and a link, not the award text."""
    if frame["tag"] not in {"div", "li", "article", "section"}:
        return False
    links = list(frame.get("links") or [])
    if len(links) != 1 or not text or len(text) > 180 or re.search(r"[.!?]", text):
        return False
    link_name = normalise(str(links[0][0]))
    if not link_name:
        return False
    remainder = normalise(re.sub(re.escape(link_name), " ", text, count=1))
    return len(remainder) <= 40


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


def _is_file(url: str) -> bool:
    return bool(_FILE_SUFFIX.search(urlsplit(url).path))


def _is_news(url: str) -> bool:
    return bool(_NEWS_PATH.search(urlsplit(url).path))


def archive_original(url: str) -> str | None:
    """The page a Wayback or National Archives URL captured. Empty for a live URL."""
    host = _site_host(url)
    if host not in _ARCHIVE_HOSTS and "wayback" not in host:
        return None
    found = list(re.finditer(r"https?://", url, re.I))
    if len(found) < 2:
        return None
    original = url[found[-1].start() :].split("#", 1)[0].strip()
    if not original.lower().startswith(("http://", "https://")):
        return None
    return original


def archive_fetch_order(url: str) -> list[str]:
    """Archive hosts are requested as https first. A live URL is unchanged."""
    host = _site_host(url)
    if host not in _ARCHIVE_HOSTS and "wayback" not in host:
        return [url]
    parts = urlsplit(url)
    if parts.scheme.lower() != "http":
        return [url]
    https = urlunsplit(("https", parts.netloc, parts.path, parts.query, ""))
    if https == url:
        return [url]
    return [https, url]


def _site_host(url: str) -> str:
    host = urlsplit(url).netloc.lower()
    if host.startswith("www."):
        return host[4:]
    return host


def _mhz_number(number: str, unit: str) -> str:
    value = float(number)
    if unit.lower() == "ghz":
        value *= 1000
    if abs(value - round(value)) < 1e-6:
        return str(int(round(value)))
    return f"{value:.1f}".rstrip("0").rstrip(".")


def _band_tokens(body: str, unit: str) -> set[str]:
    numbers = re.findall(r"\d+(?:\.\d+)?", body)
    if not numbers:
        return set()
    rendered = [_mhz_number(number, unit) for number in numbers]
    tokens = {f"{item}mhz" for item in rendered}
    if len(rendered) == 2 and re.search(r"\d\s*(?:-|to)\s*\d", body, re.I):
        tokens.add(f"{rendered[0]}-{rendered[1]}mhz")
    return tokens


def _join_slug_decimals(text: str) -> str:
    def repl(match: re.Match[str]) -> str:
        nums = re.findall(r"\d+", match.group(1))
        unit = match.group(2)
        if len(nums) < 2 or any(len(number) != 1 for number in nums):
            return match.group(0)
        paired: list[str] = []
        index = 0
        while index < len(nums):
            if index + 1 < len(nums):
                paired.append(f"{nums[index]}.{nums[index + 1]}")
                index += 2
            else:
                paired.append(nums[index])
                index += 1
        return " and ".join(paired) + " " + unit

    return _SLUG_DECIMAL.sub(repl, text)


def _url_leaf(url: str) -> str:
    """Last path segment. An archive URL uses the embedded original, not the archive host."""
    original = archive_original(url)
    path = urlsplit(original or url).path
    leaf = path.rstrip("/").rsplit("/", 1)[-1]
    leaf = re.sub(r"\.(?:html?|pdf)$", "", leaf, flags=re.I)
    return leaf.replace("-", " ").replace("_", " ")


def _apply_band_groups(text: str, tokens: set[str]) -> None:
    folded = text.casefold()
    for phrases, band_tokens in _BAND_GROUPS:
        mentioned = any(re.search(rf"\b{re.escape(phrase)}\b", folded) for phrase in phrases)
        if mentioned or tokens & band_tokens:
            tokens.update(band_tokens)


def award_tokens(value: str) -> set[str]:
    """Tokens from a title, or from a URL's last path segment. Host words are dropped."""
    raw = normalise(value)
    if not raw:
        return set()
    source = raw
    if raw.lower().startswith(("http://", "https://")):
        source = _join_slug_decimals(_url_leaf(raw))
    else:
        source = raw.casefold()
    tokens: set[str] = set()
    for number in re.findall(r"\d+\.\d+", source.casefold()):
        tokens.add(number)

    def take_band(match: re.Match[str]) -> str:
        tokens.update(_band_tokens(match.group(1), match.group(2)))
        return " "

    without_bands = _UNIT_BAND.sub(take_band, source.casefold())

    def take_bare(match: re.Match[str]) -> str:
        left = int(match.group(1))
        right = int(match.group(2))
        if 1900 <= left <= 2100 and 1900 <= right <= 2100:
            return match.group(0)
        tokens.add(f"{left}-{right}mhz")
        tokens.add(f"{left}mhz")
        tokens.add(f"{right}mhz")
        return " "

    without_ranges = _BARE_RANGE.sub(take_bare, without_bands)
    words = re.sub(r"[^a-z0-9]+", " ", without_ranges).split()
    for word in words:
        if word in _TITLE_STOP or word in _HOST_TOKENS:
            continue
        if word.isdigit() and len(word) < 3:
            continue
        if len(word) >= 2:
            tokens.add(word)
    _apply_band_groups(source, tokens)
    return tokens


def _band_set(tokens: set[str]) -> set[str]:
    return {token for token in tokens if token.endswith("mhz")}


def _pair_score(left: set[str], right: set[str]) -> float:
    """Intersection over union of band tokens and distinctive words."""
    union = left | right
    if not union:
        return 0.0
    return len(left & right) / len(union)


def award_row_id(url: str) -> str:
    """Stable id for one index row. Answers name these ids."""
    return hashlib.sha256(url_key(url).encode("utf-8")).hexdigest()[:16]


def page_title_text(body: bytes | None, media: str | None = None) -> str:
    """The H1 or document title. A PDF uses its metadata title, else the first heading lines."""
    if not body:
        return ""
    if _is_pdf(body, media):
        meta = _pdf_metadata_title(body)
        if meta:
            return meta[:_TITLE_LIMIT]
        return heading_lines(_pdf_raw_text(body))
    if not is_html(body, media or "text/html"):
        return heading_lines(body.decode("utf-8", "replace"))
    heading = page_heading(body)
    if heading:
        return heading[:_TITLE_LIMIT]
    match = _TITLE_TAG.search(body.decode("utf-8", "replace"))
    if not match:
        return ""
    return normalise(re.sub(r"\s+", " ", match.group(1)))[:_TITLE_LIMIT]


def page_heading(body: bytes) -> str:
    """First heading in the isolated region. Empty for a non-HTML body."""
    if not body or not is_html(body, "text/html"):
        return ""
    parser = _RegionParser()
    parser.feed(body.decode("utf-8", "replace"))
    parser.close()
    return parser.first_heading


def _index_rows(body: bytes) -> list[dict]:
    parser = _RegionParser()
    parser.feed(body.decode("utf-8", "replace"))
    parser.close()
    if parser.saw_main:
        return [row for row in parser.rows if row["in_main"]]
    return list(parser.rows)


def _row_title(heading: str, text: str, link_names: list[str]) -> str:
    clean_heading = normalise(heading)
    if len(clean_heading) >= 3 and not _GENERIC_LINK.match(clean_heading):
        return clean_heading
    for name in link_names:
        clean = normalise(name)
        if len(clean) >= 3 and not _GENERIC_LINK.match(clean):
            return clean
    remainder = text
    for name in link_names:
        clean = normalise(name)
        if clean and _GENERIC_LINK.match(clean):
            remainder = re.sub(rf"\b{re.escape(clean)}\b", " ", remainder, count=1, flags=re.I)
    remainder = normalise(remainder)
    if len(remainder) >= 3 and not _GENERIC_LINK.match(remainder):
        return remainder
    return ""


def _row_href(links: list[tuple[str, str]], page_url: str) -> str | None:
    usable: list[str] = []
    for _name, href in links:
        absolute = _resolve(page_url, href)
        if absolute is None or _is_news(absolute) or same_url(absolute, page_url):
            continue
        usable.append(absolute)
    pages = [href for href in usable if not _is_file(href)]
    chosen = pages or usable
    return chosen[0] if chosen else None


def is_spectrum_awards_index(url: str) -> bool:
    """The awards list itself, not an award page under that path."""
    path = urlsplit(url).path.rstrip("/").lower()
    return path.endswith("/spectrum-awards") or path.endswith("/spectrum/awards")


def awards_from_index(body: bytes, page_url: str) -> list[dict[str, str]]:
    """Award title and link from each table or list row. The title is not the link text Completed."""
    awards: list[dict[str, str]] = []
    seen: set[str] = set()
    for row in _index_rows(body):
        href = _row_href(row["links"], page_url)
        title = _row_title(row["heading"], row["text"], [name for name, _href in row["links"]])
        if href is None or len(title) < 3 or _GENERIC_LINK.match(title):
            continue
        key = url_key(href)
        if key in seen:
            continue
        seen.add(key)
        awards.append({"name": title, "url": href})
    return awards


def map_award_pages(
    awards: list[dict[str, str]],
    fetched: list[dict],
    bodies: dict[str, bytes],
    seeds: list[dict] | None = None,
    uncertain: list[dict] | None = None,
) -> list[dict]:
    """Each award's own page, plus a seeded page whose title wins by a clear band score."""
    by_key: dict[str, dict] = {}
    for row in fetched:
        by_key.setdefault(url_key(str(row["url"])), row)
    award_keys = {url_key(award["url"]) for award in awards}
    mapped: list[dict] = []
    for award in awards:
        pages: list[dict] = []
        seen: set[str] = set()
        primary = _page_for(award["url"], by_key)
        if primary is not None:
            pages.append(primary)
            seen.add(str(primary["url"]))
            raw = bodies.get(str(primary["url"]))
            if raw and is_html(raw, primary.get("media_type")):
                for _name, href in links_in_main(raw, str(primary["url"])):
                    if url_key(href) in award_keys or is_spectrum_awards_index(href) or _is_news(href):
                        continue
                    child = by_key.get(url_key(href))
                    if child is None or str(child["url"]) in seen:
                        continue
                    pages.append(child)
                    seen.add(str(child["url"]))
        mapped.append(
            {
                "id": award_row_id(award["url"]),
                "name": award["name"],
                "url": award["url"],
                "pages": pages,
            }
        )
    if seeds:
        _attach_seeds(mapped, seeds, by_key, bodies, uncertain)
    return mapped


def _page_for(url: str, by_key: dict[str, dict]) -> dict | None:
    direct = by_key.get(url_key(url))
    if direct is not None:
        return direct
    target = url_key(url)
    for row in by_key.values():
        original = archive_original(str(row["url"]))
        if original and url_key(original) == target:
            return row
    return None


def matching_fetch(url: str, fetched: list[dict]) -> dict | None:
    """The fetch of this URL, or a Wayback copy whose embedded original is this URL."""
    by_key: dict[str, dict] = {}
    for row in fetched:
        by_key.setdefault(url_key(str(row["url"])), row)
    return _page_for(url, by_key)


def _index_awards(mapped: list[dict]) -> list[dict]:
    """Seed matching ignores pages that were themselves unmatched seeds."""
    return [award for award in mapped if not award.get("index_unlisted")]


def _scored_rows(rows: list[dict], title: str) -> list[dict]:
    title_tokens = award_tokens(title)
    scored: list[dict] = []
    for award in rows:
        name_tokens = award_tokens(str(award["name"]))
        score = _pair_score(title_tokens, name_tokens)
        scored.append(
            {
                "id": str(award.get("id") or award_row_id(str(award["url"]))),
                "title": str(award["name"]),
                "link": str(award["url"]),
                "score": round(score, 4),
                "shared_band": bool(_band_set(title_tokens) & _band_set(name_tokens)),
                "award": award,
            }
        )
    scored.sort(key=lambda item: (-float(item["score"]), str(item["id"])))
    best = float(scored[0]["score"]) if scored else 0.0
    for item in scored:
        item["candidate"] = float(item["score"]) > 0 and best - float(item["score"]) < _MATCH_MARGIN
    return scored


def _confident_award(scored: list[dict]) -> dict | None:
    """One row, and only when it leads by the margin and shares a band token."""
    if not scored:
        return None
    best = scored[0]
    second = float(scored[1]["score"]) if len(scored) > 1 else 0.0
    if (
        float(best["score"]) >= _MATCH_MIN
        and float(best["score"]) - second >= _MATCH_MARGIN
        and best["shared_band"]
    ):
        award = best.get("award")
        return award if isinstance(award, dict) else None
    return None


def _add_page(award: dict, page: dict) -> None:
    if str(page["url"]) not in {str(item["url"]) for item in award["pages"]}:
        award["pages"].append(page)


def _question_rows(scored: list[dict]) -> list[dict]:
    rows = [
        {
            "id": item["id"],
            "title": item["title"],
            "link": item["link"],
            "score": item["score"],
            "candidate": item["candidate"],
        }
        for item in scored
    ]
    rows.sort(key=lambda item: str(item["id"]))
    return rows


def _attach_seeds(
    mapped: list[dict],
    seeds: list[dict],
    by_key: dict[str, dict],
    bodies: dict[str, bytes],
    uncertain: list[dict] | None = None,
) -> None:
    rows = _index_awards(mapped)
    owned = {str(page["url"]) for award in rows for page in award["pages"]}
    for seed in seeds:
        url = str(seed.get("url") or "")
        role = str(seed.get("role") or "")
        if not url or role == "index" or is_spectrum_awards_index(url):
            continue
        row = _page_for(url, by_key)
        if row is None or str(row["url"]) in owned:
            continue
        body = bodies.get(str(row["url"]))
        media = row.get("media_type")
        title = page_title_text(body, str(media) if media else None)
        text = isolate_main(body, str(media) if media else None) if body else ""
        scored = _scored_rows(rows, title)
        winner = _confident_award(scored)
        if winner is not None:
            _add_page(winner, row)
            owned.add(str(row["url"]))
            continue
        if uncertain is None:
            continue
        uncertain.append(
            {
                "url": str(row["url"]),
                "title": title,
                "url_leaf": _url_leaf(str(row["url"])),
                "main_text": text[:_MATCH_TEXT],
                "page": row,
                "rows": _question_rows(scored),
            }
        )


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


def _prompt(award_name: str, text: str) -> str:
    hints = keyword_hints(text)
    lines = [
        f"Award: {award_name}",
        "Read only the page text below. Do not search. WebFetch and WebSearch stay denied.",
        'Reply with JSON only: {"label": "...", "reason": "...", "span": "...", "explicit": false}.',
        "span must be copied exactly from the page text, at most 400 characters,",
        "and must not split a number such as 2.6 GHz.",
        "explicit is true only when that span itself states the reason. A keyword is not enough.",
        "label is a short category. reason is one sentence on how this award was made,",
        "or why it has no winners-and-fees file.",
        'If the page text does not state a reason, reply {"label": null, "reason": null, "span": null, "explicit": false}.',
    ]
    if hints:
        lines.append("Keyword hints, not reasons: " + "; ".join(hints) + ".")
    lines.append("")
    lines.append(text)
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


def _fail(detail: str) -> dict[str, str]:
    if detail not in REASON_DETAILS:
        detail = "invalid_output"
    return {"detail": detail}


def classify_reason_output(output: dict, main_text: str) -> dict:
    """{label, why, span, basis} when the span verifies. Otherwise {detail}."""
    if not isinstance(output, dict):
        return _fail("invalid_output")
    label = output.get("label")
    reason = output.get("reason")
    span = output.get("span")
    explicit = output.get("explicit", False)
    if not isinstance(explicit, bool):
        explicit = False
    if reason is None or span is None:
        return _fail("agent_null")
    if not isinstance(reason, str) or not isinstance(span, str) or (label is not None and not isinstance(label, str)):
        return _fail("invalid_output")
    reason_n = normalise(reason)
    if not reason_n:
        return _fail("agent_null")
    verified = verify_span(span, main_text)
    if verified is None:
        return _fail("span_unverified")
    label_n = normalise(label or "") or "reason"
    return {
        "label": label_n[:120],
        "why": reason_n[:500],
        "span": verified,
        "basis": "documented" if explicit else "inferred",
    }


def match_corpus(inputs: dict) -> str:
    """The title, URL, path leaf, and main text a match span is checked against."""
    parts = [
        str(inputs.get("title") or ""),
        str(inputs.get("url") or ""),
        str(inputs.get("url_leaf") or ""),
        str(inputs.get("main_text") or ""),
    ]
    return "\n".join(part for part in parts if part)


def classify_match_output(output: dict, inputs: dict) -> dict:
    """A verified choice of rows, a none decision, or {detail}."""
    if not isinstance(output, dict):
        return _fail("invalid_output")
    rows = inputs.get("rows") if isinstance(inputs.get("rows"), list) else []
    allowed = {str(row.get("id")) for row in rows if isinstance(row, dict) and row.get("id")}
    none = output.get("none")
    not_an_award = output.get("not_an_award")
    row_ids = output.get("row_ids")
    span = output.get("evidence_span")
    if none is None and not row_ids and span is None:
        return _fail("agent_null")
    if not isinstance(span, str):
        return _fail("invalid_output")
    verified = verify_span(span, match_corpus(inputs))
    if verified is None:
        return _fail("span_unverified")
    if none is True:
        if row_ids or not isinstance(not_an_award, bool):
            return _fail("invalid_output")
        return {"none": True, "not_an_award": not_an_award, "evidence_span": verified}
    if not isinstance(row_ids, list) or not row_ids:
        return _fail("invalid_output")
    cleaned: list[str] = []
    for item in row_ids:
        if not isinstance(item, str) or item not in allowed or item in cleaned:
            return _fail("invalid_output")
        cleaned.append(item)
    return {"row_ids": cleaned, "evidence_span": verified}


def _match_prompt(inputs: dict) -> str:
    lines = [
        "Decide which index rows this page belongs to. Do not search.",
        "WebFetch and WebSearch stay denied.",
        'Reply with JSON only: {"row_ids": ["..."], "none": false, "not_an_award": false, "evidence_span": "..."}.',
        "row_ids are ids from the index rows below and may name several rows.",
        "none true and not_an_award false means an award the index does not list.",
        "none true and not_an_award true means a related document, not an award.",
        "evidence_span is copied exactly from the title, the URL, or the page text, at most 400 characters.",
        'If you cannot tell, reply {"row_ids": null, "none": null, "not_an_award": null, "evidence_span": null}.',
        f"URL: {inputs.get('url') or ''}",
        f"Title: {inputs.get('title') or ''}",
        f"Path: {inputs.get('url_leaf') or ''}",
        "Index rows:",
    ]
    for row in inputs.get("rows") or []:
        if not isinstance(row, dict):
            continue
        mark = " candidate" if row.get("candidate") else ""
        lines.append(
            f"- {row.get('id')} score {row.get('score')}{mark}: {row.get('title')} <{row.get('link')}>"
        )
    lines.append("")
    lines.append(str(inputs.get("main_text") or ""))
    return "\n".join(lines)


def match_for_page(
    inputs: dict,
    *,
    session,
    agent,
    run_id: str | None = None,
) -> dict:
    """Ask which index rows a page belongs to. A pending handoff is {detail: pending}."""
    if agent is None or session is None:
        return _fail("not_reached")
    from regintel.agents.runtime import AgentTask

    completion = agent.complete(
        session,
        AgentTask(
            task="page_understanding",
            prompt=_match_prompt(inputs),
            agent="reasoning",
            kind="award_match",
            inputs=inputs,
            run_id=run_id or "",
        ),
    )
    if completion.error == "pending":
        return _fail("pending")
    if not completion.ok:
        if completion.error in REASON_DETAILS:
            return _fail(str(completion.error))
        return _fail("invalid_output")
    payload = _payload(completion.text or "")
    if payload is None:
        return _fail("invalid_output")
    return classify_match_output(payload, inputs)


def apply_award_match(mapped: list[dict], item: dict, answer: dict) -> str:
    """Attach a page to the chosen rows, or record an unlisted award or a related document."""
    page = item.get("page")
    if answer.get("row_ids"):
        by_id = {str(award.get("id")): award for award in mapped}
        for row_id in answer["row_ids"]:
            award = by_id.get(str(row_id))
            if award is not None and isinstance(page, dict):
                _add_page(award, page)
        return "attached"
    if answer.get("none") is True and answer.get("not_an_award") is False and isinstance(page, dict):
        mapped.append(
            {
                "id": award_row_id(str(item.get("url") or "")),
                "name": str(item.get("title") or item.get("url") or ""),
                "url": str(item.get("url") or ""),
                "pages": [page],
                "index_unlisted": True,
            }
        )
        return "unlisted"
    if answer.get("none") is True and answer.get("not_an_award") is True:
        return "related"
    return "open"


def reason_for_award(
    text: str,
    award_name: str,
    *,
    session,
    agent,
    run_id: str | None = None,
) -> dict:
    """Ask the agent. A failure is {detail}; a reason is {label, why, span, basis}."""
    page = normalise(text)
    if not page or agent is None or session is None or not normalise(award_name):
        return _fail("not_reached")
    from regintel.agents.runtime import AgentTask

    hints = keyword_hints(page)
    completion = agent.complete(
        session,
        AgentTask(
            task="page_understanding",
            prompt=_prompt(award_name, page),
            agent="reasoning",
            kind="award_reason",
            inputs={"award_name": award_name, "main_text": page, "hints": hints},
            run_id=run_id or "",
        ),
    )
    if completion.error == "pending":
        return _fail("pending")
    if not completion.ok:
        if completion.error in REASON_DETAILS:
            return _fail(str(completion.error))
        return _fail("invalid_output")
    payload = _payload(completion.text or "")
    if payload is None:
        return _fail("invalid_output")
    return classify_reason_output(payload, page)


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
