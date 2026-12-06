"""Session-scoped Postgres (pgvector 17) and a truncated database per test."""

from __future__ import annotations

import os
from collections.abc import Iterator

import psycopg
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

os.environ.setdefault("REGINTEL_ALLOW_DEMO_KEY", "1")
os.environ.setdefault("REGINTEL_LIVE_HTTP", "0")
os.environ.setdefault("AGENT_RUNTIME", "fixture")
os.environ.setdefault("REGINTEL_HISTORY_MODE", "sample")
os.environ.setdefault("OBJECT_STORE_URL", "file:///tmp/regintel-objects")
os.environ.setdefault(
    "DATABASE_URL",
    "postgresql+psycopg://regintel:regintel@127.0.0.1:5432/regintel_test",
)


def admin_dsn() -> str:
    """Admin connection used to create the test database.

    REGINTEL_ADMIN_DSN overrides the host and port. The default stays on
    127.0.0.1:5432, which is the compose mapping.
    """
    return os.environ.get(
        "REGINTEL_ADMIN_DSN",
        "postgresql://regintel:regintel@127.0.0.1:5432/regintel",
    )


def _ensure_database() -> str:
    url = os.environ["DATABASE_URL"]
    admin = admin_dsn()
    with psycopg.connect(admin, autocommit=True) as conn:
        exists = conn.execute("SELECT 1 FROM pg_database WHERE datname = 'regintel_test'").fetchone()
        if not exists:
            conn.execute("CREATE DATABASE regintel_test")
    return url


@pytest.fixture(scope="session")
def engine():
    url = _ensure_database()
    os.environ["DATABASE_URL"] = url
    from alembic import command
    from alembic.config import Config

    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "head")
    eng = create_engine(url, future=True)
    yield eng
    eng.dispose()


def truncate(engine) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                DO $$ DECLARE r record;
                BEGIN
                  FOR r IN
                    SELECT schemaname, tablename FROM pg_tables
                     WHERE schemaname NOT IN ('pg_catalog', 'information_schema')
                       AND NOT (schemaname = 'public' AND tablename = 'alembic_version')
                  LOOP
                    EXECUTE format('TRUNCATE TABLE %I.%I RESTART IDENTITY CASCADE', r.schemaname, r.tablename);
                  END LOOP;
                END $$;
                """
            )
        )


@pytest.fixture
def db(engine) -> Iterator[Session]:
    truncate(engine)
    session = Session(engine)
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
