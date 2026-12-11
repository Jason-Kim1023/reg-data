"""Reasons are quoted from an award page's main text, not from the chrome around it."""

from regintel.agents.runtime import AgentCompletion
from regintel.workflow.reasons import (
    apply_award_match,
    award_tokens,
    awards_from_index,
    classify_match_output,
    drop_sentences,
    isolate_main,
    map_award_pages,
    match_for_page,
    normalise,
    page_title_text,
    reason_for,
    reason_for_award,
    repeated_sentences,
    sentences,
    verify_span,
)

_INDEX = "https://www.ofcom.org.uk/spectrum/spectrum-awards"
_EXEMPT = "These frequencies are licence-exempt and are not sold at auction."
_LATER = "The minister published a later notice and this round was superseded."
_SHARED = "This notice is repeated on every page of the site and is not about one award."
_FOOTER = "Under the Online Safety Act Ofcom regulates search services and user-to-user services."
_COOKIE = "We use cookies to measure how you use the site. Accept all cookies."


def _page(main: str) -> bytes:
    return f"""<!DOCTYPE html>
<html lang="en">
<head><title>Ofcom</title></head>
<body>
<a class="skip-link" href="#main">Skip to content</a>
<header>
  <nav aria-label="Main">
    <a href="/">Home</a>
    <a href="/spectrum">Spectrum</a>
    <a href="/online-safety">Online safety</a>
  </nav>
</header>
<div id="cookie-banner" class="cookie-banner">{_COOKIE}</div>
<main id="main">
{main}
<p>{_SHARED}</p>
</main>
<aside>Related consultations and contact the spectrum team.</aside>
<div class="site-wide"><p>{_FOOTER}</p></div>
<footer>
  <h2>Online safety</h2>
  <p>{_FOOTER}</p>
  <p>Privacy policy. All rights reserved.</p>
</footer>
</body>
</html>
""".encode()


def _index() -> bytes:
    main = """
<h1>Spectrum awards</h1>
<p>Ofcom awards radio spectrum by auction and by other grants.</p>
<ul>
  <li><a href="/spectrum/spectrum-awards/870-915">870-876 MHz and 915-921 MHz</a></li>
</ul>
<article>
  <h2>800 MHz and 2.6 GHz</h2>
  <p>The 2.6 GHz band was awarded in 2013.</p>
  <a href="/spectrum/spectrum-awards/800-2600">Read more</a>
</article>
<p><a href="/siteassets/notice.pdf">Results notice</a></p>
<p><a href="/about/contact">Speak to the spectrum team</a></p>
<p><a href="https://www.legislation.gov.uk/uksi/1999/3162/made">SI 1999/3162</a></p>
"""
    return _page(main)


class _Agent:
    def __init__(self, text: str) -> None:
        self.text = text
        self.prompts: list[str] = []

    def complete(self, session, task):
        del session
        self.prompts.append(task.prompt)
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


class _Status:
    def __init__(self, error: str) -> None:
        self.error = error

    def complete(self, session, task):
        del session, task
        return AgentCompletion(
            ok=False,
            text="",
            error=self.error,
            exit_code=1,
            duration_ms=1,
            tokens_in=None,
            tokens_out=None,
            prompt_hash="abc",
            output_sha256=None,
        )


def test_main_content_drops_nav_footer_cookies_and_the_online_safety_block():
    text = isolate_main(_page(f"<p>{_EXEMPT}</p>"), "text/html")
    assert _EXEMPT in text
    assert "Online safety" not in text
    assert "Online Safety Act" not in text
    assert _COOKIE not in text
    assert "Skip to content" not in text
    assert "Related consultations" not in text
    assert "Home" not in text


def test_role_main_article_and_the_largest_block_are_the_fallbacks():
    role = b'<html><div role="main"><p>These frequencies are licence-exempt and are not sold.</p></div><footer><p>' + _FOOTER.encode() + b"</p></footer></html>"
    assert "licence-exempt" in isolate_main(role, "text/html")
    assert "Online Safety Act" not in isolate_main(role, "text/html")
    article = b"<html><nav>Home</nav><article><p>" + _LATER.encode() + b"</p></article></html>"
    assert isolate_main(article, "text/html") == _LATER
    blocks = (
        b"<html><body><nav>Home spectrum awards menu</nav>"
        b"<div>Short note.</div>"
        b"<div>The 2.6 GHz band was awarded by auction in 2013 and the fee is stated in the notice.</div>"
        b"<footer><p>" + _FOOTER.encode() + b"</p></footer></body></html>"
    )
    found = isolate_main(blocks, "text/html")
    assert found.startswith("The 2.6 GHz band")
    assert "Short note" not in found
    assert "Online Safety Act" not in found


def test_plain_text_and_a_decimal_sentence_stay_whole():
    prose = f"{_FOOTER} The fee is stated."
    assert isolate_main(prose.encode(), "text/plain") == prose
    parts = sentences("The 2.6 GHz band was awarded in 2013. A later round superseded it.")
    assert parts == [
        "The 2.6 GHz band was awarded in 2013.",
        "A later round superseded it.",
    ]
    page = "The 2.6 GHz band was awarded in 2013."
    assert verify_span("The   2.6\nGHz band was awarded in 2013.", page) == page
    assert verify_span("6 GHz band was awarded in 2013.", page) is None
    assert verify_span("The 2.", page) is None
    assert verify_span("x" * 401, "x" * 401) is None
    assert verify_span("x" * 400, "x" * 400) == "x" * 400


def test_a_sentence_repeated_on_three_pages_of_one_host_is_dropped():
    first = f"{_SHARED} {_EXEMPT}"
    second = f"{_SHARED} Another award was withdrawn before the grant."
    third = f"{_SHARED} This future award is expected in 2028."
    other = f"{_SHARED} The other host keeps this sentence."
    banned = repeated_sentences(
        [
            ("ofcom.org.uk", first),
            ("ofcom.org.uk", second),
            ("ofcom.org.uk", third),
            ("fcc.gov", other),
        ]
    )
    assert _SHARED in banned["ofcom.org.uk"]
    assert _SHARED not in banned["fcc.gov"]
    assert drop_sentences(first, banned["ofcom.org.uk"]) == _EXEMPT
    assert _SHARED in drop_sentences(other, banned["fcc.gov"])
    two = repeated_sentences([("ofcom.org.uk", first), ("ofcom.org.uk", second)])
    assert _SHARED not in two["ofcom.org.uk"]


def test_the_index_lists_award_names_and_links_and_skips_chrome():
    awards = awards_from_index(_index(), _INDEX)
    assert awards == [
        {
            "name": "870-876 MHz and 915-921 MHz",
            "url": "https://www.ofcom.org.uk/spectrum/spectrum-awards/870-915",
        },
        {
            "name": "800 MHz and 2.6 GHz",
            "url": "https://www.ofcom.org.uk/spectrum/spectrum-awards/800-2600",
        },
    ]
    assert all("Online safety" not in award["name"] for award in awards)
    assert all(not award["url"].endswith(".pdf") for award in awards)


def test_award_pages_include_a_linked_file_and_not_the_index_or_another_award():
    award_url = "https://www.ofcom.org.uk/spectrum/spectrum-awards/800-2600"
    other = "https://www.ofcom.org.uk/spectrum/spectrum-awards/870-915"
    pdf = "https://www.ofcom.org.uk/siteassets/4g-final-results.pdf"
    award_html = _page(
        f'<p>{_LATER}</p><p><a href="{pdf}">Final results</a> '
        f'<a href="{_INDEX}">Spectrum awards</a> <a href="{other}">870-876 MHz and 915-921 MHz</a></p>'
    )
    awards = [{"name": "800 MHz and 2.6 GHz", "url": award_url}, {"name": "870 MHz", "url": other}]
    fetched = [
        {"url": _INDEX, "media_type": "text/html"},
        {"url": award_url, "media_type": "text/html"},
        {"url": other, "media_type": "text/html"},
        {"url": pdf, "media_type": "application/pdf"},
    ]
    bodies = {
        _INDEX: _index(),
        award_url: award_html,
        other: _page(f"<p>{_EXEMPT}</p>"),
        pdf: b"%PDF-1.4",
    }
    mapped = map_award_pages(awards, fetched, bodies)
    pages = [row["url"] for row in mapped[0]["pages"]]
    assert pages == [award_url, pdf]


def test_the_agent_sees_the_award_name_and_main_text_only():
    body = _page(f"<p>{_EXEMPT}</p>")
    text = isolate_main(body, "text/html")
    text = drop_sentences(text, {_SHARED})
    agent = _Agent(
        '{"label": "licence-exempt", "reason": "'
        + _EXEMPT
        + '", "span": "'
        + _EXEMPT
        + '", "explicit": true}'
    )
    found = reason_for_award(text, "870-876 MHz and 915-921 MHz", session=object(), agent=agent)
    assert found == {"label": "licence-exempt", "why": _EXEMPT, "span": _EXEMPT, "basis": "documented"}
    prompt = agent.prompts[0]
    assert "Award: 870-876 MHz and 915-921 MHz" in prompt
    assert _EXEMPT in prompt
    assert "Keyword hints, not reasons: licence-exempt." in prompt
    assert "Online Safety Act" not in prompt
    assert _COOKIE not in prompt
    assert _SHARED not in prompt
    assert "WebFetch and WebSearch stay denied" in prompt


def test_a_footer_span_or_a_missing_agent_is_not_a_reason():
    text = isolate_main(_page(f"<p>{_EXEMPT}</p>"), "text/html")
    quoted = reason_for_award(
        text,
        "870-876 MHz",
        session=object(),
        agent=_Agent('{"label": "online safety", "reason": "regulated services", "span": "' + _FOOTER + '"}'),
    )
    assert quoted["detail"] == "span_unverified"
    assert "why" not in quoted
    assert reason_for_award(text, "870-876 MHz", session=object(), agent=None)["detail"] == "not_reached"
    assert reason_for_award(text, "870-876 MHz", session=None, agent=_Agent("{}"))["detail"] == "not_reached"
    invented = reason_for_award(
        text,
        "870-876 MHz",
        session=object(),
        agent=_Agent('{"label": "no fee", "reason": "no fee", "span": "this span was not on the page"}'),
    )
    assert invented["detail"] == "span_unverified"
    pending = reason_for_award(
        text,
        "870-876 MHz",
        session=object(),
        agent=_Status("pending"),
    )
    assert pending["detail"] == "pending"
    invalid = reason_for_award(text, "870-876 MHz", session=object(), agent=_Agent("not json"))
    assert invalid["detail"] == "invalid_output"
    empty = reason_for_award(
        text,
        "870-876 MHz",
        session=object(),
        agent=_Agent('{"label": null, "reason": null, "span": null}'),
    )
    assert empty["detail"] == "agent_null"
    assert reason_for(_page(f"<p>{_EXEMPT}</p>"), "text/html", role="index", session=object(), agent=_Agent("{}")) is None


def test_a_paraphrase_is_inferred_and_an_explicit_span_is_documented():
    text = "The annual report names the winner and does not state the fee."
    inferred = reason_for_award(
        text,
        "1785-1805 MHz",
        session=object(),
        agent=_Agent(
            '{"label": "no fee stated", "reason": "the notice does not state the fee", "span": "'
            + text
            + '"}'
        ),
    )
    assert inferred is not None
    assert inferred["basis"] == "inferred"
    assert inferred["why"] == "the notice does not state the fee"
    keyword = reason_for_award(
        _EXEMPT,
        "870 MHz",
        session=object(),
        agent=_Agent(
            '{"label": "licence-exempt", "reason": "not sold as an auction", "span": "' + _EXEMPT + '"}'
        ),
    )
    assert keyword is not None
    assert keyword["basis"] == "inferred"
    assert keyword["why"] == "not sold as an auction"
    explicit = reason_for_award(
        _EXEMPT,
        "870 MHz",
        session=object(),
        agent=_Agent(
            '{"label": "licence-exempt", "reason": "not sold as an auction", "span": "'
            + _EXEMPT
            + '", "explicit": true}'
        ),
    )
    assert explicit["basis"] == "documented"
    assert explicit["why"] == "not sold as an auction"


def test_index_rows_use_the_award_title_and_accept_archive_links():
    archive = (
        "https://webarchive.nationalarchives.gov.uk/ukgwa/20160702102655/"
        "http://stakeholders.ofcom.org.uk/spectrum/spectrum-awards/800mhz/"
    )
    other = "https://www.ofcom.org.uk/spectrum/frequencies/above-5ghz"
    main = f"""
<table>
  <tr>
    <td>800 MHz and 2.6 GHz</td>
    <td><a href="{archive}">Completed</a></td>
  </tr>
  <tr>
    <td><a href="{other}">26 GHz and 40 GHz</a></td>
  </tr>
  <tr>
    <td><a href="/news/2024/spectrum-sale">Ofcom announces a sale</a></td>
  </tr>
</table>
"""
    awards = awards_from_index(_page(main), _INDEX)
    assert awards == [
        {"name": "800 MHz and 2.6 GHz", "url": archive},
        {"name": "26 GHz and 40 GHz", "url": other},
    ]


def test_a_seeded_page_matches_an_award_by_title_when_the_index_does_not_link_it():
    award_url = "https://www.ofcom.org.uk/spectrum/spectrum-awards/870-915"
    saved = "https://example.test/saved-award"
    awards = [{"name": "870-876 MHz and 915-921 MHz", "url": award_url}]
    body = _page("<h1>870-876 MHz and 915-921 MHz</h1><p>These frequencies are licence-exempt.</p>")
    fetched = [{"url": saved, "media_type": "text/html"}]
    mapped = map_award_pages(
        awards,
        fetched,
        {saved: body},
        seeds=[{"url": saved, "label": saved, "name": "", "role": "index_item"}],
    )
    assert [row["url"] for row in mapped[0]["pages"]] == [saved]
    extra = "https://example.test/unlisted"
    extra_body = _page("<h1>412-414 MHz</h1><p>The fee is rounded.</p>")
    uncertain: list[dict] = []
    both = map_award_pages(
        awards,
        fetched + [{"url": extra, "media_type": "text/html"}],
        {saved: body, extra: extra_body},
        seeds=[
            {"url": saved, "label": "870-876 MHz and 915-921 MHz", "name": "", "role": "index_item"},
            {"url": extra, "label": extra, "name": "", "role": "index_item"},
        ],
        uncertain=uncertain,
    )
    assert len(both) == 1
    assert "index_unlisted" not in both[0]
    assert [item["url"] for item in uncertain] == [extra]


def test_status_words_are_not_the_award_name():
    page = "https://www.ofcom.org.uk/spectrum/spectrum-awards/800mhz"
    main = f'<table><tr><td>800 MHz and 2.6 GHz</td><td><a href="{page}">Closed</a></td></tr></table>'
    awards = awards_from_index(_page(main), _INDEX)
    assert awards == [{"name": "800 MHz and 2.6 GHz", "url": page}]
    for word in ("Open", "Ongoing", "Live", "Upcoming", "Consultation"):
        row = f'<table><tr><td>1.4 GHz</td><td><a href="{page}">{word}</a></td></tr></table>'
        assert awards_from_index(_page(row), _INDEX)[0]["name"] == "1.4 GHz"


def test_normalised_titles_and_slugs_match_without_a_duplicate_award():
    assert "2600mhz" in award_tokens("2.6 GHz award")
    assert "2600mhz" in award_tokens("2.6 GHz")
    assert "2600mhz" in award_tokens("2600 MHz")
    assert "2.3" in award_tokens("2.3 GHz")
    assert "statement" not in award_tokens("Award statement")
    assert "mhz" not in award_tokens("800 MHz")
    wide = award_tokens("10-40 GHz")
    listed = award_tokens("10, 28, 32 and 40 GHz")
    assert {"10000mhz", "40000mhz"} <= wide & listed
    paired = award_tokens("870-876 MHz and 915-921 MHz")
    short = award_tokens("870-915")
    assert {"870mhz", "915mhz"} <= paired & short
    index_url = "https://www.ofcom.org.uk/spectrum/spectrum-awards/800-2600"
    seed_url = "https://example.test/spectrum/2-6-ghz-auction"
    awards = [{"name": "800 MHz and 2.6 GHz", "url": index_url}]
    partial = _page("<h1>2.6 GHz auction</h1><p>The band was awarded.</p>")
    waiting: list[dict] = []
    held = map_award_pages(
        awards,
        [{"url": seed_url, "media_type": "text/html"}],
        {seed_url: partial},
        seeds=[{"url": seed_url, "label": seed_url, "name": "2.6 GHz award", "role": "index_item"}],
        uncertain=waiting,
    )
    assert held[0]["pages"] == []
    assert waiting and waiting[0]["url"] == seed_url
    exact_url = "https://example.test/spectrum/800-and-2-6"
    exact = _page("<h1>800 MHz and 2.6 GHz</h1><p>The band was awarded.</p>")
    mapped = map_award_pages(
        awards,
        [{"url": exact_url, "media_type": "text/html"}],
        {exact_url: exact},
        seeds=[{"url": exact_url, "label": exact_url, "name": "", "role": "index_item"}],
    )
    assert len(mapped) == 1
    assert [row["url"] for row in mapped[0]["pages"]] == [exact_url]
    assert "index_unlisted" not in mapped[0]
    shared = "https://example.test/shared"
    shared_body = _page("<h1>3.6 GHz Cardiff and Manchester</h1><p>Both cities were awarded.</p>")
    tied: list[dict] = []
    both = map_award_pages(
        [
            {"name": "3.6 GHz Cardiff", "url": "https://example.test/cardiff"},
            {"name": "3.6 GHz Manchester", "url": "https://example.test/manchester"},
        ],
        [{"url": shared, "media_type": "text/html"}],
        {shared: shared_body},
        seeds=[{"url": shared, "label": "3.6 GHz Cardiff and Manchester", "name": "", "role": "index_item"}],
        uncertain=tied,
    )
    assert len(both) == 2
    assert all(not row["pages"] for row in both)
    assert tied and tied[0]["title"] == "3.6 GHz Cardiff and Manchester"
    assert {row["title"] for row in tied[0]["rows"] if row["candidate"]} == {
        "3.6 GHz Cardiff",
        "3.6 GHz Manchester",
    }
    fwa_only = "https://example.test/fwa"
    fwa_body = _page("<h1>3.6 GHz FWA</h1><p>Fixed wireless.</p>")
    chosen = map_award_pages(
        [
            {"name": "3.6 GHz", "url": "https://example.test/plain"},
            {"name": "3.6 GHz FWA", "url": "https://example.test/wireless"},
        ],
        [{"url": fwa_only, "media_type": "text/html"}],
        {fwa_only: fwa_body},
        seeds=[{"url": fwa_only, "label": "3.6 GHz FWA", "name": "", "role": "index_item"}],
    )
    assert [page["url"] for page in chosen[0]["pages"]] == []
    assert [page["url"] for page in chosen[1]["pages"]] == [fwa_only]
    first = "https://example.test/pseudo-a"
    second = "https://example.test/pseudo-b"
    pseudo_body = _page("<h1>26 GHz Manchester</h1><p>One city.</p>")
    queued: list[dict] = []
    unlisted = map_award_pages(
        [{"name": "10 GHz", "url": "https://example.test/ten"}],
        [
            {"url": first, "media_type": "text/html"},
            {"url": second, "media_type": "text/html"},
        ],
        {first: pseudo_body, second: pseudo_body},
        seeds=[
            {"url": first, "label": "26 GHz Manchester", "name": "", "role": "index_item"},
            {"url": second, "label": "26 GHz Manchester", "name": "", "role": "index_item"},
        ],
        uncertain=queued,
    )
    assert not any(row.get("index_unlisted") for row in unlisted)
    assert {item["url"] for item in queued} == {first, second}


def test_related_cards_are_not_part_of_the_award_text():
    page = _page(
        "<h1>800 MHz and 2.6 GHz</h1>"
        f"<p>{_EXEMPT}</p>"
        "<h2>Related content</h2>"
        "<ul><li><a href=\"/other\">2.6 GHz award</a></li></ul>"
        "<div class=\"teaser\"><h3>More news</h3><a href=\"/n\">Sale announced</a></div>"
        "<div><a href=\"/card\">Cardiff award</a></div>"
    )
    text = isolate_main(page, "text/html")
    assert _EXEMPT in text
    assert "2.6 GHz award" not in text
    assert "Sale announced" not in text
    assert "Cardiff award" not in text
    assert "Related content" not in text
    heavy = _page(
        f"<p>{_EXEMPT}</p>"
        "<div><a href=\"/x\">Cardiff spectrum award headline text</a> note</div>"
        "<ul>"
        "<li><a href=\"/a\">Spectrum award results for the 2.6 GHz band</a></li>"
        "<li><a href=\"/b\">Another linked headline about Manchester</a></li>"
        "</ul>"
    )
    kept = isolate_main(heavy, "text/html")
    assert _EXEMPT in kept
    assert "Cardiff spectrum award headline" not in kept
    assert "Another linked headline" not in kept
    assert "2.6 GHz band" not in kept


def test_title_tokens_ignore_the_archive_host_and_close_scores_do_not_attach():
    archive = (
        "https://webarchive.nationalarchives.gov.uk/ukgwa/20160702102655/"
        "http://www.ofcom.org.uk/spectrum/spectrum-awards/800mhz"
    )
    leaf = award_tokens(archive)
    assert "800mhz" in leaf
    assert "790-862mhz" in leaf
    assert not leaf & {"ofcom", "webarchive", "nationalarchives", "http", "https", "www", "uk", "gov"}
    assert "26" not in award_tokens("band 26")
    assert {"800mhz", "790-862mhz"} <= award_tokens("790-862 MHz")
    assert {"800mhz", "790-862mhz"} <= award_tokens("800 MHz")
    assert {"800mhz", "790-862mhz"} <= award_tokens("Digital Dividend Review")
    assert "800mhz" in award_tokens("DDR")
    assert "2100mhz" in award_tokens("3G mobile")
    assert "2100mhz" in award_tokens("Third generation mobile")
    page = "https://example.test/shared-band"
    body = _page("<h1>2.3 GHz</h1><p>The band was awarded.</p>")
    mapped = map_award_pages(
        [
            {"name": "2.3 GHz", "url": "https://example.test/narrow"},
            {"name": "2.3 and 3.4 GHz", "url": "https://example.test/wide"},
        ],
        [{"url": page, "media_type": "text/html"}],
        {page: body},
        seeds=[{"url": page, "label": page, "name": "", "role": "index_item"}],
    )
    assert [row["url"] for row in mapped[0]["pages"]] == [page]
    assert mapped[1]["pages"] == []
    tied_page = "https://example.test/east-west"
    tied_body = _page("<h1>2.3 GHz</h1><p>The band was awarded.</p>")
    tied: list[dict] = []
    map_award_pages(
        [
            {"name": "2.3 GHz east", "url": "https://example.test/east"},
            {"name": "2.3 GHz west", "url": "https://example.test/west"},
        ],
        [{"url": tied_page, "media_type": "text/html"}],
        {tied_page: tied_body},
        seeds=[{"url": tied_page, "label": tied_page, "name": "", "role": "index_item"}],
        uncertain=tied,
    )
    assert tied and {row["title"] for row in tied[0]["rows"] if row["candidate"]} == {
        "2.3 GHz east",
        "2.3 GHz west",
    }
    url_only = "https://example.test/spectrum/800mhz"
    statement = _page("<h1>Award statement</h1><p>No band is named in the title.</p>")
    open_pages: list[dict] = []
    untouched = map_award_pages(
        [{"name": "800 MHz", "url": "https://example.test/eight-hundred"}],
        [{"url": url_only, "media_type": "text/html"}],
        {url_only: statement},
        seeds=[{"url": url_only, "label": url_only, "name": "800 MHz", "role": "index_item"}],
        uncertain=open_pages,
    )
    assert untouched[0]["pages"] == []
    assert not any(row.get("index_unlisted") for row in untouched)
    assert open_pages and open_pages[0]["url"] == url_only


def test_a_span_past_the_old_cutoff_is_in_the_question_and_verifies():
    tail = "The fee is stated in the final sentence of this long page."
    page = ("word " * 4000) + tail
    seen: list[str] = []

    class _PromptAgent:
        def complete(self, session, task):
            del session
            seen.append(task.prompt)
            assert task.inputs["main_text"] == normalise(page)
            return AgentCompletion(
                ok=True,
                text='{"label": "fee", "reason": "' + tail + '", "span": "' + tail + '", "explicit": true}',
                error=None,
                exit_code=0,
                duration_ms=1,
                tokens_in=None,
                tokens_out=None,
                prompt_hash="abc",
                output_sha256=None,
            )

    found = reason_for_award(page, "800 MHz", session=object(), agent=_PromptAgent())
    assert found["span"] == tail
    assert tail in seen[0]
    assert len(seen[0]) > 16000


def test_a_pdf_title_uses_metadata_then_the_first_heading_lines(monkeypatch):
    body = b"%PDF-1.4\n"
    monkeypatch.setattr("regintel.workflow.reasons._pdf_metadata_title", lambda raw: "Above 5 GHz")
    assert page_title_text(body, "application/pdf") == "Above 5 GHz"
    monkeypatch.setattr("regintel.workflow.reasons._pdf_metadata_title", lambda raw: "")
    monkeypatch.setattr(
        "regintel.workflow.reasons._pdf_raw_text",
        lambda raw: "\n\nAbove 5 GHz\nThis paragraph is far too long to be a heading and keeps going well past one hundred characters so it is not the title.\n",
    )
    assert page_title_text(body, "application/pdf") == "Above 5 GHz"


def test_a_match_answer_attaches_named_rows_and_a_related_page_is_not_an_award():
    page = "https://example.test/shared"
    body = _page("<h1>3.6 GHz Cardiff and Manchester</h1><p>Both cities were awarded.</p>")
    uncertain: list[dict] = []
    mapped = map_award_pages(
        [
            {"name": "3.6 GHz Cardiff", "url": "https://example.test/cardiff"},
            {"name": "3.6 GHz Manchester", "url": "https://example.test/manchester"},
        ],
        [{"url": page, "media_type": "text/html"}],
        {page: body},
        seeds=[{"url": page, "label": page, "name": "", "role": "index_item"}],
        uncertain=uncertain,
    )
    question = {key: uncertain[0][key] for key in ("url", "title", "url_leaf", "main_text", "rows")}
    ids = [row["id"] for row in question["rows"]]
    seen: list[str] = []

    class _MatchAgent:
        def complete(self, session, task):
            del session
            seen.append(task.kind)
            assert task.kind == "award_match"
            assert "Cardiff and Manchester" in task.inputs["title"]
            assert task.inputs["main_text"].startswith("3.6 GHz Cardiff and Manchester")
            assert len(task.inputs["main_text"]) <= 1500
            return AgentCompletion(
                ok=True,
                text=(
                    '{"row_ids": ' + str(ids).replace("'", '"') + ', "none": false, '
                    '"not_an_award": false, "evidence_span": "Cardiff and Manchester"}'
                ),
                error=None,
                exit_code=0,
                duration_ms=1,
                tokens_in=None,
                tokens_out=None,
                prompt_hash="abc",
                output_sha256=None,
            )

    answer = match_for_page(question, session=object(), agent=_MatchAgent())
    assert seen == ["award_match"]
    assert apply_award_match(mapped, uncertain[0], answer) == "attached"
    assert all(page in [item["url"] for item in row["pages"]] for row in mapped)
    related = {
        "url": "https://example.test/above",
        "title": "Above 5 GHz",
        "page": {"url": "https://example.test/above"},
    }
    related_answer = classify_match_output(
        {"row_ids": None, "none": True, "not_an_award": True, "evidence_span": "Above 5 GHz"},
        {"title": "Above 5 GHz", "url": related["url"], "url_leaf": "above", "main_text": "Above 5 GHz", "rows": []},
    )
    assert apply_award_match(mapped, related, related_answer) == "related"
    assert not any(row.get("index_unlisted") for row in mapped)
    unlisted_answer = classify_match_output(
        {"row_ids": None, "none": True, "not_an_award": False, "evidence_span": "Above 5 GHz"},
        {"title": "Above 5 GHz", "url": related["url"], "url_leaf": "above", "main_text": "Above 5 GHz", "rows": []},
    )
    assert apply_award_match([], related, unlisted_answer) == "unlisted"
    missed = classify_match_output(
        {"evidence_span": "not on the page"},
        question,
    )
    assert missed["detail"] == "span_unverified"
    assert classify_match_output(
        {"row_ids": None, "none": None, "not_an_award": None, "evidence_span": None},
        question,
    )["detail"] == "agent_null"
