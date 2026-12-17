import json
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

import pytest

from stocking_sheet_sync.domain.sheets.refresh import Grid, carry, change_plan
from stocking_sheet_sync.services import refresh
from stocking_sheet_sync.settings import load_sales_config
from tests.services.test_three_copy import setup

CFG = load_sales_config(Path("config/config.toml"))


def sheet(
    skus=("111", "222"), labels=("京东自营", "拼多多"), title="需求数量", token="source-token"
):
    rows = [
        ["产品信息", None, None, None, title, None],
        [None] * 4 + ["市场部", None],
        ["款式编码", "商品编码", "商品名称", "颜色规格", *labels],
    ]
    rows.extend([["KQ25123", sku, "雨衣", "白", None, None] for sku in skus])
    cells = {
        f"{chr(65 + i)}{n}": {} if v is None else {"value": v}
        for n, row in enumerate(rows, 1)
        for i, v in enumerate(row)
    }
    return {
        "spreadsheet_token": token,
        "sheet_id": "abc",
        "revision": 1,
        "merges": ["E2:F2"],
        "row_count": len(rows),
        "column_count": 6,
        "cells": cells,
        "title": "雨衣",
    }


def grid(s):
    return Grid(s, CFG)


def test_structure_is_independent_of_manual_demand_and_style():
    a = sheet()
    b = deepcopy(a)
    b["cells"]["E4"] = {"value": 0, "cell_styles": {"font": "x"}}
    assert grid(a).structure == grid(b).structure
    assert grid(a).structure != grid(sheet(("111",))).structure
    assert grid(a).structure != grid(sheet(labels=("拼多多", "京东自营"))).structure
    assert grid(a).structure != grid(sheet(title="需求数量2.1-9.30")).structure


def test_bidirectional_reorder_zero_and_target_protection():
    a = sheet()
    a["cells"].update(E4={"value": 0}, E5={"value": 2}, F4={"value": 3})
    b = sheet(("222", "111", "333"), ("拼多多", "京东自营"))
    b["cells"]["F4"] = {"value": 7}
    result = carry(grid(a), grid(b))
    assert result.values == {"F5": 0, "E5": 3}
    assert result.conflicts == 1
    assert change_plan(grid(a), grid(b)) is None


def test_formula_ambiguity_removed_rows_and_conflicting_identity():
    a = sheet()
    a["cells"]["F5"] = {"value": 12}
    assert carry(grid(a), grid(sheet(("111",)))).removed == 1
    with pytest.raises(ValueError, match="编码"):
        grid(sheet(("111", "111")))
    b = sheet()
    b["cells"]["A5"]["value"] = "KQ9999"
    with pytest.raises(ValueError, match="款"):
        carry(grid(a), grid(b))
    a["cells"]["F5"]["formula"] = "=1+11"
    with pytest.raises(ValueError, match="公式"):
        carry(grid(a), grid(sheet()))
    with pytest.raises(ValueError, match="重复"):
        grid(sheet(labels=("拼多多", "拼多多")))


def test_insert_and_protect_in_place():
    a = sheet()
    a["cells"]["E5"] = {"value": 0}
    b = sheet(("111", "333", "222"))
    b["cells"]["E6"] = {"value": 50}
    b["cells"]["F4"] = {"value": 22}
    p = change_plan(grid(a), grid(b))
    assert p.insert == (5, 1)
    assert p.values["B5"] == "333" and p.values["F4"] == 22 and "E6" not in p.values
    assert change_plan(grid(b), grid(a)) is None


def actions(tmp_path, monkeypatch):
    s, cl, redis, clock, ops, files, fills = setup(tmp_path)
    files["source-token"] = sheet()
    cl.copy_spreadsheet = wrap_copy(cl.copy_spreadsheet, files)
    s.config = replace(s.config, sheet_ids={"rec_test": "abc"})
    monkeypatch.setattr(refresh, "read_sheet", lambda t, *args, **kw: deepcopy(files[t]))
    monkeypatch.setattr(refresh, "revision", lambda c, t, s: files[t]["revision"])

    def apply(client, old, plan):
        token = old.snapshot["spreadsheet_token"]
        files[token] = deepcopy(plan.expected)
        files[token]["spreadsheet_token"] = token
        files[token]["revision"] += 1

    monkeypatch.setattr(refresh, "submit", apply)

    def run(n):
        return s.run_record("rec_test", force=True, request_id=f"webhook-{n}-0")

    return s, cl, ops, files, fills, run


def wrap_copy(copy, files):
    def copied(*args, **kwargs):
        result = copy(*args, **kwargs)
        files[result.token] = deepcopy(files[result.token])
        files[result.token]["spreadsheet_token"] = result.token
        return result

    return copied


def test_repeat_no_copy_no_fill_no_notification(tmp_path, monkeypatch):
    s, cl, ops, files, fills, run = actions(tmp_path, monkeypatch)
    one = run(1)
    files["copy-3"]["cells"]["E4"] = {"value": 39}
    assert run(2).target_url == one.target_url
    assert run(3).result == "unchanged"
    assert len(ops) == 3 and len(fills) == 1 and len(cl.sent_cards) == 1
    assert s.run_record("rec_test", force=True, request_id="manual").copied
    assert len(ops) == 6


def test_append_and_recovery_use_same_link(tmp_path, monkeypatch):
    s, cl, ops, files, fills, run = actions(tmp_path, monkeypatch)
    one = run(1)
    files["copy-3"]["cells"]["E5"] = {"value": 39}
    files["source-token"] = sheet(("111", "333", "222"))
    two = run(2)
    assert two.result == "copied" and two.target_url == one.target_url
    assert files["copy-3"]["cells"]["E6"] == {"value": 39}
    assert "原链接" in str(cl.sent_cards[-1])
    count = len(ops)
    assert run(2).target_url == run(3).target_url == one.target_url
    assert s.recover_delivered_notification("rec_test", "webhook-2-0").target_url == one.target_url
    assert len(ops) == count and len(fills) == 2 and len(cl.sent_cards) == 2


def test_column_change_carries_only_matched_demands(tmp_path, monkeypatch):
    s, cl, ops, files, fills, run = actions(tmp_path, monkeypatch)
    first = run(1)
    files["copy-3"]["cells"]["E5"] = {"value": 0}
    files["source-token"] = sheet(("222", "111"), ("拼多多", "京东自营"))
    next_ = run(2)
    assert next_.copied and next_.target_url != first.target_url
    dest = files[next_.target_url.split("/")[-1]]
    assert dest["cells"]["F4"] == {"value": 0}
    assert "新链接" in json.dumps(cl.sent_cards[-1], ensure_ascii=False)
    assert run(3).target_url == next_.target_url
    assert len(cl.sent_cards) == 2


def test_race_before_write_stops_no_new_delivery(tmp_path, monkeypatch):
    s, cl, ops, files, fills, run = actions(tmp_path, monkeypatch)
    run(1)
    files["source-token"] = sheet(("111", "333", "222"))
    monkeypatch.setattr(refresh, "revision", lambda c, t, s: 2 if t == "copy-3" else 1)
    assert run(2).failed
    assert sum(op[1] == "delivery" for op in ops) == 1
    assert files["copy-3"]["row_count"] == 5


def test_binding_keeps_original_link_without_rewriting_receipts(tmp_path, monkeypatch):
    s, cl, ops, files, _, run = actions(tmp_path, monkeypatch)
    first = run(1)
    previous = s.store.latest_order("rec_test")
    assert run(2).unchanged
    second = s.run_record("rec_test", force=True, request_id="webhookX")
    latest = s.store.latest_order("rec_test")
    assert latest.target_url == second.target_url != first.target_url
    s.store.bind_working_target(latest, previous)
    notified = len(cl.sent_cards)
    assert s.recover_delivered_notification("rec_test", "webhookX").target_url == first.target_url
    replay = s.run_record("rec_test", force=True, request_id="webhookX")
    assert replay.target_url == first.target_url
    assert len(cl.sent_cards) == notified
    assert run(3).target_url == first.target_url
    assert s.store.get_request_state("rec_test", "webhookX") == latest
    with pytest.raises(ValueError):
        s.store.bind_working_target(latest, replace(previous, source_token="other"))


def test_lost_refresh_notice_read_is_recoverable(tmp_path, monkeypatch):
    from stocking_sheet_sync.infrastructure.notification_outbox import NotificationPersistenceError

    s, cl, ops, files, _, run = actions(tmp_path, monkeypatch)

    def fail(state):
        raise ConnectionError("redis")

    with monkeypatch.context() as m:
        m.setattr(s.store, "refresh_notice", fail)
        with pytest.raises(NotificationPersistenceError):
            run(1)
    assert len(ops) == 3 and not cl.sent_cards
    assert s.recover_delivered_notification("rec_test", "webhook-1-0")
    assert len(cl.sent_cards) == 1


def test_failed_refresh_keeps_previous_working_sheet(tmp_path, monkeypatch):
    s, cl, ops, files, _, run = actions(tmp_path, monkeypatch)
    run(1)
    files["source-token"] = sheet(("111",))
    s.history_filler = lambda *a: {"status": "needs_review", "reason": "failed"}
    assert run(2).failed and run(3).failed
    assert sum(op[1] == "delivery" for op in ops) == 1
    assert files["copy-3"]["row_count"] == 5


def test_rejected_last_copy_reuses_verified_migration(tmp_path, monkeypatch):
    from stocking_sheet_sync.infrastructure.feishu.client import CopyRejected

    s, cl, ops, files, _, run = actions(tmp_path, monkeypatch)
    run(1)
    files["copy-3"]["cells"]["E5"] = {"value": 20}
    files["source-token"] = sheet(("222", "111"), ("拼多多", "京东自营"))
    original = cl.copy_spreadsheet

    def reject_delivery(*args, **kw):
        if kw.get("folder_token") == "delivery":
            raise CopyRejected("拒绝复制")
        return original(*args, **kw)

    with monkeypatch.context() as m:
        m.setattr(cl, "copy_spreadsheet", reject_delivery)
        assert run(2).failed
    n = len(ops)
    assert run(2).copied
    assert len(ops) == n + 1


def test_unknown_submission_does_not_reinsert_or_deliver(tmp_path, monkeypatch):
    s, cl, ops, files, _, run = actions(tmp_path, monkeypatch)
    run(1)
    files["source-token"] = sheet(("111", "333", "222"))
    original = refresh.submit
    actions_done = []

    def fail(c, grid, plan):
        original(c, grid, plan)
        if grid.token == "copy-3":
            actions_done.append(grid.token)
            raise TimeoutError("outcome unknown")

    monkeypatch.setattr(refresh, "submit", fail)
    assert run(2).failed and run(2).failed and run(3).failed
    assert actions_done == ["copy-3"] and sum(op[1] == "delivery" for op in ops) == 1


def test_same_record_changed_source_refuses_cross_document_merge(tmp_path, monkeypatch):
    s, cl, ops, files, _, run = actions(tmp_path, monkeypatch)
    run(1)
    cl.source_token = "different"
    assert run(2).failed
    assert len(ops) == 3
