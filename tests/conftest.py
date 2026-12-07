"""Session-scoped Postgres (pgvector 17) and a truncated database per test."""

from __future__ import annotations

import os
from collections.abc import Iterator
from urllib.parse import urlparse, urlunparse

import psycopg
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

_DEFAULT_ADMIN = "postgresql://regintel:regintel@127.0.0.1:5432/regintel"
_DEFAULT_TEST = "postgresql+psycopg://regintel:regintel@127.0.0.1:5432/regintel_test"

os.environ.setdefault("REGINTEL_ALLOW_DEMO_KEY", "1")
os.environ.setdefault("REGINTEL_LIVE_HTTP", "0")
os.environ.setdefault("AGENT_RUNTIME", "fixture")
os.environ.setdefault("REGINTEL_HISTORY_MODE", "sample")
os.environ.setdefault("OBJECT_STORE_URL", "file:///tmp/regintel-objects")


def _libpq(url: str) -> str:
    for prefix in ("postgresql+psycopg://", "postgresql+psycopg2://"):
        if url.startswith(prefix):
            return "postgresql://" + url[len(prefix) :]
    return url


def test_url_from_admin(admin: str) -> str:
    """SQLAlchemy URL for regintel_test on the same server as the admin DSN."""
    parsed = urlparse(_libpq(admin))
    return urlunparse(("postgresql+psycopg", parsed.netloc, "/regintel_test", "", "", ""))


def admin_from_database_url(url: str) -> str:
    """Admin DSN on the host and port of DATABASE_URL, database name regintel."""
    parsed = urlparse(_libpq(url))
    if parsed.scheme not in {"postgresql", "postgres"} or not parsed.netloc:
        return _DEFAULT_ADMIN
    return urlunparse(("postgresql", parsed.netloc, "/regintel", "", "", ""))


def admin_dsn() -> str:
    """Admin connection used to create the test database.

    REGINTEL_ADMIN_DSN wins. Otherwise the host and port come from
    DATABASE_URL. With neither set, the default is 127.0.0.1:5432, the
    compose mapping. A 5433-only host sets one of those variables.
    """
    explicit = os.environ.get("REGINTEL_ADMIN_DSN")
    if explicit:
        return explicit
    database_url = os.environ.get("DATABASE_URL")
    if database_url:
        return admin_from_database_url(database_url)
    return _DEFAULT_ADMIN


def psql_dsn() -> str:
    """libpq URL for the test database, from DATABASE_URL."""
    return _libpq(os.environ.get("DATABASE_URL", _DEFAULT_TEST))


def database_name(url: str) -> str:
    """Database name from a SQLAlchemy or libpq URL, without query parameters."""
    return urlparse(_libpq(url)).path.lstrip("/").split("?")[0]


def assert_test_database(url: str) -> None:
    """Refuse to migrate or truncate any database whose name does not end in `_test`.

    `truncate` deletes every application table. A DATABASE_URL that points at
    the bench or production database must fail before a connection is used.
    """
    name = database_name(url)
    if not name.endswith("_test"):
        raise RuntimeError(
            f"refusing to use database {name!r}: tests only migrate and truncate a database whose name ends with _test"
        )


os.environ.setdefault(
    "DATABASE_URL",
    test_url_from_admin(os.environ["REGINTEL_ADMIN_DSN"])
    if os.environ.get("REGINTEL_ADMIN_DSN")
    else _DEFAULT_TEST,
)


def _ensure_database() -> str:
    url = os.environ["DATABASE_URL"]
    assert_test_database(url)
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
    assert_test_database(str(engine.url))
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
