from copy import deepcopy
from dataclasses import replace
from datetime import UTC, date, datetime

import pytest

from stocking_sheet_sync.domain.models import SyncSummary
from stocking_sheet_sync.domain.sheets.totals import supplement_row_summaries
from stocking_sheet_sync.services.calculation import inspect_forecast
from stocking_sheet_sync.settings import load_config
from tests.domain.test_demand_summary import sample
from tests.services.test_config import CONFIG_TEXT
from tests.services.test_forecast_inspect import config, fake_reader
from tests.services.test_three_copy import setup


def test_repeated_batches_keep_confirmed_order_date_and_retry_freezes_zero_dates(tmp_path):
    service, _, _, clock, _, _, _ = setup(tmp_path, forecast=True)
    clock.value = datetime(2026, 12, 12, 3, tzinfo=UTC)
    service.config = replace(
        service.config,
        forecast_as_of={"rec_test": "2026-12-10"},
        zero_shipment_dates={"rec_test": {"pdd": ["2026-02-17"]}},
    )
    calls = []

    def fill(state, claim):
        calls.append((state, claim))
        return {"status": "retryable" if len(calls) == 2 else "completed"}

    service.forecast_filler = fill
    service.run_record("rec_test", force=True, request_id="day-one")
    clock.advance(minutes=1440)
    service.run_record("rec_test", force=True, request_id="day-two")
    assert [claim.as_of for _, claim in calls] == ["2026-12-10", "2026-12-10"]
    state, claim = calls[-1]
    assert claim.zero_shipment_dates == {"pdd": ["2026-02-17"]}
    service.config = replace(service.config, forecast_as_of={}, zero_shipment_dates={})
    service._fill_copy(state, SyncSummary())
    assert calls[-1][1].as_of == "2026-12-10"
    assert calls[-1][1].zero_shipment_dates == {"pdd": ["2026-02-17"]}
    service.run_record("rec_test", force=True, request_id="unconfigured")
    assert calls[-1][1].as_of == "2026-12-13"
    assert calls[-1][1].zero_shipment_dates == {}


@pytest.mark.parametrize(
    "extra,valid",
    [
        ('[source.forecast_as_of]\nrec_test="2026-12-10"', True),
        ('[source.forecast_as_of]\nrec_test="2026-02-30"', False),
        ('[source.zero_shipment_dates.rec_test]\npdd=["2026-02-17"]', True),
        ('[source.zero_shipment_dates.rec_test]\npdd=["2026-02-30"]', False),
        ('[source.zero_shipment_dates.rec_test]\njd_self=["2026-02-17"]', False),
        ('[source.zero_shipment_dates.rec_test]\npdd="2026-02-17"', False),
    ],
)
def test_record_exceptions_validate_dates_and_detail_platforms(tmp_path, extra, valid):
    path = tmp_path / "config.toml"
    path.write_text(CONFIG_TEXT + "\n" + extra + "\n")
    env = {
        "FEISHU_DATA_APP_ID": "data",
        "FEISHU_DATA_APP_SECRET": "secret",
        "FEISHU_APP_ID": "message",
        "FEISHU_APP_SECRET": "secret",
    }
    if not valid:
        with pytest.raises(ValueError):
            load_config(env=env, config_path=path)
    else:
        loaded = load_config(env=env, config_path=path)
        if "forecast_as_of" in extra:
            assert loaded.forecast_as_of == {"rec_test": "2026-12-10"}
        else:
            assert loaded.zero_shipment_dates == {"rec_test": {"pdd": ["2026-02-17"]}}


@pytest.mark.parametrize(
    "allowed,missing,extra_issue,affected_window,ready",
    [
        ({"pdd": ["2026-02-17"]}, ["2026-02-17"], None, "future", True),
        ({}, ["2026-02-17"], None, "future", False),
        ({"vip": ["2026-02-17"]}, ["2026-02-17"], None, "future", False),
        ({"pdd": ["2026-02-17"]}, ["2026-02-17", "2026-02-18"], None, "future", False),
        ({"pdd": ["2026-02-17"]}, ["2026-02-17"], "invalid_quantity", "future", False),
        ({"pdd": ["2026-02-17"]}, [], None, "future", False),
        ({"pdd": ["2026-02-17"]}, ["2026-02-17"], None, "current", False),
    ],
)
def test_only_confirmed_historical_gaps_can_be_zero(
    allowed, missing, extra_issue, affected_window, ready
):
    reader = fake_reader()
    original = reader.sales_window.side_effect
    evidence = []

    def window(source, skus, start, stop):
        result = original(source, skus, start, stop)
        affected = start == (
            date(2025, 12, 10) if affected_window == "future" else date(2026, 11, 10)
        )
        if source["id"] == "pdd" and affected:
            result.update(issues=["incomplete_daily_coverage"], missing_dates=missing)
            if extra_issue:
                result["issues"].append(extra_issue)
            evidence.append(result)
        return result

    reader.sales_window.side_effect = window
    sales, sources, rules, layout = config()
    sales["selected_platforms"] = ["pdd"]
    result = inspect_forecast(
        reader,
        ["KQ25001"],
        date(2026, 12, 10),
        sales,
        sources,
        rules,
        layout,
        forecast_deadline=date(2027, 9, 30),
        zero_shipment_dates=allowed,
    )
    item = result["groups"][0]["platforms"][0]
    assert (item["status"] == "ready") == ready
    assert evidence[0]["issues"][0] == "incomplete_daily_coverage"
    if ready:
        assert item["inputs"]["historical_future"] == {"001": 100, "002": 100}
        assert item["sources"]["historical_future"]["business_approved_zero_dates"] == missing


@pytest.mark.parametrize("parent,expected", [("抖音部", 410), ("其他参考", 40)])
def test_summary_includes_douyin_subshops_only_under_confirmed_group(parent, expected):
    before, config, update = sample()
    before["merges"] = ["B2:D2", "G1:G3"]
    before["cells"].update(
        {
            "B2": {"value": parent},
            "B3": {"value": "官店"},
            "C3": {"value": "旗舰店"},
            "D3": {"value": "运动店"},
            "B4": {"value": 340},
            "C4": {"value": 15},
            "D4": {"value": 15},
        }
    )
    # Keep the existing independent demand columns A/E; generic shop titles
    # outside the configured department must not become demand columns.
    config["matching"]["demand_header_groups"] = {"抖音部": ["官店", "旗舰店", "运动店"]}
    original = deepcopy(before)
    supplement_row_summaries(update, before, config, [4])
    assert before == original
    total = update["total_entries"][0]
    assert total["expected_quantity"] == expected
    assert total["source_cells"] == (
        ["A4", "B4", "C4", "D4", "E4"] if parent == "抖音部" else ["A4", "E4"]
    )
