"""Load declarative source specs. There is no per-source generated code."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from regintel.config import load_settings


def load_specs(directory: Path | None = None) -> list[dict[str, Any]]:
    root = directory or load_settings().specs_dir
    specs = []
    paths = sorted(root.rglob("*.yaml")) if root.is_dir() else []
    for path in paths:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        data["_path"] = str(path)
        specs.append(data)
    return specs


def find_spec(target: str, specs: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Match a scope key, a source key, `source/scope`, or `source:name=value`."""
    from regintel.connectors.targets import resolve_spec

    specs = specs if specs is not None else load_specs()
    return resolve_spec(target, specs)


def is_parked(spec: dict[str, Any]) -> bool:
    return spec.get("status") == "parked"
