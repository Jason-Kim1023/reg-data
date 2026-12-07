"""Grok CLI flags stay in one module. Verification against a binary is a VM step."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FLAGS = ("--disallowed-tools", "--max-turns", "--prompt-file")


def test_grok_cli_flags_live_only_in_the_runtime_module():
    hits: list[str] = []
    for path in (ROOT / "src" / "regintel").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if any(flag in text for flag in FLAGS):
            hits.append(str(path.relative_to(ROOT)))
    assert hits == ["src/regintel/agents/runtime.py"]
