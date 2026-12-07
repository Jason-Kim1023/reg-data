"""Print the live schema and the overlap between it and a proposed change.

Every new table, column, view, or concept is reviewed here before a migration.
The review asks whether an existing concept already covers the change, whether
a cross-source query would still be one query, and whether the name matches
the ontology. The written record is an ADR plus, when `--record` is set, a
row in ontology.schema_proposal. A large shared-concept change stays on the
human gate. A small, justified addition can proceed after the ADR exists.
"""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy.orm import Session

from regintel.db import all_, first
from regintel.runtime.platform import put_artifact
from regintel.workflow.engine import audit

_STOP = {
    "v",
    "ext",
    "id",
    "key",
    "the",
    "and",
    "for",
    "table",
    "column",
    "view",
    "canonical",
    "raw",
    "doc",
    "workflow",
    "ontology",
    "registry",
    "graph",
    "audit",
    "quality",
    "search",
}


def tokens(name: str) -> set[str]:
    base = name.split(".")[-1]
    base = re.sub(r"(_v|_idx|_check)$", "", base.lower())
    parts = re.split(r"[^a-z0-9]+", base)
    return {part for part in parts if len(part) > 2 and part not in _STOP}


def overlap_candidates(
    tables: list[dict[str, Any]],
    concepts: list[dict[str, Any]],
    *,
    target: str,
    columns: list[str] | None = None,
) -> list[dict[str, str]]:
    """Names and columns that already look like the proposal."""
    wanted = tokens(target)
    found: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def add(kind: str, name: str, why: str) -> None:
        key = (kind, name)
        if key in seen:
            return
        seen.add(key)
        found.append({"kind": kind, "name": name, "why": why})

    for concept in concepts:
        shared = wanted & tokens(str(concept["concept_key"]))
        if shared:
            add(
                "concept",
                str(concept["concept_key"]),
                f"shares {', '.join(sorted(shared))} with {concept.get('canonical_table')}",
            )
    for table in tables:
        full = f"{table['schema']}.{table['name']}"
        shared = wanted & tokens(full)
        if shared:
            add("table", full, f"shares {', '.join(sorted(shared))}")
        existing = {str(column).lower() for column in table.get("columns") or []}
        for column in columns or []:
            if column.lower() in existing and (shared or full.endswith(target.split(".")[-1])):
                add("column", f"{full}.{column}", "column already exists on an overlapping table")
    return found


def load_catalog(session: Session) -> dict[str, Any]:
    tables: dict[str, dict[str, Any]] = {}
    for row in all_(
        session,
        """
        SELECT table_schema, table_name, column_name
          FROM information_schema.columns
         WHERE table_schema NOT IN ('pg_catalog', 'information_schema', 'public')
         ORDER BY table_schema, table_name, ordinal_position
        """,
    ):
        key = f"{row['table_schema']}.{row['table_name']}"
        item = tables.setdefault(
            key,
            {"schema": row["table_schema"], "name": row["table_name"], "columns": []},
        )
        item["columns"].append(row["column_name"])
    concepts = [
        dict(row)
        for row in all_(
            session,
            """
            SELECT concept_key, definition, canonical_table
              FROM ontology.concept
             ORDER BY concept_key
            """,
        )
    ]
    extensions = [
        dict(row)
        for row in all_(
            session,
            """
            SELECT extension_key, concept_key, physical_table, scope, scope_ref
              FROM ontology.extension
             ORDER BY extension_key
            """,
        )
    ]
    return {"tables": list(tables.values()), "concepts": concepts, "extensions": extensions}


def review_schema(session: Session, proposal: dict[str, Any] | None = None, *, record: bool = False) -> dict[str, Any]:
    catalog = load_catalog(session)
    payload: dict[str, Any] = {
        "concepts": [
            {
                "key": row["concept_key"],
                "table": row["canonical_table"],
                "definition": row["definition"],
            }
            for row in catalog["concepts"]
        ],
        "extensions": catalog["extensions"],
        "tables": [
            {"name": f"{row['schema']}.{row['name']}", "columns": row["columns"]}
            for row in catalog["tables"]
        ],
        "overlap": [],
    }
    if not proposal:
        audit(session, "regintel", "schema.review", "catalog", {"tables": len(payload["tables"])})
        return payload
    target = str(proposal.get("target") or proposal.get("name") or "")
    if not target:
        raise ValueError("proposal needs target")
    change_size = str(proposal.get("change_size") or "small")
    if change_size not in {"none", "small", "medium", "large"}:
        raise ValueError("change_size must be none, small, medium, or large")
    columns = [str(column) for column in proposal.get("columns") or []]
    overlap = overlap_candidates(catalog["tables"], catalog["concepts"], target=target, columns=columns)
    gate = "human" if change_size == "large" else "auto"
    payload.update(
        {
            "proposal": {
                "title": proposal.get("title") or target,
                "target": target,
                "kind": proposal.get("kind") or "table",
                "change_size": change_size,
                "why": proposal.get("why") or "",
                "alternatives": proposal.get("alternatives") or [],
                "columns": columns,
            },
            "overlap": overlap,
            "gate": gate,
            "questions": [
                "Does an existing concept or table already cover this, so this would be a second copy?",
                "Does a cross-source question such as 'all filings by entity X' stay one query?",
                "Does the name match the existing ontology (concept, _v version table, ext_ for a small extension)?",
            ],
        }
    )
    if record:
        payload["recorded"] = _record(session, payload["proposal"], overlap, gate)
    audit(session, "regintel", "schema.review", target, {"overlap": len(overlap), "gate": gate, "record": record})
    return payload


def _record(session: Session, proposal: dict[str, Any], overlap: list[dict], gate: str) -> dict[str, str]:
    title = str(proposal["title"])
    existing = first(session, "SELECT adr_id FROM ontology.adr WHERE title = :title", title=title)
    body = _adr_body(proposal, overlap, gate)
    if existing:
        return {"adr_id": str(existing["adr_id"]), "status": "already_recorded"}
    artifact_id = put_artifact(
        session,
        artifact_type="SchemaChangeProposal",
        lineage_key=f"schema/{proposal['target']}",
        payload=proposal,
        agent="schema_review",
        status="submitted",
    )
    status = "awaiting_review" if gate == "human" else "proposed"
    row = first(
        session,
        """
        INSERT INTO ontology.schema_proposal (
            artifact_id, ladder_level, change_size, target, status
        ) VALUES (
            :artifact, :ladder, :size, :target, :status
        )
        RETURNING proposal_id
        """,
        artifact=artifact_id,
        ladder=3 if gate == "human" else 1,
        size=proposal["change_size"],
        target=proposal["target"],
        status=status,
    )
    proposal_id = row["proposal_id"]
    adr = first(
        session,
        """
        INSERT INTO ontology.adr (title, proposal_id, body_md, status)
        VALUES (:title, :proposal, :body, 'proposed')
        RETURNING adr_id
        """,
        title=title,
        proposal=proposal_id,
        body=body,
    )
    return {"proposal_id": str(proposal_id), "adr_id": str(adr["adr_id"]), "status": status}


def _adr_body(proposal: dict[str, Any], overlap: list[dict], gate: str) -> str:
    alternatives = proposal.get("alternatives") or ["none recorded"]
    lines = [
        f"# {proposal['title']}",
        "",
        f"Target: `{proposal['target']}` ({proposal['kind']}).",
        f"Change size: {proposal['change_size']}. Gate: {gate}.",
        "",
        "## Why",
        "",
        str(proposal.get("why") or "No reason recorded."),
        "",
        "## Alternatives",
        "",
    ]
    for alternative in alternatives:
        lines.append(f"- {alternative}")
    lines.extend(["", "## Overlap with the current schema", ""])
    if not overlap:
        lines.append("- No existing concept, table, or column token matched this name.")
    for item in overlap:
        lines.append(f"- {item['kind']} `{item['name']}`: {item['why']}")
    lines.append("")
    return "\n".join(lines)
