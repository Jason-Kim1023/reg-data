"""Overlap candidates for a proposed table or column."""

from __future__ import annotations

from regintel.validation.schema_review import overlap_candidates, tokens


def test_tokens_drop_schema_and_version_suffix():
    assert "filing" in tokens("canonical.filing_v")
    assert "v" not in tokens("canonical.filing_v")


def test_a_filing_table_overlaps_the_filing_concept():
    tables = [{"schema": "canonical", "name": "filing_v", "columns": ["filing_kind", "status"]}]
    concepts = [{"concept_key": "Filing", "canonical_table": "canonical.filing_v", "definition": "A filing"}]
    found = overlap_candidates(tables, concepts, target="canonical.ecfs_filing", columns=["status"])
    kinds = {item["kind"] for item in found}
    assert "concept" in kinds
    assert "table" in kinds
    assert any(item["kind"] == "column" and item["name"].endswith(".status") for item in found)


def test_an_unrelated_name_has_no_overlap():
    tables = [{"schema": "workflow", "name": "job", "columns": ["payload"]}]
    concepts = [{"concept_key": "Party", "canonical_table": "canonical.party_v", "definition": "A party"}]
    assert overlap_candidates(tables, concepts, target="search.embedding_model", columns=["dims"]) == []
