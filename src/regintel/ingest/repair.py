"""Undo a parse-version bump that retired rows it did not read.

A version bump used to supersede every older row of the same source and
record type, then stamp those rows with the new version so their own file
would not be read again. `restore_retired_parses` puts back a file whose
facts are all superseded when another file of that source and record type
still has current facts. A second run finds those facts current and does
nothing.
"""

from __future__ import annotations

import json

from sqlalchemy.orm import Session

from regintel.db import all_, exec_, first
from regintel.ingest.tabular import _FACT_TABLES
from regintel.workflow.engine import audit

_OWNER = {table: "entity_id" for table in _FACT_TABLES}
_OWNER["graph.relationship_v"] = "relationship_id"


def restore_retired_parses(session: Session, *, dry_run: bool = False) -> dict:
    """Restore facts retired by a parse that did not read their file.

    Records that still have a current fact are left as they are. So is a
    source whose every file of that record type was superseded: there is no
    surviving file to tell a deliberate clear from the bad bump.
    """
    rows = all_(
        session,
        """
        SELECT source_record_id, source_id, record_type, natural_key, locator
          FROM raw.source_record
         WHERE locator ? 'parser_version'
        """,
    )
    groups: dict[tuple, list] = {}
    for row in rows:
        groups.setdefault(_group_key(row), []).append(row)
    prepared = []
    survivors: set[tuple] = set()
    for key, members in groups.items():
        current, retired = _split_group(session, members)
        prepared.append((key, current, retired))
        if current:
            survivors.add((key[0], key[1]))
    restored = 0
    facts = 0
    for key, current, retired in prepared:
        if current or not retired or (key[0], key[1]) not in survivors:
            continue
        for member in retired:
            brought_back = _restore_record(session, int(member["source_record_id"]), dry_run=dry_run)
            if not brought_back:
                continue
            restored += 1
            facts += brought_back
            if not dry_run:
                exec_(
                    session,
                    """
                    UPDATE raw.source_record
                       SET locator = locator - 'parser_version'
                     WHERE source_record_id = :id
                    """,
                    id=member["source_record_id"],
                )
    payload = {"ok": True, "restored": restored, "facts": facts, "dry_run": dry_run}
    audit(session, "regintel", "repair.parses", "all", payload)
    return payload


def _group_key(row) -> tuple:
    locator = _locator(row.get("locator"))
    url = str(locator.get("url") or "")
    if url:
        origin = f"url:{url}"
    else:
        origin = "key:" + str(row.get("natural_key") or "").split(":", 1)[0]
    return (row["source_id"], row["record_type"], origin)


def _locator(value) -> dict:
    if isinstance(value, str):
        return json.loads(value)
    return value or {}


def _split_group(session: Session, members: list) -> tuple[int, list]:
    current = 0
    retired = []
    for member in members:
        state = _fact_state(session, int(member["source_record_id"]))
        if state == "current":
            current += 1
        elif state == "retired":
            retired.append(member)
    return current, retired


def _fact_state(session: Session, record_id: int) -> str:
    """current when any linked fact is still live, retired when every fact is superseded."""
    saw = False
    for fact in _facts(session, record_id):
        table = str(fact["fact_table"])
        if table not in _OWNER:
            continue
        saw = True
        live = first(
            session,
            f"""
            SELECT 1 AS n FROM {table}
             WHERE version_id = :version AND superseded_at IS NULL
            """,
            version=fact["fact_version_id"],
        )
        if live:
            return "current"
    return "retired" if saw else "empty"


def _facts(session: Session, record_id: int):
    return all_(
        session,
        """
        SELECT fe.fact_table, fe.fact_version_id
          FROM evidence.fact_evidence fe
          JOIN evidence.provenance p ON p.provenance_id = fe.provenance_id
         WHERE p.source_record_id = :id
        """,
        id=record_id,
    )


def _restore_record(session: Session, record_id: int, *, dry_run: bool) -> int:
    """Clear superseded_at on the latest version of each fact that has no current one."""
    by_table: dict[str, None] = {}
    for fact in _facts(session, record_id):
        table = str(fact["fact_table"])
        if table in _OWNER:
            by_table[table] = None
    restored = 0
    for table in by_table:
        owner = _OWNER[table]
        versions = all_(
            session,
            f"""
            SELECT v.version_id, v.{owner} AS owner, v.recorded_at, v.superseded_at
              FROM {table} v
              JOIN evidence.fact_evidence fe
                ON fe.fact_version_id = v.version_id
               AND fe.fact_table = :table
              JOIN evidence.provenance p ON p.provenance_id = fe.provenance_id
             WHERE p.source_record_id = :id
            """,
            table=table,
            id=record_id,
        )
        latest: dict = {}
        for version in versions:
            previous = latest.get(version["owner"])
            if previous is None or version["recorded_at"] >= previous["recorded_at"]:
                latest[version["owner"]] = version
        for version in latest.values():
            if version["superseded_at"] is None:
                continue
            blocked = first(
                session,
                f"""
                SELECT 1 AS n FROM {table}
                 WHERE {owner} = :owner
                   AND version_id <> :version
                   AND (superseded_at IS NULL OR recorded_at > :recorded)
                """,
                owner=version["owner"],
                version=version["version_id"],
                recorded=version["recorded_at"],
            )
            if blocked:
                continue
            restored += 1
            if not dry_run:
                exec_(
                    session,
                    f"""
                    UPDATE {table}
                       SET superseded_at = NULL
                     WHERE version_id = :version AND superseded_at IS NOT NULL
                    """,
                    version=version["version_id"],
                )
    return restored
