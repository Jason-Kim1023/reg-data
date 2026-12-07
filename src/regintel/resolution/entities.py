"""Exact-FRN merges happen at ingest. Name-only matches wait. Affiliates are never same_as."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy.orm import Session

from regintel.connectors.spec_loader import load_specs
from regintel.db import all_, exec_, first, scalar
from regintel.ingest.canonical import ensure_entity, find_by_identifier, link_relationship, normalize_name
from regintel.runtime.platform import put_artifact

_FRN_IN_ENDPOINT = re.compile(r"frn=(\d{10})")
_FILER_PREFIX = re.compile(r"^ECFS\s+filer\s+", re.IGNORECASE)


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


def _endpoint(text: str) -> dict:
    """A spec relationship end: an FRN, a name, or both."""
    frn_match = _FRN_IN_ENDPOINT.search(text)
    name_text = _FILER_PREFIX.sub("", text).strip()
    if name_text.startswith("Party("):
        name_text = ""
    return {"frn": frn_match.group(1) if frn_match else None, "name": normalize_name(name_text)}


def affiliate_rules(specs: list[dict] | None = None) -> list[dict]:
    """affiliated_with pairs declared on specs. No party name is hard-coded here."""
    rules = []
    for spec in load_specs() if specs is None else specs:
        mapping = spec.get("mapping") or {}
        for rel in mapping.get("relationships") or []:
            if rel.get("type") != "affiliated_with":
                continue
            rules.append(
                {
                    "left": _endpoint(str(rel.get("from") or "")),
                    "right": _endpoint(str(rel.get("to") or "")),
                }
            )
    return rules


def _party_blob(party: dict) -> str:
    return " ".join(normalize_name(name) for name in _names(party))


def _matches_endpoint(party: dict, endpoint: dict) -> bool:
    if endpoint.get("frn") and party.get("frn") == endpoint["frn"]:
        return True
    name = endpoint.get("name") or ""
    if len(name) < 4:
        return False
    blob = _party_blob(party)
    return bool(blob) and (name in blob or blob in name)


def _is_spec_affiliate(left: dict, right: dict, rules: list[dict]) -> bool:
    for rule in rules:
        straight = _matches_endpoint(left, rule["left"]) and _matches_endpoint(right, rule["right"])
        flipped = _matches_endpoint(left, rule["right"]) and _matches_endpoint(right, rule["left"])
        if straight or flipped:
            return True
    return False


def _party_rows(session: Session, scheme: str) -> list[dict]:
    rows = all_(
        session,
        """
        SELECT p.entity_id, p.normalized_name, p.display_name, p.provenance_id, p.version_id,
               e.created_at, i.value AS frn, i.identifier_id
          FROM canonical.party_v p
          JOIN canonical.entity e ON e.entity_id = p.entity_id
          LEFT JOIN canonical.identifier i
            ON i.entity_id = p.entity_id AND i.scheme = :scheme AND i.superseded_at IS NULL
         WHERE p.superseded_at IS NULL
        """,
        scheme=scheme,
    )
    return [dict(row) for row in rows]


def _group_parties(rows: list[dict]) -> dict[UUID, dict]:
    grouped: dict[UUID, dict] = {}
    for row in rows:
        bucket = grouped.setdefault(
            row["entity_id"],
            {
                "entity_id": row["entity_id"],
                "normalized_name": row["normalized_name"] or "",
                "display_name": row["display_name"] or "",
                "provenance_id": row["provenance_id"],
                "created_at": row["created_at"],
                "frns": set(),
            },
        )
        if row.get("frn"):
            bucket["frns"].add(str(row["frn"]))
    return grouped


def find_or_create_party(
    session: Session,
    *,
    name: str,
    frn: str = "",
    scheme: str = "fcc.frn",
    authority_id: UUID | None = None,
    jurisdiction: str = "US",
) -> UUID:
    """Reuse a party with this normalized name when FRNs do not conflict.

    An FRN that already belongs to a different normalized name is not this
    applicant's. A name that already has two different FRNs is not one party.
    """
    found = _party_for_name_and_frn(session, name=name, frn=frn, scheme=scheme)
    if found is not None:
        return found
    return ensure_entity(session, "Party", jurisdiction=jurisdiction, authority_id=authority_id)


def _party_for_name_and_frn(session: Session, *, name: str, frn: str, scheme: str) -> UUID | None:
    norm = normalize_name(name)
    if frn:
        owner = find_by_identifier(session, scheme, frn)
        if owner is not None:
            owner_row = first(
                session,
                """
                SELECT normalized_name FROM canonical.party_v
                 WHERE entity_id = :entity AND superseded_at IS NULL
                """,
                entity=owner,
            )
            owner_norm = str((owner_row or {}).get("normalized_name") or "").strip()
            if not owner_norm or owner_norm == norm:
                return owner
    if not norm:
        return None
    parties = [
        party
        for party in _group_parties(_party_rows(session, scheme)).values()
        if party["normalized_name"] == norm
    ]
    if not parties:
        return None
    distinct = {value for party in parties for value in party["frns"]}
    if frn and frn in distinct:
        chosen = [party for party in parties if frn in party["frns"]]
    elif frn and distinct:
        chosen = [party for party in parties if not party["frns"]]
        if not chosen:
            return None
    elif len(distinct) > 1:
        chosen = [party for party in parties if not party["frns"]]
        if not chosen:
            return None
    else:
        chosen = [party for party in parties if party["frns"]] or parties
    chosen.sort(key=lambda party: (party["created_at"], party["entity_id"].int))
    return chosen[0]["entity_id"]


def merge_duplicate_parties(session: Session, *, scheme: str = "fcc.frn", dry_run: bool = False) -> dict[str, int]:
    """Supersede extra parties that share a normalized name and at most one FRN.

    The survivor keeps the FRN when one of the group has it, otherwise the
    oldest party. Identifiers and current relationships move to the survivor.
    A name with two FRNs stays split. Fuzzy names are not merged here.
    """
    groups: dict[str, list[dict]] = {}
    for party in _group_parties(_party_rows(session, scheme)).values():
        if not party["normalized_name"]:
            continue
        groups.setdefault(party["normalized_name"], []).append(party)
    merged = 0
    groups_merged = 0
    for members in groups.values():
        if len(members) < 2:
            continue
        distinct = {value for party in members for value in party["frns"]}
        if len(distinct) > 1:
            continue
        groups_merged += 1
        with_frn = [party for party in members if party["frns"]]
        pool = with_frn or members
        pool.sort(key=lambda party: (party["created_at"], party["entity_id"].int))
        survivor = pool[0]["entity_id"]
        for party in members:
            if party["entity_id"] == survivor:
                continue
            if not dry_run:
                _repoint_party(session, party["entity_id"], survivor)
                _assert(
                    session,
                    entity_a=survivor,
                    entity_b=party["entity_id"],
                    decision="same_as",
                    score=1.0,
                    features={"normalized_name": 1.0, "frn_conflict": 0.0},
                    decided_by="policy:exact_normalized_name",
                )
            merged += 1
    return {"merged": merged, "groups": groups_merged}


def _repoint_party(session: Session, duplicate: UUID, survivor: UUID) -> None:
    identifiers = all_(
        session,
        """
        SELECT identifier_id, scheme, value
          FROM canonical.identifier
         WHERE entity_id = :entity AND superseded_at IS NULL
        """,
        entity=duplicate,
    )
    for identifier in identifiers:
        held = first_identifier(session, survivor, str(identifier["scheme"]), str(identifier["value"]))
        if held:
            exec_(
                session,
                """
                UPDATE canonical.identifier
                   SET superseded_at = GREATEST(recorded_at, clock_timestamp())
                 WHERE identifier_id = :id
                """,
                id=identifier["identifier_id"],
            )
            continue
        exec_(
            session,
            "UPDATE canonical.identifier SET entity_id = :survivor WHERE identifier_id = :id",
            survivor=survivor,
            id=identifier["identifier_id"],
        )
    relationships = all_(
        session,
        """
        SELECT version_id, rel_type, from_entity_id, to_entity_id, confidence, basis,
               valid_from, provenance_id
          FROM graph.relationship_v
         WHERE superseded_at IS NULL
           AND (from_entity_id = :entity OR to_entity_id = :entity)
        """,
        entity=duplicate,
    )
    for rel in relationships:
        exec_(
            session,
            """
            UPDATE graph.relationship_v
               SET superseded_at = GREATEST(recorded_at, clock_timestamp())
             WHERE version_id = :id
            """,
            id=rel["version_id"],
        )
        new_from = survivor if rel["from_entity_id"] == duplicate else rel["from_entity_id"]
        new_to = survivor if rel["to_entity_id"] == duplicate else rel["to_entity_id"]
        if new_from == new_to or rel["provenance_id"] is None:
            continue
        link_relationship(
            session,
            rel_type=str(rel["rel_type"]),
            from_id=new_from,
            to_id=new_to,
            provenance_id=rel["provenance_id"],
            valid_from=rel["valid_from"],
            basis=str(rel["basis"] or "observed"),
            confidence=float(rel["confidence"] or 1.0),
        )
    exec_(
        session,
        """
        UPDATE canonical.party_v
           SET superseded_at = GREATEST(recorded_at, clock_timestamp())
         WHERE entity_id = :entity AND superseded_at IS NULL
        """,
        entity=duplicate,
    )


def first_identifier(session: Session, entity_id: UUID, scheme: str, value: str):
    return first(
        session,
        """
        SELECT identifier_id FROM canonical.identifier
         WHERE entity_id = :entity AND scheme = :scheme AND value = :value
           AND superseded_at IS NULL
        """,
        entity=entity_id,
        scheme=scheme,
        value=value,
    )


def resolve_parties(
    session: Session, specs: list[dict] | None = None, *, scheme: str = "fcc.frn"
) -> dict[str, int]:
    """Exact normalized name, and an FRN that agrees with that name, become one party.

    A resemblance that is not the same normalized name is queued. Affiliates
    are linked with affiliated_with and are never same_as.
    """
    merged = merge_duplicate_parties(session, scheme=scheme)
    parties = load_parties(session)
    rules = affiliate_rules(specs)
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
            if _is_spec_affiliate(left, right, rules):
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
    return {"queued": queued, "affiliates": affiliates, "same_as": same_as, "merged": int(merged["merged"])}
