"""Load declarative source specs. There is no per-source generated code."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from regintel.config import load_settings


def load_specs(directory: Path | None = None) -> list[dict[str, Any]]:
    root = directory or load_settings().specs_dir
    specs = []
    for path in sorted(root.glob("*.yaml")):
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        data["_path"] = str(path)
        specs.append(data)
    return specs


def find_spec(target: str, specs: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Match a scope key, a source key, or 'source/scope'."""
    specs = specs if specs is not None else load_specs()
    target = target.strip()
    source_key = None
    scope_key = target
    if "/" in target:
        source_key, scope_key = target.split("/", 1)
    for spec in specs:
        scope = spec["scope"]["key"]
        source = spec["source"]["key"]
        if target in (scope, source, f"{source}/{scope}"):
            return spec
        if source_key and source == source_key and scope == scope_key:
            return spec
        # fcc.els -> source key; els.part5 -> scope key
        if target == source or target == scope:
            return spec
    known = [f"{s['source']['key']}/{s['scope']['key']}" for s in specs]
    raise KeyError(f"no spec for {target!r}; known: {known}")


def is_parked(spec: dict[str, Any]) -> bool:
    return spec.get("status") == "parked"
