"""Exact-FRN merges happen at ingest. Name-only matches wait. Affiliates are never same_as."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy.orm import Session

from regintel.db import all_, exec_, scalar
from regintel.ingest.canonical import link_relationship, normalize_name
from regintel.runtime.platform import put_artifact


def _order(a: UUID, b: UUID) -> tuple[UUID, UUID]:
    if a.int == b.int:
        raise ValueError("same entity")
    return (a, b) if a.int < b.int else (b, a)


def _assert(
    session: Session,
    *,
    entity_a: UUID,
    entity_b: UUID,
    decision: str,
    score: float,
    features: dict,
    decided_by: str,
) -> None:
    left, right = _order(entity_a, entity_b)
    artifact_id = put_artifact(
        session,
        artifact_type="EntityMatchProposal",
        lineage_key=f"party/{left}/{right}",
        payload={"decision": decision, "score": score, "features": features},
        agent="resolution",
        status="submitted",
        confidence=score,
    )
    exec_(
        session,
        """
        INSERT INTO resolution.assertion (
            entity_a, entity_b, decision, score, features, match_artifact_id, decided_by
        ) VALUES (
            :a, :b, :decision, :score, CAST(:features AS jsonb), :artifact, :who
        )
        ON CONFLICT (entity_a, entity_b) WHERE superseded_at IS NULL DO NOTHING
        """,
        a=left,
        b=right,
        decision=decision,
        score=score,
        features=json.dumps(features),
        artifact=artifact_id,
        who=decided_by,
    )


def load_parties(session: Session) -> list[dict]:
    rows = all_(
        session,
        """
        SELECT p.entity_id, p.display_name, p.normalized_name, p.provenance_id, p.attrs, p.address,
               (SELECT i.value FROM canonical.identifier i
                 WHERE i.entity_id = p.entity_id AND i.scheme = 'fcc.frn' AND i.superseded_at IS NULL
                 LIMIT 1) AS frn
          FROM canonical.party_v p
         WHERE p.superseded_at IS NULL
        """,
    )
    return [dict(r) for r in rows]


def _names(row: dict) -> list[str]:
    attrs = row.get("attrs") or {}
    if isinstance(attrs, str):
        attrs = json.loads(attrs)
    names = list(attrs.get("names") or [])
    if row["display_name"] not in names:
        names.append(row["display_name"])
    return names


def name_tokens(name: str) -> set[str]:
    return {tok for tok in normalize_name(name).split() if tok}


def name_similarity(left: str, right: str) -> float:
    a, b = name_tokens(left), name_tokens(right)
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _address_text(row: dict) -> str:
    raw = row.get("address")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return raw
    if isinstance(raw, dict):
        return " ".join(str(raw.get(k) or "") for k in ("street", "city", "region", "postal_code"))
    attrs = row.get("attrs") or {}
    if isinstance(attrs, str):
        attrs = json.loads(attrs)
    addr = attrs.get("address")
    if isinstance(addr, dict):
        return " ".join(str(addr.get(k) or "") for k in ("street", "city", "region", "postal_code"))
    return ""


def address_similarity(left: dict, right: dict) -> float:
    return name_similarity(_address_text(left), _address_text(right))


# Spec icfs.sat: FRN 0032990756 (Astranis Projects USA LLC) is affiliated with,
# never the same party as, ECFS filer Astranis Space Technologies Corp.
AFFILIATE_FRN = "0032990756"
AFFILIATE_OTHER = "astranis space technologies"


def _is_spec_affiliate(left: dict, right: dict) -> bool:
    frns = {left.get("frn"), right.get("frn")}
    if AFFILIATE_FRN not in frns:
        return False
    other = right if left.get("frn") == AFFILIATE_FRN else left
    blob = " ".join(normalize_name(n) for n in _names(other))
    return AFFILIATE_OTHER in blob


def resolve_parties(session: Session) -> dict[str, int]:
    """Exact FRN is a merge (already one entity). Name, address, and FRN-less pairs are queued.

    Affiliates are linked with affiliated_with and are never same_as.
    """
    parties = load_parties(session)
    queued = 0
    affiliates = 0
    seen: set[tuple[UUID, UUID]] = set()
    for i, left in enumerate(parties):
        for right in parties[i + 1 :]:
            if left["entity_id"] == right["entity_id"]:
                continue
            pair = tuple(sorted((left["entity_id"], right["entity_id"]), key=lambda u: u.int))
            if pair in seen:
                continue
            left_names = _names(left)
            right_names = _names(right)
            sim = max(name_similarity(a, b) for a in left_names for b in right_names)
            addr = address_similarity(left, right)
            same_frn = bool(left.get("frn") and left.get("frn") == right.get("frn"))
            if same_frn:
                # Ingest should already have collapsed these. If two rows remain, merge.
                _assert(
                    session,
                    entity_a=left["entity_id"],
                    entity_b=right["entity_id"],
                    decision="same_as",
                    score=1.0,
                    features={"frn_exact": 1.0, "name_sim": sim, "address_sim": addr},
                    decided_by="policy:auto_exact_frn",
                )
                seen.add(pair)
                continue
            if _is_spec_affiliate(left, right):
                _assert(
                    session,
                    entity_a=left["entity_id"],
                    entity_b=right["entity_id"],
                    decision="related",
                    score=0.8,
                    features={"affiliate_family": 1.0, "frn_exact": 0.0, "name_sim": sim},
                    decided_by="policy:affiliated_with",
                )
                link_relationship(
                    session,
                    rel_type="affiliated_with",
                    from_id=left["entity_id"],
                    to_id=right["entity_id"],
                    provenance_id=left["provenance_id"],
                    valid_from=datetime.now(UTC),
                    basis="inferred",
                    confidence=0.8,
                    supporting=[right["provenance_id"]],
                )
                affiliates += 1
                seen.add(pair)
                continue
            # A missing FRN, or only a name/address resemblance, is a review item. Never a merge.
            if sim >= 0.66 or (addr >= 0.8 and sim >= 0.3):
                score = max(sim, addr * 0.9)
                _assert(
                    session,
                    entity_a=left["entity_id"],
                    entity_b=right["entity_id"],
                    decision="unresolved",
                    score=round(min(score, 0.99), 4),
                    features={"name_sim": round(sim, 4), "address_sim": round(addr, 4), "frn_exact": 0.0},
                    decided_by="queue:human",
                )
                queued += 1
                seen.add(pair)
    same_as = int(
        scalar(
            session,
            "SELECT count(*) FROM resolution.assertion WHERE decision = 'same_as' AND superseded_at IS NULL",
        )
    )
    return {"queued": queued, "affiliates": affiliates, "same_as": same_as}
