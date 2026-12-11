"""ULS natural keys stay unique when the full fixture is loaded."""

from dataclasses import replace

from regintel.config import load_settings
from regintel.connectors.spec_loader import find_spec
from regintel.runtime.uls_ingest import uls_items


def _stored_key(item: dict) -> str:
    if item["kind"] == "HD":
        return f"usi:{item['usi']}"
    if item["kind"] == "EN":
        return f"en:{item['usi']}:{item['entity_type']}:{item['name']}"
    return item["key"]


def test_full_history_antenna_keys_include_the_path():
    settings = replace(load_settings(), history_mode="full_history", live_http=False)
    items = uls_items(settings, find_spec("uls.microwave"), include_golden=True)
    keys = [_stored_key(item) for item in items]
    assert len(keys) == len(set(keys))
    assert "an:3245040:1:1:1" in keys
    assert "an:3245040:1:1:2" in keys
