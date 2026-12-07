"""Filer names are free text. Individuals are PII; organizations are not."""

from __future__ import annotations

import re

ORG_MARKERS = (
    " llc",
    " l.l.c",
    " inc",
    " corp",
    " company",
    " ltd",
    " limited",
    " association",
    " bureau",
    " commission",
    " university",
    " foundation",
    " council",
    " institute",
    " department",
    " holdings",
    " technologies",
    " systems",
    " group",
    " press",
    " bank",
    " partners",
    " labs",
    " authority",
    " district",
    " county",
    " city of",
    " plc",
    " llp",
    " pllc",
    " gmbh",
    " ventures",
    " lp",
)

# A public-company suffix is an organization even when the words are title case.
_ORG_TOKENS = frozenset(
    {
        "llc",
        "inc",
        "corp",
        "ltd",
        "limited",
        "plc",
        "llp",
        "pllc",
        "gmbh",
        "ventures",
        "lp",
        "incorporated",
        "corporation",
        "company",
        "holdings",
        "partners",
        "group",
        "association",
    }
)


def classify_party(name: str) -> tuple[str, bool]:
    """Return (party_kind, is_pii). Individuals are persons and are PII."""
    raw = f" {name.lower()} "
    if any(marker in raw for marker in ORG_MARKERS):
        return "organization", False
    folded = [re.sub(r"[^a-z0-9]", "", tok.lower()) for tok in re.split(r"\s+", name.strip()) if tok]
    if any(tok in _ORG_TOKENS for tok in folded):
        return "organization", False
    tokens = [tok for tok in re.split(r"\s+", name.strip()) if tok]
    if 2 <= len(tokens) <= 4 and all(re.match(r"[A-Z]", tok) for tok in tokens):
        return "person", True
    return "organization", False
