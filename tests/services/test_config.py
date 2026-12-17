from pathlib import Path

import pytest

from stocking_sheet_sync.settings import load_config

CONFIG_TEXT = """
[feishu]
api_base_url = "https://open.feishu.cn"

[source]
app_token = "base-token"
table_id = "table-id"
link_field_name = "下单表格"
required_fields = { "状态" = "需求收集" }

[target]
backup_folder_token = "backup-folder"
folder_token = "folder-token"
copy_name_prefix = "市场部-"

[notifications]
open_ids = ["ou_first", "ou_second", "ou_first"]
failure_open_ids = ["ou_failure", "on_failure", "ou_failure"]

[redis]
key_prefix = "ss-test"

[web]
public_base_url = "https://stock-sync.example.com"

[runtime]
lock_ttl_seconds = 180
request_timeout_seconds = 20
max_retries = 4
log_level = "WARNING"
"""


@pytest.mark.parametrize("deadline", ["2027-09-30", "2027-02-30", "", 123])
def test_load_config_validates_record_specific_forecast_deadline(tmp_path, deadline):
    config_path = tmp_path / "config.toml"
    value = repr(deadline) if isinstance(deadline, str) else str(deadline)
    config_path.write_text(CONFIG_TEXT + f"\n[source.forecast_deadlines]\nrec_test = {value}\n")
    env = {
        "FEISHU_DATA_APP_ID": "cli_data",
        "FEISHU_DATA_APP_SECRET": "data-secret",
        "FEISHU_APP_ID": "cli_message",
        "FEISHU_APP_SECRET": "message-secret",
    }
    if deadline == "2027-09-30":
        loaded = load_config(env=env, config_path=config_path)
        assert getattr(loaded, "forecast_deadlines", {}) == {"rec_test": "2027-09-30"}
    else:
        with pytest.raises(ValueError, match="forecast_deadlines"):
            load_config(env=env, config_path=config_path)


@pytest.mark.parametrize("sheet_id", ["demo01", "not/a/sheet"])
def test_load_config_validates_explicit_record_sheet(tmp_path, sheet_id):
    p = tmp_path / "config.toml"
    p.write_text(CONFIG_TEXT + f'\n[source.sheet_ids]\nrec_test = "{sheet_id}"\n')
    env = {
        "FEISHU_DATA_APP_ID": "data",
        "FEISHU_DATA_APP_SECRET": "secret",
        "FEISHU_APP_ID": "message",
        "FEISHU_APP_SECRET": "secret",
    }
    if sheet_id == "demo01":
        assert getattr(load_config(env=env, config_path=p), "sheet_ids", {}) == {
            "rec_test": "demo01"
        }
    else:
        with pytest.raises(ValueError, match="sheet_ids"):
            load_config(env=env, config_path=p)


def test_load_config_separates_credentials_and_business_settings(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_text(CONFIG_TEXT, encoding="utf-8")

    config = load_config(
        env={
            "FEISHU_DATA_APP_ID": "cli_data",
            "FEISHU_DATA_APP_SECRET": "data-secret",
            "FEISHU_MESSAGE_APP_ID": "cli_message",
            "FEISHU_MESSAGE_APP_SECRET": "message-secret",
            "STATE_DATABASE_URL": "postgresql://pg.example/state",
            "WEBHOOK_SECRET": "webhook-secret",
        },
        config_path=config_path,
    )

    assert config.feishu_data_app_id == "cli_data"
    assert config.feishu_data_app_secret == "data-secret"
    assert config.feishu_message_app_id == "cli_message"
    assert config.feishu_message_app_secret == "message-secret"
    assert config.base_app_token == "base-token"
    assert config.required_fields == {"状态": "需求收集"}
    assert config.notify_open_ids == ("ou_first", "ou_second")
    assert config.failure_notify_open_ids == ("ou_failure", "on_failure")
    assert config.state_database_url == "postgresql://pg.example/state"
    assert config.state_prefix == "ss-test"
    assert config.lock_ttl_seconds == 180
    assert config.log_level == "WARNING"
    assert config.public_base_url == "https://stock-sync.example.com"
    assert config.webhook_secret == "webhook-secret"


def test_load_config_rejects_invalid_open_id(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        CONFIG_TEXT.replace('"ou_first", "ou_second", "ou_first"', '"anycross_user_1"'),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="格式错误"):
        load_config(
            env={
                "FEISHU_DATA_APP_ID": "cli_data",
                "FEISHU_DATA_APP_SECRET": "data-secret",
                "FEISHU_MESSAGE_APP_ID": "cli_message",
                "FEISHU_MESSAGE_APP_SECRET": "message-secret",
                "WEBHOOK_SECRET": "webhook-secret",
            },
            config_path=config_path,
        )


def test_load_config_supports_legacy_message_credentials(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_text(CONFIG_TEXT, encoding="utf-8")

    config = load_config(
        env={
            "FEISHU_DATA_APP_ID": "cli_data",
            "FEISHU_DATA_APP_SECRET": "data-secret",
            "FEISHU_APP_ID": "cli_message",
            "FEISHU_APP_SECRET": "message-secret",
            "WEBHOOK_SECRET": "webhook-secret",
        },
        config_path=config_path,
    )

    assert config.feishu_message_app_id == "cli_message"
    assert config.feishu_message_app_secret == "message-secret"


@pytest.mark.parametrize(
    "history,forecast,expected",
    [
        ("true", "false", (True, False)),
        ("false", "true", (False, True)),
        ("ON", "yes", (True, True)),
        ("0", "no", (False, False)),
    ],
)
def test_fill_switches_are_independent(tmp_path, history, forecast, expected):
    path = tmp_path / "config.toml"
    path.write_text(CONFIG_TEXT)
    env = {
        "FEISHU_DATA_APP_ID": "data",
        "FEISHU_DATA_APP_SECRET": "secret",
        "FEISHU_MESSAGE_APP_ID": "message",
        "FEISHU_MESSAGE_APP_SECRET": "secret",
        "FILL_HISTORY_ENABLED": history,
        "FILL_FORECAST_ENABLED": forecast,
    }
    cfg = load_config(env=env, config_path=path)
    assert (cfg.fill_history_enabled, cfg.fill_forecast_enabled) == expected
    env.pop("FILL_HISTORY_ENABLED")
    env.pop("FILL_FORECAST_ENABLED")
    cfg = load_config(env=env, config_path=path)
    assert not cfg.fill_history_enabled and not cfg.fill_forecast_enabled
    env["FILL_HISTORY_ENABLED"] = "flase"
    with pytest.raises(ValueError, match="FILL_HISTORY_ENABLED"):
        load_config(env=env, config_path=path)


def test_new_history_only_configuration_and_cleanup_limits(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(CONFIG_TEXT)
    env = {
        "FEISHU_DATA_APP_ID": "data",
        "FEISHU_DATA_APP_SECRET": "secret",
        "FEISHU_MESSAGE_APP_ID": "message",
        "FEISHU_MESSAGE_APP_SECRET": "secret",
        "FILL_NEW_HISTORY_ENABLED": "true",
    }
    cfg = load_config(env=env, config_path=path)
    assert cfg.fill_new_history_enabled
    assert not cfg.fill_history_enabled and not cfg.fill_forecast_enabled
    assert cfg.temp_max_files == 100 and cfg.temp_max_bytes == 1073741824
    env["FILL_NEW_HISTORY_ENABLED"] = "invalid"
    with pytest.raises(ValueError, match="FILL_NEW_HISTORY_ENABLED"):
        load_config(env=env, config_path=path)


def test_four_switches_and_explicit_old_flags_take_priority(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(CONFIG_TEXT)
    env = {
        "FEISHU_DATA_APP_ID": "data",
        "FEISHU_DATA_APP_SECRET": "secret",
        "FEISHU_MESSAGE_APP_ID": "message",
        "FEISHU_MESSAGE_APP_SECRET": "secret",
        "FILL_HISTORY_ENABLED": "true",
        "FILL_FORECAST_ENABLED": "true",
        "FILL_OLD_HISTORY_ENABLED": "false",
        "FILL_OLD_FORECAST_ENABLED": "false",
        "FILL_NEW_HISTORY_ENABLED": "true",
        "FILL_NEW_FORECAST_ENABLED": "true",
    }
    cfg = load_config(env=env, config_path=path)
    assert cfg.fill_new_history_enabled and cfg.fill_new_forecast_enabled
    assert not cfg.fill_history_enabled and not cfg.fill_forecast_enabled


def test_business_rules_are_loaded_from_sibling_file(tmp_path):
    from stocking_sheet_sync.settings import business_view

    runtime = tmp_path / "config.toml"
    runtime.write_text("[runtime]\nmax_retries = 3\n")
    (tmp_path / "rules.toml").write_text("[forecast.fallback]\nsku_count_below = 10\n")
    assert business_view(runtime, "forecast") == {"fallback": {"sku_count_below": 10}}
    (tmp_path / "rules.toml").unlink()
    with pytest.raises(FileNotFoundError, match="rules.toml"):
        business_view(runtime, "forecast")
