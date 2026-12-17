from copy import deepcopy
from datetime import date
from pathlib import Path
from unittest.mock import Mock

import pytest

from stocking_sheet_sync.domain.models import CopyState, FillState
from stocking_sheet_sync.domain.products import inspect_sheet
from stocking_sheet_sync.domain.sheets.forecast_values import (
    build_forecast_values,
    check_forecast_target,
    project_layout,
)
from stocking_sheet_sync.domain.sheets.layout import (
    build_update,
    dated_forecast_rules,
    plan_market_layout,
)
from stocking_sheet_sync.domain.sheets.validation import verify_sales_update, verify_update
from stocking_sheet_sync.services.calculation import inspect_forecast
from stocking_sheet_sync.services.fill import ForecastFiller
from stocking_sheet_sync.services.notification import summarize_platform_fill
from tests.services.test_forecast_inspect import config as all_config
from tests.services.test_forecast_inspect import fake_reader
from tests.services.test_layout_apply import config, incoming, rules


def setup_sheet():
    before = incoming()
    for row in (4, 6):
        before["cells"][f"A{row}"]["value"] = "KQ25001"
    reader = fake_reader()
    reader.styles.return_value = [
        {key: row[key] for key in ("sku", "style", "name", "spec")} | {"labels": "四季款"}
        for row in inspect_sheet(before, config())["rows"]
    ]
    report = inspect_forecast(reader, ["KQ25001"], date(2026, 9, 12), *all_config())
    layout = build_update(before, config(), rules(), forecast=True)
    prepared = project_layout(before, layout, config(), rules())
    return before, reader, report, layout, prepared


def filled(prepared, update):
    after = deepcopy(prepared)
    for item in update["entries"]:
        after["cells"][item["target_cell"]]["value"] = item["quantity"]
    for item in update["total_entries"]:
        after["cells"][item["target_cell"]].update(
            formula=item["formula"], value=item["expected_quantity"]
        )
    return after


@pytest.mark.parametrize(
    "old_history,new_history,deadline,legacy_forecast",
    [
        (True, True, "2027-01-31", True),
        (True, False, "2027-01-31", True),
        (False, True, "2027-01-31", True),
        (True, True, "", True),
        (True, True, "", False),
    ],
)
def test_mixed_sheet_fills_only_each_styles_applicable_history(
    tmp_path, monkeypatch, old_history, new_history, deadline, legacy_forecast
):
    before, reader, _, _, _ = setup_sheet()
    before["cells"]["A6"]["value"] = " KQ26001 "
    before["cells"]["K3"] = {"value": "需求汇总"}
    before["cells"]["K4"] = {"formula": "=100", "value": 100}
    before["cells"]["K6"] = {"value": 25}
    reader.styles.return_value[1]["style"] = "KQ26001"
    initial_window = reader.daily_window.side_effect

    def window(source, skus, start, stop):
        result = initial_window(source, skus, start, stop)
        if (stop - start).days == 30 and start.year == 2025:
            result["rows"][0]["quantity"] = 30
        return result

    reader.daily_window.side_effect = window
    reader.sales_window.side_effect = window
    reader.sales.side_effect = lambda source, skus, as_of: {
        "platform": source["id"],
        "issues": [],
        "rows": [{"sku": sku, "quantity": 7, "status": "matched"} for sku in skus],
    }
    reader.reset_mock()
    filler = ForecastFiller(
        object(),
        history=old_history,
        legacy_forecast=legacy_forecast,
        new_history=new_history,
        config_path=Path("config/config.example.toml"),
        reader_factory=lambda: reader,
    )
    monkeypatch.setattr(filler, "company_window", lambda *a: None)

    def choose_sheet(*args):
        if not deadline:
            raise AssertionError("显式页签不得进入有歧义的自动选择")
        return "test"

    monkeypatch.setattr(filler, "find_sheet", choose_sheet)
    snapshot = before
    monkeypatch.setattr(
        "stocking_sheet_sync.services.fill.read_sheet", lambda *a, **k: deepcopy(snapshot)
    )

    def apply(token, sheet, layout, revision, **kwargs):
        nonlocal snapshot
        snapshot = project_layout(before, layout, config(), rules())
        return {}

    def write(token, sheet, operations, **kwargs):
        from openpyxl.utils.cell import range_boundaries

        from stocking_sheet_sync.domain.products import column_name

        for operation in operations:
            left, top, _, _ = range_boundaries(operation["range"].split("!")[1])
            for row_offset, values in enumerate(operation["values"]):
                for col_offset, value in enumerate(values):
                    assert isinstance(value, int)
                    snapshot["cells"][f"{column_name(left + col_offset)}{top + row_offset}"][
                        "value"
                    ] = value
        return {}

    monkeypatch.setattr("stocking_sheet_sync.services.fill.apply_update", apply)
    monkeypatch.setattr("stocking_sheet_sync.services.fill.write_sales_ranges", write)
    copy = CopyState("r", "s", "name", "url", "record", "copied", target_token="test-token")
    claim = FillState(
        "r",
        "s",
        "test-token",
        "2026-09-12",
        "attempt",
        report_path=str(tmp_path),
        forecast_deadline=deadline,
        sheet_id="test",
    )
    result = filler(copy, claim)
    assert result["status"] == "completed", result
    plan = plan_market_layout(
        snapshot, config(), rules(), recent_only=True, forecast=legacy_forecast
    )
    columns = {
        f["metric"]: f["target_column"] for f in plan["target_fields"] if f["platform"] == "jd_self"
    }
    if not legacy_forecast:
        assert snapshot["cells"][columns["sales"] + "4"].get("value") == 7
        assert snapshot["cells"][columns["sales"] + "6"].get("value") == 7
        assert not reader.daily_window.called
        return
    for metric, quantity in {"sales": 40, "previous": 30, "future": 100}.items():
        assert snapshot["cells"][columns[metric] + "4"].get("value") == (
            quantity if old_history else None
        )
    assert snapshot["cells"][columns["forecast"] + "4"]["value"] > 0
    assert snapshot["cells"][columns["sales"] + "6"].get("value") == (7 if new_history else None)
    assert all(
        not snapshot["cells"][columns[metric] + "6"]
        for metric in ("previous", "future", "forecast")
    )
    assert snapshot["cells"]["E4"] == before["cells"]["E4"]
    assert snapshot["cells"]["AE4"] == before["cells"]["K4"]
    assert snapshot["cells"]["AE6"] == before["cells"]["K6"]
    assert result["notification_details"]["history"]["status"] == "completed"
    assert result["notification_details"]["forecast"]["status"] == "completed"


def test_layout_inserts_formula_fields_preserves_manual_and_repeat():
    before, _, _, layout, prepared = setup_sheet()
    assert len(layout["inserted_columns"]) == 20
    assert len(layout["report"]["target_fields"]) == 25
    assert verify_update(before, prepared, layout, config(), rules())["verified"]
    assert build_update(prepared, config(), rules(), forecast=True)["operations"] == []
    assert build_update(prepared, config(), rules())["operations"] == []
    assert not plan_market_layout(prepared, config(), rules(), recent_only=True)["issues"]
    labels = [f["header"] for f in layout["report"]["target_fields"]]
    assert "全公司近30天" not in labels
    assert sum(value.startswith("预估-") for value in labels) == 5
    assert prepared["cells"][f"{layout['column_mapping']['F']}4"]["value"] == 100


@pytest.mark.parametrize("history", [False, True])
def test_independent_history_switch_and_all_cell_preservation(history):
    _, _, report, _, prepared = setup_sheet()
    update = build_forecast_values(
        prepared, report, config(), rules(), history=history, forecast=True
    )
    assert update["summary"]["needs_review"] == 0
    assert len(update["entries"]) == (40 if history else 10)
    assert {e["metric"] for e in update["entries"]} == (
        {"sales", "previous", "future", "forecast"} if history else {"forecast"}
    )
    after = filled(prepared, update)
    assert verify_sales_update(prepared, after, update)["verified"]
    repeated = build_forecast_values(
        after, report, config(), rules(), history=history, forecast=True
    )
    assert repeated["operations"] == []
    changed = deepcopy(after)
    demand = inspect_sheet(after, config())["columns"]["vip"]["demand"] + "4"
    changed["cells"][demand]["value"] = 99
    with pytest.raises(ValueError):
        verify_sales_update(prepared, changed, update)


def test_report_extra_skus_do_not_block_target_rows():
    _, _, report, _, prepared = setup_sheet()
    report["groups"][0]["skus"].append("another-sku")
    checked = check_forecast_target(prepared, report, config())
    assert checked["issues"] == []
    update = build_forecast_values(prepared, report, config(), rules(), history=True, forecast=True)
    assert update["summary"]["needs_review"] == 0
    assert {entry["sku"] for entry in update["entries"]} == {"0004", "0006"}


def test_existing_different_forecast_is_preserved_while_history_can_fill():
    _, _, report, layout, prepared = setup_sheet()
    col = next(
        f["target_column"] for f in layout["report"]["target_fields"] if f["metric"] == "forecast"
    )
    for content in ({"value": 99}, {"formula": "=400", "value": 400}):
        target = deepcopy(prepared)
        target["cells"][col + "4"] = content
        update = build_forecast_values(
            target, report, config(), rules(), history=True, forecast=True
        )
        assert update["status"] == "changes_proposed" and update["operations"]
        assert any(e["target_cell"] == col + "4" for e in update["skipped_forecasts"])
        assert all(e["target_cell"] != col + "4" for e in update["entries"])
        details = summarize_platform_fill(update, config(), history=True, report=report)
        assert details["history"]["status"] == "completed"
        assert details["forecast"]["status"] == "partial"
        assert any(col + "4" in reason for reason in details["forecast"]["reasons"])
        assert target["cells"][col + "4"] == content


def test_missing_recent_window_does_not_use_undated_sheet_history():
    before, reader, report, _, _ = setup_sheet()
    dated = dated_forecast_rules(rules(), report)
    layout = build_update(before, config(), dated, forecast=True)
    prepared = project_layout(before, layout, config(), dated)
    history = build_forecast_values(prepared, report, config(), dated, history=True, forecast=False)
    prepared = filled(prepared, history)
    original = reader.sales_window.side_effect

    def source_with_missing_window(source, skus, start, stop):
        result = original(source, skus, start, stop)
        if source["id"] == "vip" and (stop - start).days == 30:
            result["issues"] = ["snapshot_or_skus_missing"]
        return result

    reader.sales_window.side_effect = source_with_missing_window
    rows = inspect_sheet(prepared, config())["rows"]
    recovered = inspect_forecast(
        reader,
        ["KQ25001"],
        date(2026, 9, 12),
        *all_config(),
        requested_rows=rows,
        snapshot=prepared,
    )
    vip = next(p for p in recovered["groups"][0]["platforms"] if p["platform"] == "vip")
    assert vip["status"] == "needs_review"
    assert "input_origins" not in vip
    assert len([issue for issue in vip["issues"] if "缺少日期证据" in issue]) == 2
    update = build_forecast_values(
        prepared, recovered, config(), dated, history=True, forecast=True, partial=True
    )
    assert "vip" in {s["platform"] for s in update["blocked_scopes"]}
    assert {e["platform"] for e in update["entries"] if e["platform"].startswith("vip:")} == {
        "vip:future"
    }
    details = summarize_platform_fill(update, config(), history=True, report=recovered)
    assert "缺少日期证据" in details["history"]["reasons"][0]


def test_missing_future_window_uses_only_matching_dated_sheet_history():
    before, reader, report, _, _ = setup_sheet()
    dated = dated_forecast_rules(rules(), report)
    layout = build_update(before, config(), dated, forecast=True)
    prepared = project_layout(before, layout, config(), dated)
    history = build_forecast_values(prepared, report, config(), dated, history=True, forecast=False)
    prepared = filled(prepared, history)
    original = reader.sales_window.side_effect

    def source_with_missing_future(source, skus, start, stop):
        result = original(source, skus, start, stop)
        if source["id"] == "vip" and (stop - start).days > 30:
            result["issues"] = ["incomplete_daily_coverage"]
        return result

    reader.sales_window.side_effect = source_with_missing_future
    rows = inspect_sheet(prepared, config())["rows"]
    recovered = inspect_forecast(
        reader,
        ["KQ25001"],
        date(2026, 9, 12),
        *all_config(),
        requested_rows=rows,
        snapshot=prepared,
    )
    vip = next(p for p in recovered["groups"][0]["platforms"] if p["platform"] == "vip")
    assert vip["status"] == "ready"
    assert vip["input_origins"] == {"historical_future": "sheet"}
    assert vip["forecast"]["total"] == 300
    future_column = next(
        f["target_column"]
        for f in layout["report"]["target_fields"]
        if f["platform"] == "vip" and f["metric"] == "future"
    )
    prepared["cells"][future_column + "3"]["value"] = "唯品25.9.4-26.1.31"
    mismatched_period = inspect_forecast(
        reader,
        ["KQ25001"],
        date(2026, 9, 12),
        *all_config(),
        requested_rows=rows,
        snapshot=prepared,
    )
    vip = next(p for p in mismatched_period["groups"][0]["platforms"] if p["platform"] == "vip")
    assert vip["status"] == "needs_review"
    assert any("表头与预估日不符" in issue for issue in vip["issues"])


def test_matching_history_is_reused_and_only_blank_history_is_filled():
    _, _, report, _, prepared = setup_sheet()
    original = build_forecast_values(
        prepared, report, config(), rules(), history=True, forecast=False
    )
    prepared = filled(prepared, original)
    blank = next(e["target_cell"] for e in original["entries"] if e["platform"] == "vip:previous")
    prepared["cells"][blank] = {}
    update = build_forecast_values(
        prepared, report, config(), rules(), history=True, forecast=True, partial=True
    )
    assert "vip" not in update.get("blocked_platforms", {})
    assert next(e for e in update["entries"] if e["target_cell"] == blank)["status"] == "write"
    assert all(
        e["status"] == "unchanged"
        for e in update["entries"]
        if e["metric"] != "forecast" and e["target_cell"] != blank
    )


def test_existing_history_mismatch_blocks_its_platform_with_cell_detail():
    _, _, report, _, prepared = setup_sheet()
    plan = build_forecast_values(prepared, report, config(), rules(), history=True, forecast=True)
    target = next(e["target_cell"] for e in plan["entries"] if e["platform"] == "vip:sales")
    prepared["cells"][target] = {"value": 99}
    update = build_forecast_values(
        prepared, report, config(), rules(), history=True, forecast=True, partial=True
    )
    assert "vip" in {s["platform"] for s in update["blocked_scopes"]}
    details = summarize_platform_fill(update, config(), history=True, report=report)
    assert any(target in reason and "表内99" in reason for reason in details["history"]["reasons"])


@pytest.mark.parametrize("metric", ["sales", "previous", "future"])
@pytest.mark.parametrize("overwrite", [False, True])
def test_forecast_only_checks_existing_history_in_automatic_mode(metric, overwrite):
    _, _, report, _, prepared = setup_sheet()
    fields = {
        (f["platform"], f["metric"]): f["target_column"]
        for f in plan_market_layout(prepared, config(), rules(), recent_only=True, forecast=True)[
            "target_fields"
        ]
    }
    prepared["cells"][fields["vip", metric] + "4"] = {"value": 999}
    update = build_forecast_values(
        prepared,
        report,
        {**config(), "overwrite": overwrite},
        rules(),
        history=False,
        forecast=True,
        partial=True,
    )
    assert not any(e["platform"] == "vip:forecast" for e in update["entries"])
    assert any(s["platform"] == "vip" and s["metric"] == metric for s in update["blocked_scopes"])
    assert any(e["platform"] == "pdd:forecast" for e in update["entries"])


@pytest.mark.parametrize("overwrite", [False, True])
def test_populated_future_header_retains_its_original_period(overwrite):
    _, _, report, _, prepared = setup_sheet()
    prepared["cells"]["H3"] = {"value": "唯品25.9.11-26.1.31"}
    prepared["cells"]["H4"] = {"value": 999}
    dated = dated_forecast_rules(rules(), report)
    layout = build_update(prepared, {**config(), "overwrite": overwrite}, dated, forecast=True)
    projected = project_layout(prepared, layout, config(), dated)
    assert projected["cells"]["H3"]["value"] == "唯品25.9.11-26.1.31"
    assert projected["cells"]["H4"]["value"] == 999


def test_automatic_period_conflict_blocks_future_history_and_prediction():
    _, reader, _, _, prepared = setup_sheet()
    prepared["cells"]["H3"] = {"value": "唯品25.9.11-26.1.31"}
    prepared["cells"]["H4"] = {"value": 100}
    cfg, sources, forecast_rules, layout_rules = all_config()
    report = inspect_forecast(
        reader,
        ["KQ25001"],
        date(2026, 9, 12),
        cfg,
        sources,
        forecast_rules,
        layout_rules,
        requested_rows=inspect_sheet(prepared, cfg)["rows"],
        snapshot=prepared,
    )
    vip = next(p for p in report["groups"][0]["platforms"] if p["platform"] == "vip")
    assert vip.get("history_conflicts")
    update = build_forecast_values(
        prepared, report, cfg, layout_rules, history=True, forecast=True, partial=True
    )
    assert not any(e["platform"] in {"vip:future", "vip:forecast"} for e in update["entries"])
    assert any(e["platform"] == "pdd:forecast" for e in update["entries"])


@pytest.mark.parametrize(
    "header,conflict",
    [
        ("唯品25.3.4-25.9.30", True),
        ("唯品25.3.4-25.9.30、25.3.4-25.9.3", False),
        ("唯品会去年对应后续周期", True),
    ],
)
def test_future_period_match_requires_the_entire_end_day(header, conflict):
    _, reader, _, _, prepared = setup_sheet()
    prepared["cells"]["H3"] = {"value": header}
    prepared["cells"]["H4"] = {"value": 100}
    cfg, sources, forecast_rules, layout_rules = all_config()
    report = inspect_forecast(
        reader,
        ["KQ25001"],
        date(2026, 3, 4),
        cfg,
        sources,
        forecast_rules,
        layout_rules,
        requested_rows=inspect_sheet(prepared, cfg)["rows"],
        snapshot=prepared,
        forecast_deadline=date(2026, 9, 3),
    )
    vip = next(p for p in report["groups"][0]["platforms"] if p["platform"] == "vip")
    assert bool(vip.get("history_conflicts")) is conflict


def test_history_only_does_not_require_available_forecast():
    _, _, report, _, prepared = setup_sheet()
    for p in report["groups"][0]["platforms"]:
        p.pop("forecast")
        p["status"] = "needs_review"
        p["issues"] = ["company_scope_pending_confirmation"]
    update = build_forecast_values(
        prepared, report, config(), rules(), history=True, forecast=False
    )
    assert update["summary"]["needs_review"] == 0
    assert len(update["entries"]) == 30
    blocked = build_forecast_values(
        prepared, report, config(), rules(), history=False, forecast=True
    )
    assert blocked["status"] == "unchanged" and not blocked["operations"]
    assert len(blocked["skipped_forecasts"]) == 10


@pytest.mark.parametrize("manual_platform", [False, True, "missing"])
def test_filler_real_orchestration_uses_one_report_and_no_second_warehouse_read(
    tmp_path, monkeypatch, manual_platform
):
    before, reader, report, layout, prepared = setup_sheet()
    if manual_platform == "missing":
        original_window = reader.daily_window.side_effect

        def missing_window(source, skus, start, stop):
            result = original_window(source, skus, start, stop)
            if start.year == 2026:
                result["issues"] = ["rolling_source_needs_review"]
            return result

        reader.daily_window.side_effect = missing_window
        report = inspect_forecast(reader, ["KQ25001"], date(2026, 9, 12), *all_config())
    elif manual_platform:
        original_window = reader.sales_window.side_effect

        def window(source, skus, start, stop):
            result = original_window(source, skus, start, stop)
            if source["id"] == "vip" and start.year == 2025 and (stop - start).days <= 31:
                for row in result["rows"]:
                    row["quantity"] = 0
            return result

        reader.sales_window.side_effect = window
        report = inspect_forecast(reader, ["KQ25001"], date(2026, 9, 12), *all_config())
    reader.reset_mock()
    dated = dated_forecast_rules(rules(), report)
    layout = build_update(before, config(), dated, forecast=True)
    prepared = project_layout(before, layout, config(), dated)
    update = build_forecast_values(
        prepared, report, config(), rules(), history=True, forecast=True, partial=True
    )
    after = filled(prepared, update)
    filler = ForecastFiller(
        object(),
        config_path=Path("config/config.example.toml"),
        history=True,
        reader_factory=lambda: reader,
    )
    monkeypatch.setattr(filler, "company_window", lambda *a: None)
    monkeypatch.setattr(filler, "find_sheet", lambda *a: "test")
    reads = iter([before, prepared, after])
    monkeypatch.setattr(
        "stocking_sheet_sync.services.fill.read_sheet", lambda *a, **kw: next(reads)
    )
    apply = Mock(return_value={})
    write = Mock(return_value={})
    monkeypatch.setattr("stocking_sheet_sync.services.fill.apply_update", apply)
    monkeypatch.setattr("stocking_sheet_sync.services.fill.write_sales_ranges", write)
    copy = CopyState("r", "s", "name", "url", "record", "copied", target_token="test-token")
    claim = FillState("r", "s", "test-token", "2026-09-12", "attempt", report_path=str(tmp_path))
    result = filler(copy, claim)
    assert result["status"] == "completed"
    assert result["notification_details"]["forecast"]["status"] == (
        "partial" if manual_platform else "completed"
    )
    assert result["notification_details"]["forecast"]["completed"] == (4 if manual_platform else 5)
    assert result["notification_details"]["forecast"]["total"] == 5
    if manual_platform == "missing":
        assert result["notification_details"]["history"]["completed"] == 4
        assert {s["platform"] for s in result["notification_details"]["blocked_scopes"]} == {
            "jd_self"
        }
        assert len(update["entries"]) == 36
        assert {
            e["platform"] for e in update["entries"] if e["platform"].startswith("jd_self:")
        } == {"jd_self:previous", "jd_self:future"}
        for e in update["skipped_entries"]:
            assert after["cells"][e["target_cell"]] == prepared["cells"][e["target_cell"]]
    reader.styles.assert_not_called()
    reader.catalog.assert_called_once()
    assert reader.daily_window.call_count == (3 if manual_platform == "missing" else 7)
    assert reader.sales_window.call_count == (24 if manual_platform is True else 28)
    apply.assert_called_once()
    write.assert_called_once()
    assert (Path(claim.report_path) / "values-verification.json").is_file()


def test_filler_blocks_unmatched_requested_sku_before_structural_write(tmp_path, monkeypatch):
    before, reader, _, _, _ = setup_sheet()
    reader.styles.return_value.pop()
    filler = ForecastFiller(
        object(),
        config_path=Path("config/config.example.toml"),
        history=True,
        reader_factory=lambda: reader,
    )
    monkeypatch.setattr(filler, "company_window", lambda *a: None)
    monkeypatch.setattr(filler, "find_sheet", lambda *a: "test")
    monkeypatch.setattr("stocking_sheet_sync.services.fill.read_sheet", lambda *a, **kw: before)
    monkeypatch.setattr(
        "stocking_sheet_sync.services.fill.apply_update", lambda *a, **kw: pytest.fail("不可写入")
    )
    copy = CopyState("r", "s", "name", "url", "record", "copied", target_token="test-token")
    claim = FillState("r", "s", "test-token", "2026-09-12", "attempt", report_path=str(tmp_path))
    assert filler(copy, claim)["status"] == "needs_review"


@pytest.mark.parametrize("existing", [None, 23])
def test_low_base_forecast_skips_preserves_and_allows_other_writes(existing):
    _, _, report, layout, prepared = setup_sheet()
    platform = report["groups"][0]["platforms"][0]
    platform.pop("forecast")
    platform.update(status="manual", issues=["previous_sales_base_low"])
    col = next(
        f["target_column"]
        for f in layout["report"]["target_fields"]
        if f["platform"] == platform["platform"] and f["metric"] == "forecast"
    )
    if existing is not None:
        prepared["cells"][col + "4"]["value"] = existing
    update = build_forecast_values(prepared, report, config(), rules(), history=True, forecast=True)
    assert update["summary"]["needs_review"] == 0
    assert update["summary"]["manual_forecasts"] == 2
    assert all(e["target_cell"] not in (col + "4", col + "6") for e in update["entries"])
    after = filled(prepared, update)
    assert after["cells"][col + "4"].get("value") == existing
    assert verify_sales_update(prepared, after, update)["verified"]


def test_future_header_dates_migrate_without_inserting_or_changing_values():
    _, _, report, _, prepared = setup_sheet()
    dated = dated_forecast_rules(rules(), report)
    update = build_update(prepared, config(), dated, forecast=True)
    assert not update["inserted_columns"]
    assert len(update["operations"]) == 5
    after = project_layout(prepared, update, config(), dated)
    assert verify_update(prepared, after, update, config(), dated)["verified"]
    assert not build_update(after, config(), dated, forecast=True)["operations"]
    assert not build_update(after, config(), rules())["operations"]
    assert {f["header"] for f in update["report"]["target_fields"] if f["metric"] == "future"} == {
        "唯品25.9.12-26.1.31",
        "自营25.9.12-26.1.31",
        "拼多多25.9.12-26.1.31",
        "猫超25.9.12-26.1.31",
        "京东POP25.9.12-26.1.31",
    }
    assert (
        build_forecast_values(after, report, config(), dated, history=True, forecast=True)[
            "summary"
        ]["needs_review"]
        == 0
    )


def test_future_header_keeps_manual_history_with_same_date_label():
    from stocking_sheet_sync.domain.sheets.layout import _recognize_column

    cells = {
        "A3": {"value": "唯品25.9.12-26.1.31"},
        "B3": {"value": "唯品近30天"},
        "C3": {"value": "唯品会去年同期近30天"},
        "D3": {"value": "唯品25.9.12-26.1.31"},
    }
    assert _recognize_column(cells, 1, 3, config(), rules())[0]["metric"] == "history"
    assert _recognize_column(cells, 4, 3, config(), rules())[0]["metric"] == "future"


def test_future_header_supports_multiple_style_windows_and_exact_end_day():
    _, _, report, _, _ = setup_sheet()
    report = deepcopy(report)
    report["groups"][0]["window"]["history_start"] = "2025-03-04"
    report["groups"][0]["window"]["history_end"] = "2025-09-01"
    other = deepcopy(report["groups"][0])
    other["window"]["history_end"] = "2026-02-01"
    report["groups"].append(other)
    dated = dated_forecast_rules(rules(), report)
    assert dated["forecast"]["future_headers"]["vip"] == "唯品25.3.4-25.8.31、25.3.4-26.1.31"


@pytest.mark.parametrize("failure", ["target", "all_sources", "identity"])
def test_forecast_partial_respects_platform_conflicts_and_global_blockers(failure):
    _, _, report, _, prepared = setup_sheet()
    if failure == "all_sources":
        for platform in report["groups"][0]["platforms"]:
            platform.update(
                status="needs_review", issues=["rolling_source_needs_review"], inputs={}
            )
    elif failure == "identity":
        report["groups"][0]["catalog"] = []
    else:
        full = build_forecast_values(
            prepared, report, config(), rules(), history=True, forecast=True
        )
        cell = full["entries"][0]["target_cell"]
        prepared["cells"][cell] = {"value": 99999}
    update = build_forecast_values(
        prepared, report, config(), rules(), history=True, forecast=True, partial=True
    )
    if failure == "target":
        assert update["status"] == "partial"
        assert len(update["entries"]) == 36
        assert verify_sales_update(prepared, filled(prepared, update), update)["verified"]
    else:
        assert update["summary"]["needs_review"]
        assert not update["operations"]


def test_selected_forecast_overwrites_only_requested_platform_prediction():
    _, _, report, _, prepared = setup_sheet()
    cfg = {**config(), "selected_platforms": {"vip"}, "overwrite": True}
    for group in report["groups"]:
        group["platforms"] = [p for p in group["platforms"] if p["platform"] == "vip"]
    plan = build_forecast_values(prepared, report, cfg, rules(), history=False, forecast=True)
    assert len(plan["entries"]) == 2
    for e in plan["entries"]:
        prepared["cells"][e["target_cell"]] = {"value": 999}
    plan = build_forecast_values(prepared, report, cfg, rules(), history=False, forecast=True)
    assert plan["summary"]["needs_review"] == 0
    assert {e["platform"] for e in plan["entries"]} == {"vip:forecast"}
    assert verify_sales_update(prepared, filled(prepared, plan), plan)["verified"]


def test_platform_selection_only_adds_selected_platform_columns():
    before, _, _, _, _ = setup_sheet()
    cfg = {**config(), "selected_platforms": {"vip"}}
    update = build_update(before, cfg, rules(), forecast=True)
    added = [f for f in update["report"]["target_fields"] if not f["source_column"]]
    assert {f["platform"] for f in added} == {"vip"}
    assert len(added) == 4
    prepared = project_layout(before, update, cfg, rules())
    assert verify_update(before, prepared, update, cfg, rules())["verified"]


@pytest.mark.parametrize("history,forecast", [(True, True), (True, False), (False, True)])
def test_forecast_allocation_failure_does_not_block_valid_history(history, forecast):
    _, _, report, _, prepared = setup_sheet()
    vip = next(p for p in report["groups"][0]["platforms"] if p["platform"] == "vip")
    vip.update(status="needs_review", issues=["占比参考销量为零，无法分配需求"])
    vip.pop("forecast")
    vip["inputs"]["current"] = dict.fromkeys(vip["inputs"]["current"], 0)
    update = build_forecast_values(
        prepared, report, config(), rules(), history=history, forecast=forecast, partial=True
    )
    assert update["summary"]["needs_review"] == 0
    assert "vip" not in update.get("blocked_platforms", {})
    entries = [e for e in update["entries"] if e["platform"].startswith("vip:")]
    assert len(entries) == (6 if history else 0)
    assert all(e["metric"] != "forecast" for e in entries)
    assert verify_sales_update(prepared, filled(prepared, update), update)["verified"]
    details = summarize_platform_fill(update, config(), history=history, report=report)
    if history:
        assert details["history"]["status"] == "completed"
        assert details["history"]["reasons"] == []
    assert details["forecast"]["status"] == "partial"
    assert "近30天销量合计为0，无法计算SKU占比" in details["forecast"]["reasons"][0]


def test_forecast_total_conflict_only_blocks_forecast_values():
    from stocking_sheet_sync.domain.sheets.platforms import isolate_platforms

    update = {
        "entries": [
            {"platform": "vip:sales", "target_cell": "A4", "status": "write", "quantity": 0},
            {"platform": "vip:forecast", "target_cell": "B4", "status": "write", "quantity": 20},
        ],
        "total_entries": [
            {"platform": "vip:forecast", "target_cell": "B5", "status": "needs_review"}
        ],
        "summary": {},
    }
    result = isolate_platforms(update, "sheet")
    assert [e["platform"] for e in result["entries"]] == ["vip:sales"]
    assert result["blocked_platforms"] == {}
    assert result["blocked_forecasts"] == {"vip": ["target_conflict"]}
    assert result["operations"] == [{"range": "sheet!A4:A4", "values": [[0]]}]
    _, _, report, _, _ = setup_sheet()
    details = summarize_platform_fill(result, config(), history=True, report=report)
    assert details["history"]["status"] == "completed"
    assert details["forecast"]["status"] == "partial"
    assert "预测合计单元格已有不同内容（B5）" in details["forecast"]["reasons"][0]
