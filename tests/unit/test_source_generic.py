"""Parameter binding, spec checks, and the absence of pilot identifiers in the engine."""

from __future__ import annotations

from pathlib import Path

import pytest

from regintel.config import load_settings
from regintel.connectors.spec_check import probe_target, validate_spec_document
from regintel.connectors.spec_loader import find_spec, load_specs

_BANNED = ("23-320", "icfs.sat", "uls.microwave", "Astranis", "Space Exploration Technologies")


def test_parameters_bind_and_legacy_scope_keys_still_resolve():
    bound = find_spec("fcc.ecfs:docket=17-108")
    assert bound["scope"]["key"] == "ecfs.docket.17-108"
    assert bound["_params"]["docket"] == "17-108"
    legacy = find_spec("ecfs.docket.26-302")
    assert legacy["scope"]["key"] == "ecfs.docket.26-302"
    assert find_spec("uls.microwave")["scope"]["key"] == "uls.microwave"
    assert find_spec("fcc.icfs:service=ses")["scope"]["key"] == "icfs.ses"
    with pytest.raises(KeyError):
        find_spec("fcc.ecfs")


def test_checked_in_specs_match_the_schema():
    for spec in load_specs():
        result = validate_spec_document(spec)
        assert result["ok"], result


def test_probe_reads_the_fixture_when_live_http_is_off():
    payload = probe_target("ecfs.docket.23-320", load_settings())
    assert payload["ok"] is True
    assert payload["live"] is False
    assert payload["reported_total"]
    assert "id_submission" in payload["field_names"]


def test_engine_source_names_live_in_specs_not_in_python():
    root = Path(__file__).resolve().parents[2] / "src" / "regintel"
    offenders = []
    for path in root.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        for banned in _BANNED:
            if banned in text:
                offenders.append(f"{path.relative_to(root)}: {banned}")
    assert offenders == []
