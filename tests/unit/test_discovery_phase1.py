"""Answer key, method playbooks, and the discovery task prompt."""

from pathlib import Path

import yaml

from regintel.agents.runtime import command_allowed, discovery_prompt
from regintel.fetch.sample import infer_template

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


def test_template_guess_stays_a_label():
    assert infer_template("text/csv", b"a,b\n", None) == ("tabular_file", None)
    assert infer_template("application/json", b"{}", "bulk_file") == ("rest_paged", "bulk_file")
    assert infer_template("", b"", "custom_plugin") == ("custom_plugin", None)
