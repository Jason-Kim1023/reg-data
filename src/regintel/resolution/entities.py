"""Exact-FRN merges happen at ingest. Name-only matches wait. Affiliates are never same_as."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from typing import Any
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


_MIN_NAME_CHARS = 3
_DEFAULT_BATCH = 2000
_BLOCK_CAP = 500
_NAME_QUEUE_CAP = 25


def _name_is_specific(name: str) -> bool:
    """A one- or two-character name is not enough to merge on."""
    return len(name.strip()) >= _MIN_NAME_CHARS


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
    if not _name_is_specific(norm):
        return None
    rows = all_(
        session,
        """
        SELECT p.entity_id, p.normalized_name, p.display_name, p.provenance_id,
               e.created_at, i.value AS frn
          FROM canonical.party_v p
          JOIN canonical.entity e ON e.entity_id = p.entity_id
          LEFT JOIN canonical.identifier i
            ON i.entity_id = p.entity_id
           AND i.scheme = :scheme
           AND i.superseded_at IS NULL
         WHERE p.superseded_at IS NULL
           AND p.normalized_name = :norm
        """,
        scheme=scheme,
        norm=norm,
    )
    parties = list(_group_parties([dict(row) for row in rows]).values())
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


_ELIGIBLE_NAMES = """
WITH sized AS (
  SELECT p.normalized_name,
         count(DISTINCT p.entity_id) AS parties,
         count(DISTINCT i.value) AS identifiers
    FROM canonical.party_v p
    LEFT JOIN canonical.identifier i
      ON i.entity_id = p.entity_id
     AND i.scheme = :scheme
     AND i.superseded_at IS NULL
   WHERE p.superseded_at IS NULL
     AND char_length(btrim(p.normalized_name)) >= :min_len
   GROUP BY p.normalized_name
)
SELECT normalized_name
  FROM sized
 WHERE parties > 1
   AND identifiers <= 1
 ORDER BY normalized_name
 LIMIT :lim
"""

_ELIGIBLE_COUNT = """
WITH sized AS (
  SELECT p.normalized_name,
         count(DISTINCT p.entity_id) AS parties,
         count(DISTINCT i.value) AS identifiers
    FROM canonical.party_v p
    LEFT JOIN canonical.identifier i
      ON i.entity_id = p.entity_id
     AND i.scheme = :scheme
     AND i.superseded_at IS NULL
   WHERE p.superseded_at IS NULL
     AND char_length(btrim(p.normalized_name)) >= :min_len
   GROUP BY p.normalized_name
)
SELECT COALESCE(SUM(parties - 1), 0) AS merged, COUNT(*) AS groups
  FROM sized
 WHERE parties > 1
   AND identifiers <= 1
"""


def _commit(session: Session, enabled: bool) -> None:
    if enabled:
        session.commit()


def merge_duplicate_parties(
    session: Session,
    *,
    scheme: str = "fcc.frn",
    dry_run: bool = False,
    batch_size: int = _DEFAULT_BATCH,
    commit: bool = True,
) -> dict[str, int]:
    """Supersede extra parties that share a normalized name and at most one FRN.

    The survivor keeps the FRN when one of the group has it, otherwise the
    oldest party. Identifiers and current relationships move to the survivor.
    A name of two characters or fewer is not merged. Two FRNs under one name
    stay split. Each batch commits, so a stopped run resumes from the parties
    that are still current.
    """
    size = max(1, int(batch_size))
    if dry_run:
        row = first(session, _ELIGIBLE_COUNT, scheme=scheme, min_len=_MIN_NAME_CHARS) or {}
        return {"merged": int(row.get("merged") or 0), "groups": int(row.get("groups") or 0)}
    merged = 0
    groups_merged = 0
    while True:
        names = [
            str(row["normalized_name"])
            for row in all_(session, _ELIGIBLE_NAMES, scheme=scheme, min_len=_MIN_NAME_CHARS, lim=size)
        ]
        if not names:
            break
        members = all_(
            session,
            """
            SELECT p.entity_id, p.normalized_name, p.display_name, p.provenance_id,
                   e.created_at, i.value AS frn
              FROM canonical.party_v p
              JOIN canonical.entity e ON e.entity_id = p.entity_id
              LEFT JOIN canonical.identifier i
                ON i.entity_id = p.entity_id
               AND i.scheme = :scheme
               AND i.superseded_at IS NULL
             WHERE p.superseded_at IS NULL
               AND p.normalized_name = ANY(CAST(:names AS text[]))
            """,
            scheme=scheme,
            names=names,
        )
        by_name: dict[str, list[dict]] = {}
        for party in _group_parties([dict(row) for row in members]).values():
            by_name.setdefault(str(party["normalized_name"]), []).append(party)
        pending = 0
        for group in by_name.values():
            distinct = {value for party in group for value in party["frns"]}
            if len(group) < 2 or len(distinct) > 1:
                continue
            groups_merged += 1
            with_frn = [party for party in group if party["frns"]]
            pool = with_frn or group
            pool.sort(key=lambda party: (party["created_at"], party["entity_id"].int))
            survivor = pool[0]["entity_id"]
            for party in group:
                if party["entity_id"] == survivor:
                    continue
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
                pending += 1
                if pending >= size:
                    _commit(session, commit)
                    pending = 0
        _commit(session, commit and pending > 0)
        if len(names) < size:
            break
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


def _pair(left: UUID, right: UUID) -> tuple[UUID, UUID]:
    return tuple(sorted((left, right), key=lambda item: item.int))


def _review_parties(session: Session, scheme: str) -> list[dict]:
    rows = all_(
        session,
        """
        SELECT p.entity_id, p.display_name, p.normalized_name, p.provenance_id, p.attrs, p.address,
               (SELECT i.value FROM canonical.identifier i
                 WHERE i.entity_id = p.entity_id AND i.scheme = :scheme AND i.superseded_at IS NULL
                 LIMIT 1) AS frn
          FROM canonical.party_v p
         WHERE p.superseded_at IS NULL
           AND char_length(btrim(p.normalized_name)) >= :min_len
        """,
        scheme=scheme,
        min_len=_MIN_NAME_CHARS,
    )
    return [dict(row) for row in rows]


def _flush_reviews(session: Session, pending: int, *, batch_size: int, commit: bool, dry_run: bool) -> int:
    if pending >= batch_size and not dry_run:
        _commit(session, commit)
        return 0
    return pending


def _different_frns(left: dict, right: dict) -> bool:
    """Two recorded FRNs mean two parties. A missing FRN does not prove that."""
    one = str(left.get("frn") or "")
    other = str(right.get("frn") or "")
    return bool(one and other and one != other)


def withdraw_review_run(session: Session, recorded_after: datetime) -> int:
    """Supersede human-queue rows recorded at or after a run's start.

    same_as and affiliate rows stay. The rows stay in the table with
    superseded_at set, so a later resolve can write a smaller queue.
    """
    result = exec_(
        session,
        """
        UPDATE resolution.assertion
           SET superseded_at = now()
         WHERE superseded_at IS NULL
           AND decision = 'unresolved'
           AND decided_by = 'queue:human'
           AND recorded_at >= :since
        """,
        since=recorded_after,
    )
    return int(result.rowcount or 0)


def queue_party_reviews(
    session: Session,
    parties: list[dict],
    rules: list[dict],
    *,
    batch_size: int = _DEFAULT_BATCH,
    commit: bool = True,
    dry_run: bool = False,
    block_cap: int = _BLOCK_CAP,
    name_cap: int = _NAME_QUEUE_CAP,
) -> dict[str, int]:
    """Queue name resemblances inside a shared token, and link declared affiliates.

    Pairs are compared only when they share a name token or an address token.
    A token shared by more than ``block_cap`` parties is skipped. Two parties
    with different FRNs are not paired. A name that has several FRNs is one
    queue row. Each name queues at most ``name_cap`` resemblance pairs.
    A resemblance is ``unresolved`` and is never merged. The cap counts a
    name on either side of a pair, so one popular name cannot fill the queue.
    """
    size = max(1, int(batch_size))
    cap = max(1, int(name_cap))
    queued = 0
    collapsed = 0
    affiliates = 0
    pending = 0
    seen: set[tuple[UUID, UUID]] = set()
    per_name: dict[str, int] = {}

    def remember(left: dict, right: dict, **assertion: Any) -> None:
        nonlocal pending
        pair = _pair(left["entity_id"], right["entity_id"])
        if pair in seen or left["entity_id"] == right["entity_id"]:
            return
        seen.add(pair)
        if not dry_run:
            _assert(session, entity_a=left["entity_id"], entity_b=right["entity_id"], **assertion)
        pending = _flush_reviews(session, pending + 1, batch_size=size, commit=commit, dry_run=dry_run)

    by_frn: dict[str, list[dict]] = {}
    for party in parties:
        if party.get("frn"):
            by_frn.setdefault(str(party["frn"]), []).append(party)
    for group in by_frn.values():
        for index, left in enumerate(group):
            for right in group[index + 1 :]:
                remember(
                    left,
                    right,
                    decision="same_as",
                    score=1.0,
                    features={"frn_exact": 1.0},
                    decided_by="policy:auto_exact_frn",
                )

    for rule in rules:
        lefts = [party for party in parties if _matches_endpoint(party, rule["left"])]
        rights = [party for party in parties if _matches_endpoint(party, rule["right"])]
        for left in lefts:
            for right in rights:
                pair = _pair(left["entity_id"], right["entity_id"])
                if pair in seen or left["entity_id"] == right["entity_id"]:
                    continue
                if not dry_run and left.get("provenance_id") is not None:
                    link_relationship(
                        session,
                        rel_type="affiliated_with",
                        from_id=left["entity_id"],
                        to_id=right["entity_id"],
                        provenance_id=left["provenance_id"],
                        valid_from=datetime.now(UTC),
                        basis="inferred",
                        confidence=0.8,
                        supporting=[right["provenance_id"]] if right.get("provenance_id") else None,
                    )
                remember(
                    left,
                    right,
                    decision="related",
                    score=0.8,
                    features={"affiliate_family": 1.0, "frn_exact": 0.0},
                    decided_by="policy:affiliated_with",
                )
                affiliates += 1

    by_name: dict[str, list[dict]] = {}
    for party in parties:
        norm = str(party.get("normalized_name") or "").strip()
        if norm:
            by_name.setdefault(norm, []).append(party)
    for norm, group in by_name.items():
        frns = {str(party["frn"]) for party in group if party.get("frn")}
        if len(frns) < 2:
            continue
        ordered = sorted(group, key=lambda party: party["entity_id"].int)
        remember(
            ordered[0],
            ordered[1],
            decision="unresolved",
            score=0.5,
            features={"same_name": norm, "distinct_frns": len(frns), "frn_conflict": 1.0},
            decided_by="queue:human",
        )
        collapsed += 1
        queued += 1

    blocks: dict[str, dict[UUID, dict]] = {}
    for party in parties:
        tokens: set[str] = set()
        for label in _names(party):
            tokens.update(tok for tok in name_tokens(label) if len(tok) >= 3)
        for tok in name_tokens(_address_text(party)):
            if len(tok) >= 4:
                tokens.add(f"addr:{tok}")
        for tok in tokens:
            blocks.setdefault(tok, {})[party["entity_id"]] = party
    for members in blocks.values():
        group = list(members.values())
        if len(group) < 2 or len(group) > block_cap:
            continue
        for index, left in enumerate(group):
            for right in group[index + 1 :]:
                pair = _pair(left["entity_id"], right["entity_id"])
                if pair in seen or _different_frns(left, right):
                    continue
                left_name = str(left.get("normalized_name") or "")
                right_name = str(right.get("normalized_name") or "")
                if per_name.get(left_name, 0) >= cap or per_name.get(right_name, 0) >= cap:
                    continue
                left_names = _names(left)
                right_names = _names(right)
                sim = max(name_similarity(a, b) for a in left_names for b in right_names)
                addr = address_similarity(left, right)
                if sim < 0.66 and not (addr >= 0.8 and sim >= 0.3):
                    continue
                score = max(sim, addr * 0.9)
                remember(
                    left,
                    right,
                    decision="unresolved",
                    score=round(min(score, 0.99), 4),
                    features={"name_sim": round(sim, 4), "address_sim": round(addr, 4), "frn_exact": 0.0},
                    decided_by="queue:human",
                )
                per_name[left_name] = per_name.get(left_name, 0) + 1
                if right_name != left_name:
                    per_name[right_name] = per_name.get(right_name, 0) + 1
                queued += 1
    if pending and not dry_run:
        _commit(session, commit)
    return {"queued": queued, "affiliates": affiliates, "collapsed": collapsed}


def resolve_parties(
    session: Session,
    specs: list[dict] | None = None,
    *,
    scheme: str = "fcc.frn",
    batch_size: int = _DEFAULT_BATCH,
    commit: bool = True,
    dry_run: bool = False,
    withdraw_after: datetime | None = None,
) -> dict[str, int]:
    """Exact normalized name, and an FRN that agrees with that name, become one party.

    A resemblance that is not the same normalized name is queued inside a shared
    token block. Parties with different FRNs are not paired. A name with several
    FRNs is one queue row. Affiliates are linked with affiliated_with and are never same_as.
    Batches commit, so a stopped run can be started again.
    ``withdraw_after`` supersedes queue rows recorded at or after that time.
    """
    withdrawn = 0
    if withdraw_after is not None and not dry_run:
        withdrawn = withdraw_review_run(session, withdraw_after)
    merged = merge_duplicate_parties(
        session, scheme=scheme, dry_run=dry_run, batch_size=batch_size, commit=commit
    )
    parties = _review_parties(session, scheme)
    review = queue_party_reviews(
        session,
        parties,
        affiliate_rules(specs),
        batch_size=batch_size,
        commit=commit,
        dry_run=dry_run,
    )
    same_as = int(
        scalar(
            session,
            "SELECT count(*) FROM resolution.assertion WHERE decision = 'same_as' AND superseded_at IS NULL",
        )
        or 0
    )
    return {
        "queued": int(review["queued"]),
        "collapsed": int(review["collapsed"]),
        "affiliates": int(review["affiliates"]),
        "same_as": same_as,
        "merged": int(merged["merged"]),
        "withdrawn": withdrawn,
    }
