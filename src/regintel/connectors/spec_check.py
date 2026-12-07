"""Check a source spec, and describe one sample of what it would load."""

from __future__ import annotations

import json
from collections import Counter
from typing import Any
from urllib.parse import urlparse

import jsonschema
import yaml

from regintel.config import Settings, repo_root
from regintel.connectors.spec_loader import find_spec, load_specs


def schema_path():
    return repo_root() / "src" / "regintel" / "contracts" / "source_spec.schema.yaml"


def validate_spec_document(spec: dict[str, Any]) -> dict[str, Any]:
    """Validate one spec against the source schema. Placeholders are allowed."""
    schema = yaml.safe_load(schema_path().read_text(encoding="utf-8"))
    validator = jsonschema.Draft202012Validator(schema)
    document = {key: value for key, value in spec.items() if not str(key).startswith("_")}
    errors = sorted({error.message for error in validator.iter_errors(document)})
    declared = set((spec.get("parameters") or {}))
    missing = sorted(_placeholder_names(spec) - declared - _builtin_placeholders() - _field_names(spec))
    for name in missing:
        errors.append(f"placeholder {{{name}}} is not a declared parameter")
    return {"ok": not errors, "errors": errors, "source": spec.get("source", {}).get("key")}


def validate_target(target: str, settings: Settings | None = None) -> dict[str, Any]:
    del settings
    from regintel.connectors.targets import split_target

    _head, params = split_target(target)
    spec = find_spec(target, load_specs()) if params else _unbound_for_target(target)
    result = validate_spec_document(spec)
    result["scope"] = spec["scope"]["key"]
    return result


def _unbound_for_target(target: str) -> dict[str, Any]:
    from regintel.connectors.targets import split_target

    head, _explicit = split_target(target)
    for spec in load_specs():
        source = spec["source"]["key"]
        scope = spec["scope"]["key"]
        if head in {source, scope, f"{source}/{scope}"}:
            return spec
        if "{" in scope and head.split("/")[-1].startswith(scope.split("{", 1)[0]):
            return spec
    raise KeyError(f"no spec for {target!r}")


def probe_target(target: str, settings: Settings, session=None) -> dict[str, Any]:
    """One sample. Fixtures when live HTTP is off. One GET when it is on."""
    spec = find_spec(target, load_specs())
    if settings.live_http:
        return _probe_live(spec, settings, session)
    return _probe_fixture(spec, settings)


def _probe_fixture(spec: dict, settings: Settings) -> dict[str, Any]:
    if spec["fetch"]["template"] == "tabular_file":
        from regintel.ingest.tabular import probe_table

        result = probe_table(spec, settings, live=False)
        result["attachment_patterns"] = []
        result["mapping"] = sorted((spec.get("mapping") or {}).keys()) if isinstance(spec.get("mapping"), dict) else []
        return result
    fixtures = spec.get("fixtures") or {}
    page_rel = fixtures.get("page")
    payload = None
    fields: list[str] = []
    reported = None
    patterns: list[str] = []
    if page_rel and str(page_rel).endswith(".csv"):
        path = settings.fixtures_dir / page_rel
        if path.exists():
            rows = _csv_rows(path.read_text(encoding="utf-8"))
            fields = sorted(rows[0].keys()) if rows else []
            reported = len(rows)
    elif page_rel:
        path = settings.fixtures_dir / page_rel
        if path.exists():
            payload = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(payload, dict):
        rows = _first_rows(payload)
        if rows:
            fields = sorted(rows[0].keys())
        reported = _reported_total(payload, spec)
        patterns = _url_patterns(payload)
    return {
        "ok": True,
        "live": False,
        "source": spec["source"]["key"],
        "scope": spec["scope"]["key"],
        "reported_total": reported,
        "field_names": fields,
        "attachment_patterns": patterns,
        "sample_file": page_rel,
        "mapping": sorted((spec.get("mapping") or {}).keys()) if isinstance(spec.get("mapping"), dict) else [],
    }


def _probe_live(spec: dict, settings: Settings, session=None) -> dict[str, Any]:
    if spec["fetch"]["template"] == "tabular_file":
        from regintel.ingest.tabular import probe_table

        result = probe_table(spec, settings, live=True, session=session)
        result["attachment_patterns"] = []
        return result
    if spec["fetch"]["template"] != "rest_paged":
        return {
            "ok": False,
            "live": True,
            "reason": "live probe currently samples rest_paged sources",
            "source": spec["source"]["key"],
        }
    import httpx

    from regintel.runtime.ecfs_ingest import _filings_base, ecfs_api_key

    docket = spec.get("_params", {}).get("docket") or spec["scope"]["key"].rsplit(".", 1)[-1]
    _method, url = _filings_url(_filings_base(spec), docket, ecfs_api_key(settings))
    response = httpx.get(url, timeout=30.0, follow_redirects=False)
    if response.status_code == 429:
        return {"ok": False, "live": True, "http_status": 429, "retry_after": response.headers.get("Retry-After")}
    if response.status_code >= 400:
        return {"ok": False, "live": True, "http_status": response.status_code, "host": urlparse(url).hostname}
    payload = response.json()
    rows = _first_rows(payload)
    return {
        "ok": True,
        "live": True,
        "http_status": response.status_code,
        "source": spec["source"]["key"],
        "scope": spec["scope"]["key"],
        "reported_total": _reported_total(payload, spec),
        "field_names": sorted(rows[0].keys()) if rows else [],
        "attachment_patterns": _url_patterns(payload),
    }


def _csv_rows(text: str) -> list[dict]:
    import csv
    import io

    return [dict(row) for row in csv.DictReader(io.StringIO(text))]


def _filings_url(base: str, docket: str, api_key: str) -> tuple[str, str]:
    from urllib.parse import urlencode

    params = {"proceedings.name": docket, "limit": "1", "api_key": api_key}
    return "GET", base.rstrip("?") + "?" + urlencode(params)


def _first_rows(payload: dict) -> list[dict]:
    for value in payload.values():
        if isinstance(value, list) and value and isinstance(value[0], dict):
            return value
    return []


def _reported_total(payload: dict, spec: dict) -> int | None:
    del spec
    aggregations = payload.get("aggregations") or {}
    for block in aggregations.values():
        if not isinstance(block, dict):
            continue
        buckets = block.get("buckets") or []
        if buckets and isinstance(buckets[0], dict) and "doc_count" in buckets[0]:
            return int(buckets[0]["doc_count"])
    if "total" in payload and isinstance(payload["total"], int):
        return payload["total"]
    return None


def _url_patterns(payload: Any) -> list[str]:
    found: list[str] = []

    def walk(value: Any) -> None:
        if isinstance(value, str) and value.startswith("http"):
            host = urlparse(value).hostname or ""
            path = urlparse(value).path
            prefix = "/".join(path.split("/")[:3])
            found.append(f"{host}{prefix}")
        elif isinstance(value, dict):
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value[:20]:
                walk(item)

    walk(payload)
    return [item for item, _count in Counter(found).most_common(8)]


def _placeholder_names(value: Any) -> set[str]:
    import re

    token = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
    found: set[str] = set()
    if isinstance(value, str):
        found.update(token.findall(value))
    elif isinstance(value, dict):
        for item in value.values():
            found.update(_placeholder_names(item))
    elif isinstance(value, list):
        for item in value:
            found.update(_placeholder_names(item))
    return found


def _field_names(spec: dict) -> set[str]:
    """Column and field names a mapping may use as `{name}`."""
    names: set[str] = set()
    for record in spec.get("records") or []:
        if not isinstance(record, dict):
            continue
        for field in record.get("fields") or []:
            if isinstance(field, dict) and field.get("name"):
                names.add(str(field["name"]))
    return names


def _builtin_placeholders() -> set[str]:
    return {
        "secret",
        "day",
        "base",
        "file_number",
        "offset",
        "limit",
        "id_submission",
        "ref",
        "parent",
        "parent_dir",
        "stem",
        "name",
        "relative",
    }
