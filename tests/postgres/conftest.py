"""Only use an explicitly supplied, disposable test database."""

import os
from dataclasses import replace
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from tests.services.test_sync_service import make_config


@pytest.fixture
def empty_db(tmp_path):
    dsn = os.environ.get("STOCKING_TEST_DSN")
    if not dsn:
        pytest.skip("set STOCKING_TEST_DSN to run PostgreSQL integration tests")
    schema = "stocking_test_" + uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:
            yield replace(
                make_config(tmp_path),
                state_prefix="test",
                state_database_url=make_conninfo(dsn, options=f"-c search_path={schema}"),
            )
        finally:
            admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


@pytest.fixture
def config(empty_db):
    from stocking_sheet_sync.infrastructure.migration import install

    install(empty_db, empty=True)
    return empty_db


@pytest.fixture
def db(config):
    from stocking_sheet_sync.infrastructure.postgres import database

    with database(config) as db:
        yield db
