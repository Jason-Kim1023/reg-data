"""Find record ids a spec says are structured. Prose is not a field.

The spec names the JSON keys and the exact pattern. A value counts when the
whole cell, the whole field, or a comma-separated field is that pattern.
A comment, a filename, and the rest of a sentence do not.
"""

from __future__ import annotations

import html
import json
import re

_CELL_RE = re.compile(r"<(?:td|th)\b[^>]*>(.*?)</(?:td|th)>", re.IGNORECASE | re.DOTALL)
_HREF_RE = re.compile(r"""(?:href|src)\s*=\s*["']([^"']+)["']""", re.IGNORECASE)
_NUMBER_PARAM_RE = re.compile(r"(?:[?&])number=([^&#'\"<>\s]+)", re.IGNORECASE)
_TAG_RE = re.compile(r"<[^>]+>")


def discovery_rules(spec: dict) -> dict:
    block = ((spec.get("fetch") or {}).get("enumeration") or {}).get("discover") or {}
    fields = [str(item) for item in (block.get("fields") or []) if str(item).strip()]
    pattern = str(block.get("pattern") or "").strip()
    return {"fields": fields, "pattern": pattern}


def discover_ids(text: str, url: str = "", *, fields: list[str], pattern: str) -> list[str]:
    """Ids from link parameters, table cells, and the spec's JSON fields."""
    compiled = _compile(pattern)
    if compiled is None:
        return []
    found: list[str] = []
    _from_targets(found, compiled, url)
    for href in _HREF_RE.findall(text or ""):
        _from_targets(found, compiled, href)
    for cell in _CELL_RE.findall(text or ""):
        plain = _TAG_RE.sub(" ", html.unescape(cell))
        _add(found, compiled, re.sub(r"\s+", " ", plain).strip())
    stripped = (text or "").lstrip()
    if stripped.startswith("{") or stripped.startswith("["):
        try:
            _walk(json.loads(stripped), set(fields), compiled, found)
        except json.JSONDecodeError:
            pass
    return found


def discover_in(value, *, fields: list[str], pattern: str) -> list[str]:
    """Ids in an already-parsed capture, including JSON stored as a string."""
    compiled = _compile(pattern)
    if compiled is None:
        return []
    found: list[str] = []
    _walk(value, set(fields), compiled, found)
    return found


def _compile(pattern: str):
    if not pattern:
        return None
    return re.compile(pattern)


def _add(found: list[str], compiled: re.Pattern[str], token: str) -> None:
    token = html.unescape(str(token or "")).strip()
    if token and compiled.fullmatch(token) and token not in found:
        found.append(token)


def _add_structured(found: list[str], compiled: re.Pattern[str], value) -> None:
    """A field value that is one id, a list of ids, or display_value."""
    if isinstance(value, dict):
        if "display_value" in value or "value" in value:
            for key in ("display_value", "value"):
                if key in value:
                    _add_structured(found, compiled, value[key])
        return
    if isinstance(value, list):
        for item in value:
            _add_structured(found, compiled, item)
        return
    if not isinstance(value, str):
        return
    text = html.unescape(value).strip()
    if text.startswith("{") or text.startswith("["):
        try:
            _add_structured(found, compiled, json.loads(text))
            return
        except json.JSONDecodeError:
            pass
    if compiled.fullmatch(text):
        _add(found, compiled, text)
        return
    parts = [part.strip() for part in re.split(r"[,;]", text) if part.strip()]
    if len(parts) > 1 and all(compiled.fullmatch(part) for part in parts):
        for part in parts:
            _add(found, compiled, part)


def _from_targets(found: list[str], compiled: re.Pattern[str], target: str) -> None:
    plain = html.unescape(target or "")
    for raw in _NUMBER_PARAM_RE.findall(plain):
        _add(found, compiled, raw)


def _walk(value, fields: set[str], compiled: re.Pattern[str], found: list[str]) -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            if str(key) in fields:
                _add_structured(found, compiled, child)
            _walk(child, fields, compiled, found)
        return
    if isinstance(value, list):
        for child in value:
            _walk(child, fields, compiled, found)
        return
    if isinstance(value, str):
        stripped = value.lstrip()
        if stripped.startswith("{") or stripped.startswith("["):
            try:
                _walk(json.loads(value), fields, compiled, found)
            except json.JSONDecodeError:
                return
