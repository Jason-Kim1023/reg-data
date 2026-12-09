"""Merge duplicate events that are the same auction.

A later load used to open a second event when the first row had no natural
key. Awards stayed on the older event and bids landed on the new one.
`merge_duplicate_events` keeps the oldest current event for a source, kind,
and auction, and moves relationships and identifiers onto it. It is generic:
the auction token is `attrs.auction_id`, or the part of `event.natural_key`
before the first `|`. Events with no auction token are left alone.
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy.orm import Session

from regintel.db import all_, exec_


def fold_event(session: Session, extra: UUID, keep: UUID) -> None:
    """Move one current event onto another, then close the duplicate."""
    if extra == keep:
        return
    exec_(
        session,
        """
        UPDATE canonical.event_v AS keep
           SET attrs = keep.attrs
                || CASE
                     WHEN COALESCE(keep.attrs->>'auction_id', '') = ''
                      AND COALESCE(extra.attrs->>'auction_id', '') <> ''
                     THEN jsonb_build_object('auction_id', extra.attrs->>'auction_id')
                     ELSE '{}'::jsonb
                   END
                || CASE
                     WHEN COALESCE(keep.attrs->>'event_key', '') = ''
                      AND COALESCE(extra.attrs->>'event_key', '') <> ''
                     THEN jsonb_build_object('event_key', extra.attrs->>'event_key')
                     ELSE '{}'::jsonb
                   END
          FROM canonical.event_v AS extra
         WHERE keep.entity_id = :keep
           AND extra.entity_id = :extra
           AND keep.superseded_at IS NULL
           AND extra.superseded_at IS NULL
        """,
        keep=keep,
        extra=extra,
    )
    exec_(
        session,
        """
        UPDATE canonical.identifier AS moving
           SET entity_id = :keep
         WHERE moving.entity_id = :extra
           AND moving.superseded_at IS NULL
           AND NOT EXISTS (
                SELECT 1 FROM canonical.identifier AS kept
                 WHERE kept.entity_id = :keep
                   AND kept.scheme = moving.scheme
                   AND kept.value = moving.value
                   AND kept.superseded_at IS NULL
           )
        """,
        keep=keep,
        extra=extra,
    )
    exec_(
        session,
        """
        UPDATE canonical.identifier
           SET superseded_at = now()
         WHERE entity_id = :extra AND superseded_at IS NULL
        """,
        extra=extra,
    )
    exec_(
        session,
        """
        UPDATE graph.relationship_v AS rel
           SET superseded_at = now()
         WHERE rel.superseded_at IS NULL
           AND rel.from_entity_id = :extra
           AND EXISTS (
                SELECT 1 FROM graph.relationship_v AS kept
                 WHERE kept.superseded_at IS NULL
                   AND kept.version_id <> rel.version_id
                   AND kept.rel_type = rel.rel_type
                   AND kept.from_entity_id = :keep
                   AND kept.to_entity_id = CASE
                         WHEN rel.to_entity_id = :extra THEN :keep
                         ELSE rel.to_entity_id
                       END
           )
        """,
        keep=keep,
        extra=extra,
    )
    exec_(
        session,
        """
        UPDATE graph.relationship_v AS rel
           SET superseded_at = now()
         WHERE rel.superseded_at IS NULL
           AND rel.to_entity_id = :extra
           AND rel.from_entity_id <> :extra
           AND EXISTS (
                SELECT 1 FROM graph.relationship_v AS kept
                 WHERE kept.superseded_at IS NULL
                   AND kept.version_id <> rel.version_id
                   AND kept.rel_type = rel.rel_type
                   AND kept.to_entity_id = :keep
                   AND kept.from_entity_id = rel.from_entity_id
           )
        """,
        keep=keep,
        extra=extra,
    )
    exec_(
        session,
        """
        UPDATE graph.relationship_v
           SET from_entity_id = :keep
         WHERE from_entity_id = :extra AND superseded_at IS NULL
        """,
        keep=keep,
        extra=extra,
    )
    exec_(
        session,
        """
        UPDATE graph.relationship_v
           SET to_entity_id = :keep
         WHERE to_entity_id = :extra AND superseded_at IS NULL
        """,
        keep=keep,
        extra=extra,
    )
    exec_(
        session,
        """
        UPDATE canonical.event_v
           SET superseded_at = now()
         WHERE entity_id = :extra AND superseded_at IS NULL
        """,
        extra=extra,
    )


def merge_duplicate_events(session: Session) -> dict[str, int]:
    """Fold every current duplicate that shares a source, kind, and auction."""
    rows = all_(
        session,
        """
        WITH current_events AS (
          SELECT e.entity_id,
                 e.recorded_at,
                 e.event_kind,
                 p.source_id,
                 CASE
                   WHEN EXISTS (
                          SELECT 1 FROM canonical.identifier i
                           WHERE i.entity_id = e.entity_id
                             AND i.scheme = 'event.natural_key'
                             AND i.superseded_at IS NULL
                             AND i.value <> ''
                        )
                   THEN (
                          SELECT split_part(i.value, '|', 1)
                            FROM canonical.identifier i
                           WHERE i.entity_id = e.entity_id
                             AND i.scheme = 'event.natural_key'
                             AND i.superseded_at IS NULL
                             AND i.value <> ''
                           ORDER BY i.recorded_at
                           LIMIT 1
                        )
                   WHEN COALESCE(e.attrs->>'event_key', '') <> ''
                     THEN split_part(e.attrs->>'event_key', '|', 1)
                   WHEN COALESCE(e.attrs->>'auction_id', '') <> ''
                     THEN e.attrs->>'auction_id'
                   ELSE ''
                 END AS auction_token
            FROM canonical.event_v e
            JOIN evidence.provenance p ON p.provenance_id = e.provenance_id
           WHERE e.superseded_at IS NULL
        ),
        ranked AS (
          SELECT entity_id,
                 first_value(entity_id) OVER (
                   PARTITION BY source_id, event_kind, auction_token
                   ORDER BY recorded_at, entity_id
                 ) AS keep_id,
                 row_number() OVER (
                   PARTITION BY source_id, event_kind, auction_token
                   ORDER BY recorded_at, entity_id
                 ) AS n
            FROM current_events
           WHERE auction_token <> ''
        )
        SELECT entity_id, keep_id FROM ranked WHERE n > 1
        """,
    )
    for row in rows:
        fold_event(session, row["entity_id"], row["keep_id"])
    return {"merged": len(rows)}
