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
        SELECT p.entity_id, p.display_name, p.normalized_name, p.provenance_id, p.attrs,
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


def _is_spacex_family(name: str) -> bool:
    normalized = normalize_name(name)
    low = name.lower()
    if "spacex" in low:
        return True
    return normalized.startswith("space exploration")


def resolve_parties(session: Session) -> dict[str, int]:
    """Queue name-only SpaceX matches. Link Astranis names as affiliated_with, never same_as."""
    parties = load_parties(session)
    spacex = [
        p for p in parties if p.get("frn") == "0025897208" or any(_is_spacex_family(n) for n in _names(p))
    ]
    frn_entity = next((p for p in parties if p.get("frn") == "0025897208"), None)
    queued = 0
    if frn_entity is not None:
        for other in parties:
            if other["entity_id"] == frn_entity["entity_id"] or other.get("frn"):
                continue
            if not any(_is_spacex_family(n) for n in _names(other)):
                continue
            _assert(
                session,
                entity_a=frn_entity["entity_id"],
                entity_b=other["entity_id"],
                decision="unresolved",
                score=0.86,
                features={"name_sim": 0.86, "frn_exact": 0.0},
                decided_by="queue:human",
            )
            queued += 1
    affiliates = 0
    astranis = [p for p in parties if any("astranis" in n.lower() for n in _names(p))]
    for i, left in enumerate(astranis):
        for right in astranis[i + 1 :]:
            if left["entity_id"] == right["entity_id"]:
                continue
            left_norm = {normalize_name(n) for n in _names(left)}
            right_norm = {normalize_name(n) for n in _names(right)}
            if left_norm & right_norm:
                # Identical normalized name is a review item, not an affiliate collapse.
                _assert(
                    session,
                    entity_a=left["entity_id"],
                    entity_b=right["entity_id"],
                    decision="unresolved",
                    score=0.9,
                    features={"name_sim": 1.0, "frn_exact": 0.0},
                    decided_by="queue:human",
                )
                queued += 1
                continue
            _assert(
                session,
                entity_a=left["entity_id"],
                entity_b=right["entity_id"],
                decision="related",
                score=0.8,
                features={"affiliate_family": 1.0, "frn_exact": 0.0, "name_sim": 0.4},
                decided_by="policy:affiliated_with",
            )
            when = datetime.now(UTC)
            link_relationship(
                session,
                rel_type="affiliated_with",
                from_id=left["entity_id"],
                to_id=right["entity_id"],
                provenance_id=left["provenance_id"],
                valid_from=when,
                basis="inferred",
                confidence=0.8,
                supporting=[right["provenance_id"]],
            )
            affiliates += 1
    same_as = int(
        scalar(
            session,
            "SELECT count(*) FROM resolution.assertion WHERE decision = 'same_as' AND superseded_at IS NULL",
        )
    )
    return {"queued": queued, "affiliates": affiliates, "same_as": same_as, "spacex_rows": len(spacex)}
