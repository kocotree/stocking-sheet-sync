from unittest.mock import MagicMock

import psycopg
import pytest

from stocking_sheet_sync.infrastructure.postgres import connect
from stocking_sheet_sync.infrastructure.warehouse import SalesReader
from stocking_sheet_sync.settings import PostgresSettings, load_config, load_state_config
from tests.services.test_config import CONFIG_TEXT

APP = "postgresql://stocking_sheet_sync_app:pwd@db:6432/stocking_sheet_sync"
OWNER = "postgresql://stocking_sheet_sync_migrator:pwd@db:5432/stocking_sheet_sync"
JD = "postgresql://data_warehouse_rpa_app:pwd@db:6432/data_warehouse_rpa"


@pytest.fixture
def platform(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config").mkdir()
    (tmp_path / "config/config.toml").write_text(CONFIG_TEXT)
    for key, value in {
        "STOCK_SYNC_PLATFORM": "1",
        "DATABASE_URL": APP,
        "MIGRATION_DATABASE_URL": OWNER,
        "DATABASE_URL_DATA_WAREHOUSE_RPA": JD,
        "STATE_DATABASE_URL": "postgresql://other/local",
        "FEISHU_DATA_APP_ID": "test",
        "FEISHU_DATA_APP_SECRET": "x",
        "FEISHU_MESSAGE_APP_ID": "test",
        "FEISHU_MESSAGE_APP_SECRET": "x",
    }.items():
        monkeypatch.setenv(key, value)


def test_platform_routes_no_owner_in_runtime_and_no_pool_options(platform, monkeypatch):
    assert load_config().state_database_url == APP
    assert load_state_config().state_database_url == APP
    assert load_state_config(migration=True).state_database_url == OWNER
    mock = MagicMock()
    monkeypatch.setattr(psycopg, "connect", mock)
    connect(load_config())
    assert not mock.call_args.kwargs.get("options")
    assert mock.call_args.kwargs["prepare_threshold"] is None
    connect(load_state_config(migration=True))
    assert "statement_timeout" in mock.call_args.kwargs["options"]
    monkeypatch.delenv("MIGRATION_DATABASE_URL")
    with pytest.raises(ValueError):
        load_state_config(migration=True)
    monkeypatch.setenv("DATABASE_URL", OWNER)
    with pytest.raises(ValueError):
        load_config()
    monkeypatch.setenv("DATABASE_URL", JD)
    with pytest.raises(ValueError):
        load_config()


def test_platform_jd_readonly_and_restrict_tables(platform, monkeypatch):
    config = PostgresSettings.load()
    assert config.database == "data_warehouse_rpa" and config.port == 6432
    assert "pwd" not in repr(config)
    connect_mock = MagicMock()
    monkeypatch.setattr(psycopg, "connect", connect_mock)
    reader = SalesReader(None, config)
    source = {"connection": "postgres", "table": "jd_inventory_product_detail"}
    for field in ("table", "archive_table"):
        with pytest.raises(ValueError):
            reader._snapshot_read({**source, field: "unauthorized"}, "1", "true", ())
    connect_mock.assert_not_called()
    reader._snapshot_read(source, "1", "true", ())
    cn = connect_mock.return_value.__enter__.return_value
    sql = [call.args[0] for call in cn.execute.call_args_list]
    assert sql[0] == "SET TRANSACTION READ ONLY"
    assert "statement_timeout" in str(sql[1:-1])
    assert sql[-1].startswith("SELECT 1 FROM")
    assert not connect_mock.call_args.kwargs.get("options")
    assert not connect_mock.call_args.kwargs.get("autocommit")
    monkeypatch.setenv("DATABASE_URL_DATA_WAREHOUSE_RPA", APP)
    with pytest.raises(ValueError):
        PostgresSettings.load()
