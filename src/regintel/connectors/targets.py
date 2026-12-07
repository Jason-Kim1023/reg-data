"""Bind a target such as `fcc.ecfs:docket=26-302` onto a spec.

A parameterized source is one spec. The values after the colon fill `{name}`
placeholders in the spec, including the scope key. A scope key that already
matches the template (`ecfs.docket.26-302`) is the same binding.
"""

from __future__ import annotations

import copy
import re
from typing import Any

_TOKEN = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


def split_target(target: str) -> tuple[str, dict[str, str]]:
    """Split `source:a=1,b=2` into the head and the parameters."""
    text = target.strip()
    if ":" not in text:
        return text, {}
    head, rest = text.split(":", 1)
    params: dict[str, str] = {}
    if not rest:
        return head, params
    for part in rest.split(","):
        if "=" not in part:
            raise KeyError(f"parameter {part!r} in {target!r} needs name=value")
        name, value = part.split("=", 1)
        name = name.strip()
        value = value.strip()
        if not name or not value:
            raise KeyError(f"empty parameter in {target!r}")
        params[name] = value
    return head, params


def substitute(value: Any, params: dict[str, str]) -> Any:
    """Replace `{name}` placeholders. Unknown placeholders are left in place."""
    if isinstance(value, str):
        def repl(match: re.Match[str]) -> str:
            key = match.group(1)
            return params[key] if key in params else match.group(0)

        return _TOKEN.sub(repl, value)
    if isinstance(value, list):
        return [substitute(item, params) for item in value]
    if isinstance(value, dict):
        return {key: substitute(item, params) for key, item in value.items()}
    return value


def _template_match(template: str, value: str) -> dict[str, str] | None:
    """Match `ecfs.docket.{docket}` against `ecfs.docket.26-302`."""
    if "{" not in template:
        return {} if template == value else None
    parts = _TOKEN.split(template)
    pattern = ""
    names: list[str] = []
    for index, part in enumerate(parts):
        if index % 2 == 0:
            pattern += re.escape(part)
        else:
            names.append(part)
            pattern += r"([^{}/]+)"
    matched = re.fullmatch(pattern, value)
    if not matched:
        return None
    return dict(zip(names, matched.groups(), strict=True))


def _check_params(spec: dict[str, Any], params: dict[str, str]) -> None:
    declared = spec.get("parameters") or {}
    unknown = sorted(set(params) - set(declared))
    if unknown:
        raise KeyError(f"unknown parameter {unknown[0]!r} for {spec['source']['key']}")
    for name, meta in declared.items():
        if not isinstance(meta, dict):
            continue
        if meta.get("required") and name not in params:
            raise KeyError(f"missing parameter {name} for {spec['source']['key']}")
        if name in params and meta.get("pattern") and not re.fullmatch(meta["pattern"], params[name]):
            raise KeyError(f"parameter {name}={params[name]!r} does not match {meta['pattern']}")


def bind_spec(spec: dict[str, Any], params: dict[str, str]) -> dict[str, Any]:
    """Return a copy of the spec with parameters substituted into every string.

    A parameter may name `cases`. The selected case replaces `fetch.files` and
    its other string fields become parameters, so one spec can carry a file URL
    per award. A new award that uses the same parser is another case.
    """
    params = dict(params)
    _check_params(spec, params)
    spec = _apply_parameter_cases(spec, params)
    bound = substitute(spec, params)
    bound["_params"] = dict(params)
    return bound


def _apply_parameter_cases(spec: dict[str, Any], params: dict[str, str]) -> dict[str, Any]:
    spec = copy.deepcopy(spec)
    for name, value in list(params.items()):
        meta = (spec.get("parameters") or {}).get(name) or {}
        cases = meta.get("cases") if isinstance(meta, dict) else None
        if not isinstance(cases, dict) or not cases:
            continue
        chosen = cases.get(value)
        if not isinstance(chosen, dict):
            known = ", ".join(sorted(str(key) for key in cases))
            raise KeyError(f"parameter {name}={value!r} is not one of {known}")
        files = chosen.get("files")
        if files:
            spec.setdefault("fetch", {})["files"] = copy.deepcopy(files)
        for key, item in chosen.items():
            if key == "files":
                continue
            if key == "aliases" and isinstance(item, dict):
                spec["aliases"] = copy.deepcopy(item)
                continue
            if isinstance(item, (dict, list)):
                continue
            params[key] = str(item)
    return spec


def resolve_spec(target: str, specs: list[dict[str, Any]]) -> dict[str, Any]:
    """Find the spec for a source key, a scope key, or `source:name=value`."""
    head, explicit = split_target(target)
    for spec in specs:
        source = spec["source"]["key"]
        scope = spec["scope"]["key"]
        identities = {source, scope, f"{source}/{scope}"}
        if explicit:
            if head in identities or head == source:
                return bind_spec(spec, explicit)
            continue
        if target in identities:
            return bind_spec(spec, {})
        if "/" in target:
            src, wanted = target.split("/", 1)
            if src != source:
                continue
            matched = _template_match(scope, wanted)
            if matched is not None:
                return bind_spec(spec, matched)
            if wanted == scope:
                return bind_spec(spec, {})
            continue
        matched = _template_match(scope, target)
        if matched is not None:
            return bind_spec(spec, matched)
    known = [f"{item['source']['key']}/{item['scope']['key']}" for item in specs]
    raise KeyError(f"no spec for {target!r}; known: {known}")
