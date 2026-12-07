"""Tests refuse any database whose name does not end in `_test`."""

from __future__ import annotations

import pytest

from conftest import assert_test_database, database_name


def test_database_name_ignores_the_driver_and_query():
    assert database_name("postgresql+psycopg://regintel:regintel@127.0.0.1:5433/regintel_test") == "regintel_test"
    assert database_name("postgresql://regintel:regintel@127.0.0.1:5432/regintel") == "regintel"


def test_truncate_refuses_a_database_that_is_not_a_test_database():
    with pytest.raises(RuntimeError, match="regintel"):
        assert_test_database("postgresql+psycopg://regintel:regintel@127.0.0.1:5433/regintel")


def test_a_name_ending_in_test_is_accepted():
    assert_test_database("postgresql://regintel:regintel@127.0.0.1:5432/regintel_test")
