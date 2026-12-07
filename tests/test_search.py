"""Full-text search cites the page stored on the chunk."""

from __future__ import annotations

import pymupdf

from regintel.cli.main import build_parser, main
from regintel.cli.registry import tool_catalog
from regintel.config import load_settings
from regintel.connectors.spec_loader import load_specs
from regintel.extract.persist import store_pdf
from regintel.fetch.store import store_for
from regintel.runtime.platform import seed_platform
from regintel.search.fts import search_chunks


def test_tools_json_lists_search_and_the_groups():
    catalog = tool_catalog(build_parser())
    commands = {row["command"]: row["verbs"] for row in catalog}
    assert "search" in commands
    assert "tools" in commands
    assert "portal" in commands["crawl"]
    assert "attachments" in commands["audit"]
    assert main(["tools"]) == 0
    assert main(["tools", "--json"]) == 0
    empty = [row["command"] for row in catalog if not row["help"]]
    assert empty == []
    assert catalog and all(row["command"] != "schema" or row["verb_help"].get("review") for row in catalog)


def test_search_returns_the_page_of_a_stored_chunk(db, tmp_path):
    settings = load_settings()
    platform = seed_platform(db, load_specs(settings.specs_dir))
    document = pymupdf.open()
    page = document.new_page()
    page.insert_text((72, 72), "The xylophone waiver appears on this page.")
    path = tmp_path / "waiver.pdf"
    document.save(path)
    document.close()
    version = store_pdf(
        db,
        store_for(settings),
        source_id=platform.sources["fcc.ecfs"],
        path=path,
        source_url="https://docs.fcc.gov/public/attachments/waiver.pdf",
        title="waiver",
        scope_key="ecfs.docket.99-1",
        source_document_ref="waiver.pdf",
    )
    assert version is not None
    found = search_chunks(db, "xylophone waiver")
    assert found["ok"] is True
    assert found["hits"][0]["page"] == 1
    assert found["hits"][0]["document_ref"] == "waiver.pdf"
    assert "xylophone" in found["hits"][0]["quote"].lower()
    assert found["hits"][0]["box"]["x1"] > 0
    missed = search_chunks(db, "xylophone", scope="ecfs.docket.other")
    assert missed["ok"] is False
