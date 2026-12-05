"""SQLAlchemy 2 engine and small query helpers. Canonical tables are written with SQL."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from regintel.config import Settings, load_settings


def make_engine(url: str | None = None) -> Engine:
    return create_engine(url or load_settings().database_url, future=True, pool_pre_ping=True)


@contextmanager
def session_scope(engine: Engine | None = None) -> Iterator[Session]:
    eng = engine or make_engine()
    with Session(eng) as session:
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise


def exec_(session: Session, sql: str, **params: Any):
    return session.execute(text(sql), params)


def one(session: Session, sql: str, **params: Any):
    return session.execute(text(sql), params).mappings().one()


def first(session: Session, sql: str, **params: Any):
    return session.execute(text(sql), params).mappings().first()


def all_(session: Session, sql: str, **params: Any):
    return session.execute(text(sql), params).mappings().all()


def scalar(session: Session, sql: str, **params: Any):
    return session.execute(text(sql), params).scalar_one()


def settings_engine(settings: Settings | None = None) -> Engine:
    s = settings or load_settings()
    return make_engine(s.database_url)
