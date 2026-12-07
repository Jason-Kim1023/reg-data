"""Guardrails from ENGINEERING.md §1.5 and §4.

The tracked tree must not grow scratch copies, versioned filenames, or a
second copy of a config file. `design/` was deleted after tag
`design-approved-v1`; the runtime copies are the only ones.
"""

from __future__ import annotations

import hashlib
import re
import subprocess
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

FORBIDDEN_PREFIXES = (
    "design/",
    "live/",
    "main-src/",
    "samples/l_mw_fri/",
    "samples/l_mi_fri/",
)
FORBIDDEN_FILES = {
    "extract_probe.py",
    "samples/extract_probe_results.json",
    "samples/l_mw_fri.zip",
    "samples/l_mi_fri.zip",
}
CONFIG_PREFIXES = (
    "policy/",
    "specs/",
    "migrations/",
    "src/regintel/contracts/",
)
CONFIG_SUFFIXES = {".yaml", ".yml", ".sql", ".json"}
VERSIONED_NAME = re.compile(r"(?:_v\d+|(?<=[A-Za-z])\d+)\.py$")


def _tracked() -> list[str]:
    out = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT)
    return [item.decode() for item in out.split(b"\0") if item]


def test_no_scratch_or_versioned_names():
    bad: list[str] = []
    for rel in _tracked():
        name = rel.rsplit("/", 1)[-1]
        if rel in FORBIDDEN_FILES or rel.startswith(FORBIDDEN_PREFIXES):
            bad.append(rel)
            continue
        if name.endswith((".bak", ".orig", ".diff")) or ".bak" in name or ".orig" in name:
            bad.append(rel)
            continue
        if rel.startswith("migrations/"):
            continue
        if VERSIONED_NAME.search(name) or "_v2" in name or "_v3" in name:
            bad.append(rel)
    assert bad == []


def test_no_byte_identical_config_files():
    groups: dict[str, list[str]] = defaultdict(list)
    for rel in _tracked():
        if not rel.startswith(CONFIG_PREFIXES):
            continue
        path = ROOT / rel
        if path.suffix not in CONFIG_SUFFIXES or not path.is_file():
            continue
        data = path.read_bytes()
        if not data:
            continue
        groups[hashlib.sha256(data).hexdigest()].append(rel)
    dupes = {digest: paths for digest, paths in groups.items() if len(paths) > 1}
    assert dupes == {}


def test_uls_samples_live_only_under_samples_uls():
    tracked = _tracked()
    assert any(rel.startswith("samples/uls/l_mw_fri/") for rel in tracked)
    assert any(rel.startswith("samples/uls/l_mi_fri/") for rel in tracked)
    assert not any(rel.startswith("samples/l_mw_fri") for rel in tracked)
    assert not any(rel.startswith("samples/l_mi_fri") for rel in tracked)
