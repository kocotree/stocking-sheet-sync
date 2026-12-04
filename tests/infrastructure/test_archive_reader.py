"""Exercise emitted snapshot SQL against two real local tables, without network IO."""

import sqlite3
from copy import deepcopy
from datetime import date, timedelta
from pathlib import Path

import pytest

from stocking_sheet_sync.infrastructure.warehouse import ForecastReader
from stocking_sheet_sync.settings import (
    WarehouseSettings,
    load_forecast_sources,
    load_sales_config,
)
from tests.services.test_forecast_inspect import config as forecast_config
from tests.services.test_forecast_sheet import filled, setup_sheet

CONFIG = Path("config/config.example.toml")
CURRENT = "jd_inventory_product_detail"
ARCHIVE = "jd_inventory_product_detail_archive"


@pytest.fixture
def snapshots(monkeypatch):
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    for table in (CURRENT, ARCHIVE):
        db.execute(
            f"CREATE TABLE {table} (barcode TEXT, dt TEXT, sku_id TEXT, shop_name TEXT, "
            "outbound_yesterday INTEGER, outbound_30d INTEGER, outbound_60d INTEGER, "
            "outbound_7d INTEGER DEFAULT 7, outbound_14d INTEGER DEFAULT 14, "
            "outbound_28d INTEGER DEFAULT 28, outbound_90d INTEGER DEFAULT 90)"
        )
    reader = ForecastReader(WarehouseSettings("unused", 3306, "unused", "unused", "unused"))

    def read(sql, params):
        return [dict(row) for row in db.execute(sql.replace("%s", "?"), params).fetchall()]

    monkeypatch.setattr(reader, "_read_postgres", read)
    source = load_forecast_sources(CONFIG)["daily"]["jd_self"]
    source["archive_table"] = ARCHIVE

    def add(table, day, quantity=3, rolling=263, sku="001", shop="kocotree京东自营旗舰店"):
        db.execute(
            f"INSERT INTO {table} (barcode,dt,sku_id,shop_name,outbound_yesterday,"
            "outbound_30d,outbound_60d) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (sku, day, "jd-1", shop, quantity, rolling, 1399),
        )

    yield reader, source, add
    db.close()


def test_archive_only_history_is_read_using_deployed_config(snapshots):
    reader, _, add = snapshots
    add(ARCHIVE, "2025-12-02")
    source = load_forecast_sources(CONFIG)["daily"]["jd_self"]
    result = reader.daily_window(source, ["001"], date(2025, 11, 3), date(2025, 12, 3))
    assert result["rows"][0]["quantity"] == 263
    assert result["issues"] == []
    assert result["source_tables"] == [CURRENT, ARCHIVE]


@pytest.mark.parametrize("table", [CURRENT, ARCHIVE])
def test_rolling_history_reads_either_table_without_changing_window(snapshots, table):
    reader, source, add = snapshots
    add(table, "2026-01-31")
    add(table, "2026-02-01", rolling=999)
    add(table, "2026-01-31", rolling=999, shop="another shop")
    result = reader.daily_window(source, ["001"], date(2025, 12, 3), date(2026, 2, 1))
    assert result["rows"][0]["quantity"] == 1399
    assert result["issues"] == []


def test_daily_window_spans_archive_and_current(snapshots):
    reader, source, add = snapshots
    add(ARCHIVE, "2026-01-31", quantity=3)
    add(CURRENT, "2026-02-01", quantity=5)
    result = reader.daily_window(source, ["001"], date(2026, 1, 31), date(2026, 2, 2))
    assert result["rows"][0]["quantity"] == 8
    assert result["issues"] == []


def test_identical_cross_table_copy_is_counted_once(snapshots):
    reader, source, add = snapshots
    for table in (CURRENT, ARCHIVE):
        add(table, "2025-12-02")
    result = reader.daily_window(source, ["001"], date(2025, 11, 3), date(2025, 12, 3))
    assert result["rows"][0]["quantity"] == 263
    assert result["issues"] == []


def test_conflicting_cross_table_copy_is_not_silently_selected(snapshots):
    reader, source, add = snapshots
    add(CURRENT, "2025-12-02", rolling=263)
    add(ARCHIVE, "2025-12-02", rolling=264)
    result = reader.daily_window(source, ["001"], date(2025, 11, 3), date(2025, 12, 3))
    assert result["rows"][0]["quantity"] is None
    assert "duplicate_source_sku_day" in result["rows"][0]["issues"]


@pytest.mark.parametrize("table", [CURRENT, ARCHIVE])
def test_within_table_duplicate_still_blocks_quantity(snapshots, table):
    reader, source, add = snapshots
    add(CURRENT, "2025-12-02")
    add(ARCHIVE, "2025-12-02")
    add(table, "2025-12-02")
    result = reader.daily_window(source, ["001"], date(2025, 11, 3), date(2025, 12, 3))
    assert result["rows"][0]["quantity"] is None
    assert "duplicate_source_sku_day" in result["rows"][0]["issues"]


def test_missing_archive_snapshot_stays_unknown(snapshots):
    reader, source, _ = snapshots
    result = reader.daily_window(source, ["001"], date(2025, 11, 3), date(2025, 12, 3))
    assert result["rows"][0]["quantity"] is None
    assert "missing_rolling_snapshot" in result["rows"][0]["issues"]


def test_sales_snapshot_can_read_archive_and_report_latest_date(snapshots):
    reader, _, add = snapshots
    add(ARCHIVE, "2025-12-02")
    source = load_sales_config(CONFIG)["platforms"][0]
    source["archive_table"] = ARCHIVE
    result = reader.sales(source, ["001"], date(2025, 12, 3))
    assert result["rows"] == [{"sku": "001", "quantity": 263, "status": "matched"}]
    assert result["latest_source_date"] == "2025-12-02"


def test_snapshot_latest_handles_maximum_sku_batch(snapshots):
    reader, _, add = snapshots
    skus = [str(n).zfill(4) for n in range(2000)]
    add(ARCHIVE, "2025-12-02", sku=skus[0])
    add(CURRENT, "2026-12-03", sku=skus[-1])
    source = load_sales_config(CONFIG)["platforms"][0]
    result = reader.sales(source, skus, date(2025, 12, 3))
    assert result["latest_source_date"] == "2026-12-03"
    assert result["rows"] == [{"sku": "0000", "quantity": 263, "status": "matched"}]


def test_archive_history_reaches_fill_plan_without_replacing_manual_cells(snapshots):
    from stocking_sheet_sync.domain.sheets.forecast_values import (
        build_forecast_values,
        project_layout,
    )
    from stocking_sheet_sync.domain.sheets.layout import build_update, dated_forecast_rules
    from stocking_sheet_sync.domain.sheets.validation import verify_sales_update
    from stocking_sheet_sync.services.calculation import inspect_forecast

    sql_reader, _, add = snapshots
    before, reader, _, _, _ = setup_sheet()
    for n in range(395):
        day = date(2025, 8, 13) + timedelta(days=n)
        table = ARCHIVE if day < date(2026, 1, 1) else CURRENT
        for sku in ("0004", "0006"):
            add(table, str(day), quantity=3, rolling=263, sku=sku)
    reader.daily_window.side_effect = sql_reader.daily_window
    sales, sources, forecast, layout_rules = forecast_config()
    report = inspect_forecast(
        reader, ["KQ25001"], date(2026, 9, 12), sales, sources, forecast, layout_rules
    )
    jd = next(p for p in report["groups"][0]["platforms"] if p["platform"] == "jd_self")
    assert jd["status"] == "ready"
    layout_rules = dated_forecast_rules(layout_rules, report)
    layout = build_update(before, sales, layout_rules, forecast=True)
    prepared = project_layout(before, layout, sales, layout_rules)
    fields = {
        f["metric"]: f["target_column"]
        for f in layout["report"]["target_fields"]
        if f["platform"] == "jd_self"
    }
    preserved = {
        fields["forecast"] + "4": {"value": 7777},
        fields["forecast"] + "6": {"formula": "=400", "value": 400},
        fields["previous"] + "4": {"value": 263},
        fields["demand"] + "4": {"value": 55},
    }
    prepared["cells"].update(deepcopy(preserved))
    original = deepcopy(prepared)
    update = build_forecast_values(
        prepared, report, sales, layout_rules, history=True, forecast=True, partial=True
    )
    blank = fields["previous"] + "6"
    entry = next(e for e in update["entries"] if e["target_cell"] == blank)
    assert entry["quantity"] == 263 and entry["status"] == "write"
    assert not any(
        e["target_cell"] in preserved and e["status"] == "write" for e in update["entries"]
    )
    after = filled(prepared, update)
    assert {cell: after["cells"][cell] for cell in preserved} == preserved
    assert prepared == original
    assert verify_sales_update(prepared, after, update)["verified"]
