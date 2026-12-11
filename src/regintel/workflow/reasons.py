"""A reason for one award, quoted from that award's own main text.

The agent sees the isolated text and the award name. A keyword hit is only a
hint in that prompt. The span is kept when it is a whitespace-normalised
substring of that text, at most 400 characters, and it does not cut a decimal
such as 2.6 GHz. basis documented requires the agent to say the span states
the reason, and that span to pass this check. A keyword alone is inferred.
"""

from __future__ import annotations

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


def _title_key(value: str) -> str:
    text = normalise(value)
    if not text or text.lower().startswith(("http://", "https://")):
        return ""
    return re.sub(r"[^a-z0-9]+", " ", text.casefold()).strip()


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


def _overlap(left: set[str], right: set[str]) -> float:
    if not left or not right:
        return 0.0
    shared = left & right
    if not shared:
        return 0.0
    return len(shared) / min(len(left), len(right))


def _band_set(tokens: set[str]) -> set[str]:
    return {token for token in tokens if token.endswith("mhz")}


def _word_set(tokens: set[str]) -> set[str]:
    return tokens - _band_set(tokens)


def _pair_score(left: set[str], right: set[str]) -> float:
    """Band overlap is the match. Shared distinctive words separate equal bands."""
    bands = _overlap(_band_set(left), _band_set(right))
    shared_words = _word_set(left) & _word_set(right)
    if _band_set(left) and _band_set(right):
        if bands < _MATCH_MIN:
            return 0.0
        return bands + (0.2 * len(shared_words))
    words = _overlap(_word_set(left), _word_set(right))
    if words >= _MATCH_MIN:
        return words
    return bands


def page_title_text(body: bytes | None) -> str:
    """The H1, or the document title when the page has no heading."""
    if not body or not is_html(body, "text/html"):
        return ""
    heading = page_heading(body)
    if heading:
        return heading
    match = _TITLE_TAG.search(body.decode("utf-8", "replace"))
    if not match:
        return ""
    return normalise(re.sub(r"\s+", " ", match.group(1)))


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
    ambiguous: list[dict] | None = None,
) -> list[dict]:
    """Each award's fetched pages, plus a seeded page that matches by title or URL."""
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
        mapped.append({"name": award["name"], "url": award["url"], "pages": pages})
    if seeds:
        _attach_seeds(mapped, seeds, by_key, bodies, ambiguous)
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


def _distinctive_tokens(award: dict, others: list[dict]) -> set[str]:
    tokens = award_tokens(str(award["name"]))
    words = _word_set(tokens)
    bands = _band_set(tokens)
    other_words: set[str] = set()
    other_bands: set[str] = set()
    for other in others:
        if other is award:
            continue
        other_tokens = award_tokens(str(other["name"]))
        other_words |= _word_set(other_tokens)
        other_bands |= _band_set(other_tokens)
    return (words - other_words) | (bands - other_bands)


def _title_names(title_tokens: set[str], award: dict, contenders: list[dict]) -> bool:
    distinctive = _distinctive_tokens(award, contenders)
    return bool(distinctive) and distinctive <= title_tokens


def _match_awards(mapped: list[dict], url: str, title: str) -> tuple[list[dict], list[dict]]:
    """Index rows only. A close score attaches to none unless the title names each row."""
    rows = _index_awards(mapped)
    title_tokens = award_tokens(title)
    key = url_key(url)
    original = archive_original(url)
    original_key = url_key(original) if original else ""
    exact = [
        award
        for award in rows
        if url_key(str(award["url"])) == key or (original_key and url_key(str(award["url"])) == original_key)
    ]
    scored: list[tuple[float, dict]] = []
    for award in rows:
        name_tokens = award_tokens(str(award["name"]))
        shared = title_tokens & name_tokens
        if not _band_set(shared) and not _word_set(shared):
            continue
        score = _pair_score(title_tokens, name_tokens)
        if score >= _MATCH_MIN:
            scored.append((score, award))
    if not scored:
        return exact, []
    best = max(score for score, _award in scored)
    contenders = [award for score, award in scored if best - score < _MATCH_MARGIN]
    named = [award for award in contenders if _title_names(title_tokens, award, contenders)]
    if len(named) >= 2:
        return named, []
    if len(named) == 1:
        return named, []
    if len(contenders) == 1:
        return contenders, []
    if exact and all(award in exact for award in contenders):
        return exact, []
    if exact and len(exact) == 1 and exact[0] in contenders and len(contenders) > 1:
        return exact, []
    return [], contenders


def _display_title(seed: dict, body: bytes | None) -> str:
    heading = page_heading(body) if body and is_html(body, "text/html") else ""
    for value in (heading, str(seed.get("label") or ""), str(seed.get("name") or "")):
        if _title_key(value):
            return normalise(value)
    return ""


def _attach_seeds(
    mapped: list[dict],
    seeds: list[dict],
    by_key: dict[str, dict],
    bodies: dict[str, bytes],
    ambiguous: list[dict] | None = None,
) -> None:
    for seed in seeds:
        url = str(seed.get("url") or "")
        role = str(seed.get("role") or "")
        if not url or role == "index" or is_spectrum_awards_index(url):
            continue
        row = _page_for(url, by_key)
        body = None
        if row is not None:
            body = bodies.get(str(row["url"]))
        elif url in bodies:
            body = bodies.get(url)
        title = page_title_text(body)
        matches, tied = _match_awards(mapped, url, title)
        if tied:
            if ambiguous is not None:
                ambiguous.append(
                    {
                        "url": str(row["url"]) if row is not None else url,
                        "candidates": [str(award["name"]) for award in tied],
                    }
                )
            continue
        if matches:
            for match in matches:
                if row is not None and str(row["url"]) not in {str(page["url"]) for page in match["pages"]}:
                    match["pages"].append(row)
            continue
        if row is None or role != "index_item":
            continue
        mapped.append(
            {
                "name": _display_title(seed, body) or url,
                "url": url,
                "pages": [row],
                "index_unlisted": True,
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
