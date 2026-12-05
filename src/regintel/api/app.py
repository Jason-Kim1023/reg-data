"""Small read/write API for the slice. The review console can come later."""

from __future__ import annotations

from fastapi import FastAPI
from pydantic import BaseModel

from regintel.db import all_, session_scope, settings_engine

app = FastAPI(title="regintel", version="0.1.0")


class OnboardBody(BaseModel):
    target: str
    confirm_sample_backfill: bool = False


@app.get("/health")
def health() -> dict:
    return {"ok": True}


@app.get("/review/queue")
def review_queue() -> list[dict]:
    engine = settings_engine()
    with session_scope(engine) as session:
        rows = all_(
            session,
            """
            SELECT assertion_id, entity_a, entity_b, decision, score, decided_by
              FROM resolution.assertion
             WHERE superseded_at IS NULL AND decision = 'unresolved'
             ORDER BY recorded_at
            """,
        )
    return [dict(row) for row in rows]


@app.post("/onboard")
def onboard(body: OnboardBody) -> dict:
    from regintel.config import load_settings
    from regintel.runtime.onboard import onboard_target

    engine = settings_engine()
    with session_scope(engine) as session:
        result = onboard_target(
            session,
            body.target,
            settings=load_settings(),
            confirm_sample_backfill=body.confirm_sample_backfill,
        )
    return result.__dict__
