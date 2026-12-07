"""Affiliate pairs come from spec relationships, not from names in Python."""

from pathlib import Path

from regintel.resolution.entities import _is_spec_affiliate, affiliate_rules


def test_resolution_source_has_no_hardcoded_party():
    source = Path("src/regintel/resolution/entities.py").read_text(encoding="utf-8")
    assert "0032990756" not in source
    assert "astranis" not in source.lower()
    assert "spacex" not in source.lower()


def test_affiliate_rule_matches_either_way():
    specs = [
        {
            "mapping": {
                "relationships": [
                    {
                        "type": "affiliated_with",
                        "from": "Party(frn=0000000001)",
                        "to": "ECFS filer Example Wireless Corp.",
                    }
                ]
            }
        }
    ]
    rules = affiliate_rules(specs)
    assert rules[0]["left"]["frn"] == "0000000001"
    left = {"frn": "0000000001", "display_name": "Example Projects LLC", "attrs": {}}
    right = {"frn": None, "display_name": "Example Wireless Corp.", "attrs": {}}
    stranger = {"frn": None, "display_name": "Other Holdings", "attrs": {}}
    assert _is_spec_affiliate(left, right, rules) is True
    assert _is_spec_affiliate(right, left, rules) is True
    assert _is_spec_affiliate(left, stranger, rules) is False


def test_checked_in_specs_declare_the_known_affiliate_pair():
    rules = affiliate_rules()
    assert any(rule["left"]["frn"] == "0032990756" or rule["right"]["frn"] == "0032990756" for rule in rules)
