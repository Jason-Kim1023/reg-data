"""Answer key, method playbooks, and the discovery task prompt."""

from contextlib import contextmanager
from pathlib import Path

import pytest
import yaml

from regintel.agents.runtime import command_allowed, discovery_prompt
from regintel.fetch.browser import page_attempts
from regintel.fetch.sample import (
    classify_response,
    infer_template,
    ladder_stops,
    media_type_of,
    response_from_download,
)
from regintel.workflow.discover import Seed, choose_template, discover_reason, parse_request, template_medias

ROOT = Path(__file__).resolve().parents[2]
FORBIDDEN = (
    "auctiondata.fcc.gov",
    "publicapi.fcc.gov",
    "data.fcc.gov",
    "fccprod.servicenowservices.com",
    "ofcom.org.uk",
    "apps.fcc.gov",
)


def test_answer_key_matches_the_accepted_scope():
    fcc = yaml.safe_load((ROOT / "tests/golden/discovery/fcc.yml").read_text(encoding="utf-8"))
    assert [row["source_key"] for row in fcc["families"]] == [
        "fcc.auction",
        "fcc.icfs",
        "fcc.ecfs",
        "fcc.uls",
    ]
    assert {row["source_key"] for row in fcc["excluded"]} == {"fcc.els"}
    ofcom = yaml.safe_load((ROOT / "tests/golden/discovery/ofcom.yml").read_text(encoding="utf-8"))
    assert len(ofcom["awards"]) == 17
    loaded = [row for row in ofcom["awards"] if row["loaded"]]
    unloaded = [row for row in ofcom["awards"] if not row["loaded"]]
    assert len(loaded) == 6
    assert len(unloaded) == 11
    assert len({row["reason"] for row in unloaded}) == 11
    assert sum(len(row["results_files"]) for row in loaded) >= 6
    assert sum(len(row["bid_files"]) for row in ofcom["awards"]) == 5


def test_discovery_playbooks_do_not_copy_known_hosts():
    paths = sorted((ROOT / "playbooks/discovery").glob("*.md"))
    assert [path.name for path in paths] == [
        "api-investigation.md",
        "data-model-inference.md",
        "discovery-completion.md",
        "investigation-methodology.md",
        "regulator-identification.md",
        "source-discovery.md",
    ]
    for path in paths:
        text = path.read_text(encoding="utf-8")
        for host in FORBIDDEN:
            assert host not in text, path.name


def test_discovery_prompt_skips_the_facts_files_and_the_answer_key():
    text = discovery_prompt("jp.mic")
    assert "Do not read tests/golden/discovery/" in text
    assert "playbooks/sources/fcc.md" in text
    assert "WebSearch" in text
    assert command_allowed("regintel source discover jp.mic --input seeds.json")
    assert command_allowed("regintel fetch get https://example.test/index --source example.spectrum")
    assert command_allowed(
        "regintel fetch browser-download https://example.test/file --source example.spectrum"
    )
    assert command_allowed(
        "regintel source import-saved jp.mic --file page.html "
        "--source-url https://example.test/a --obtained-via browser_download"
    )
    assert command_allowed("regintel source discover --resume 00000000-0000-0000-0000-000000000001")
    assert command_allowed("regintel agent pending --run 00000000-0000-0000-0000-000000000001 --out q.jsonl")
    assert command_allowed("regintel agent answer --file q.jsonl")


def test_template_guess_stays_a_label():
    assert infer_template("text/csv", b"a,b\n", None) == ("tabular_file", None)
    assert infer_template("application/json", b"{}", "bulk_file") == ("rest_paged", "bulk_file")
    assert infer_template("", b"", "custom_plugin") == ("custom_plugin", None)
    assert choose_template(["text/html", "text/csv"], None) == ("tabular_file", None)
    assert choose_template(["text/html"], None) == ("html_table", None)


def test_status_classification_and_csv_sniff():
    assert classify_response(404, {}, b"missing") == "not_found"
    assert classify_response(429, {}, b"slow") == "rate_limited"
    assert classify_response(503, {}, b"down") == "retryable"
    assert classify_response(403, {}, b'{"error":{"code":"API_KEY_MISSING"}}') == "needs_api_key"
    assert classify_response(403, {}, b"Forbidden") == "http_denied"
    assert classify_response(403, {"cf-ray": "abc"}, b"no") == "waf_block"
    assert classify_response(403, {}, b"Just a moment") == "captcha"
    assert classify_response(405, {"x-amzn-waf-action": "captcha"}, b"") == "captcha"
    assert classify_response(202, {"x-amzn-waf-action": "challenge"}, b"ok") == "captcha"
    assert classify_response(202, {"cf-mitigated": "challenge"}, b"") == "captcha"
    assert classify_response(200, {}, b"<html>awswaf token</html>") == "captcha"
    assert classify_response(405, {"cf-ray": "abc"}, b"") == "http_status"
    assert classify_response(404, {"cf-ray": "abc", "server": "cloudflare"}, b"missing") == "not_found"
    assert classify_response(410, {"cf-ray": "abc"}, b"gone") == "not_found"
    assert classify_response(503, {"server": "cloudflare"}, b"down") == "retryable"
    assert classify_response(429, {"cf-ray": "abc"}, b"slow") == "waf_block"
    assert ladder_stops(410, {"cf-ray": "abc"}, b"gone") is False
    assert ladder_stops(404, {"server": "cloudflare"}, b"missing") is False
    assert ladder_stops(503, {"cf-ray": "abc"}, b"down") is False
    assert ladder_stops(405, {"x-amzn-waf-action": "captcha"}, b"") is True
    assert ladder_stops(202, {"x-amzn-waf-action": "challenge"}, b"") is True
    assert ladder_stops(403, {}, b"Just a moment") is False
    assert classify_response(401, {}, b"Please log in") == "login_required"
    assert media_type_of({}, b"name,fee\nA,1\n") == "text/csv"
    assert media_type_of({"content-type": "text/html"}, b"name,fee\nA,1\n") == "text/csv"
    saved = response_from_download("https://example.test/a.csv", 200, b"name,fee\nA,1\n")
    assert saved.headers["content-type"] == "text/csv"
    assert discover_reason("completed", "DISCOVERED") is None
    assert discover_reason("waiting", "BLOCKED_NEEDS_HUMAN") == "needs_desktop_browser"
    assert discover_reason("failed", "FAILED") == "failed"
    assert discover_reason("running", "ACCEPTED") == "running"


def test_key_env_is_a_name_not_a_secret():
    raw = {
        "authority_name": "Example",
        "jurisdiction_code": "JP",
        "jurisdiction_name": "Japan",
        "seeds": [
            {
                "url": "https://api.example.test/data",
                "source_key": "example.api",
                "role": "api_docs",
                "key_env": "FCC_API_DATA_GOV_KEY",
            }
        ],
    }
    request = parse_request(raw)
    assert request.seeds[0].key_env == "FCC_API_DATA_GOV_KEY"
    assert "FCC_API_DATA_GOV_KEY" in request.to_json()["seeds"][0]["key_env"]
    raw["seeds"][0]["key_env"] = "super-secret-value"
    with pytest.raises(ValueError, match="key_env"):
        parse_request(raw)


def test_page_attempts_uses_headed_after_a_headless_403(monkeypatch):
    calls: list[object] = []

    def render(url: str, *, ready_selector=None, headless: bool = True):
        calls.append(headless)
        if headless:
            return 403, b"Forbidden", []
        return 200, b"<html>real</html>", []

    @contextmanager
    def xvfb():
        calls.append("xvfb")
        yield ":99"

    monkeypatch.setattr("regintel.fetch.browser.playwright_render", render)
    monkeypatch.setattr("regintel.fetch.display.private_xvfb", xvfb)
    status, body, notes = page_attempts("https://example.test/home")
    assert status == 200
    assert b"real" in body
    assert [note["mode"] for note in notes] == ["headless", "headed"]
    assert notes[0]["finding"] == "http_denied"
    assert notes[1]["finding"] == "ok"
    assert calls == [True, "xvfb", False]


def test_template_medias_skip_legislation_and_hansard():
    seeds = (
        Seed(
            "https://example.test/index",
            "inferred",
            "index",
            "index",
            "example.spectrum",
            None,
            "other",
            "Example",
            None,
        ),
        Seed(
            "https://www.legislation.gov.uk/ukpga/2020/1.csv",
            "inferred",
            "index_item",
            "act",
            "example.spectrum",
            None,
            "other",
            "Example",
            None,
        ),
        Seed(
            "https://hansard.parliament.uk/commons/1.csv",
            "inferred",
            "other",
            "hansard",
            "example.spectrum",
            None,
            "other",
            "Example",
            None,
        ),
    )
    fetches = [
        {"url": "https://example.test/index", "media_type": "text/html"},
        {"url": "https://www.legislation.gov.uk/ukpga/2020/1.csv", "media_type": "text/csv"},
        {"url": "https://hansard.parliament.uk/commons/1.csv", "media_type": "text/csv"},
    ]
    assert template_medias(fetches, seeds) == ["text/html"]
    assert choose_template(template_medias(fetches, seeds), None) == ("html_table", None)


def test_scope_doc_does_not_name_the_answer_key_hosts():
    text = (ROOT / "docs/plans/discovery-phase1-scope.md").read_text(encoding="utf-8")
    for host in FORBIDDEN:
        assert host not in text
    assert "tests/golden/discovery/fcc.yml" in text
    assert "tests/golden/discovery/ofcom.yml" in text
    fcc = (ROOT / "tests/golden/discovery/fcc.yml").read_text(encoding="utf-8")
    ofcom = (ROOT / "tests/golden/discovery/ofcom.yml").read_text(encoding="utf-8")
    assert "auctiondata.fcc.gov" in fcc
    assert "ofcom.org.uk" in ofcom
