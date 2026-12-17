"""自动重触发在运行锁下比较原始备份，结构变化时先在隔离副本验证。"""

from __future__ import annotations

import re
import uuid
from pathlib import Path
from urllib.parse import quote

from stocking_sheet_sync.domain.models import CopyResult, CopyStep
from stocking_sheet_sync.domain.sheets.refresh import (
    Grid,
    blank_plan,
    carry,
    change_plan,
    content,
)
from stocking_sheet_sync.infrastructure.feishu.sheets import read_sheet, revision
from stocking_sheet_sync.services.copies import copy_step
from stocking_sheet_sync.services.fill import HistoryFiller
from stocking_sheet_sync.settings import load_sales_config


def _previous(service, state):
    store = service.store
    last = store.latest_order(state.record_id, exclude=state.attempt_id)
    if not last:
        return None
    if (
        last.status != "copied"
        or last.workflow != "triple"
        or last.delivery_folder_token != state.delivery_folder_token
        or last.source_token != state.source_token
        or last.started_at > state.started_at
    ):
        raise ValueError("同单已有未确认批次或来源、目录已变，请核对原交付")
    target = store.working_target(last)
    for item in (last, target):
        receipt = store.get_step(item, "delivery")
        if (
            not receipt
            or receipt.status != "copied"
            or receipt.target_token != item.target_token
            or item.target_token == state.source_token
            or receipt.target_url != item.target_url
        ):
            raise ValueError("原交付身份不一致，停止更新")
    return last, target


def _read(service, state, token):
    cfg = load_sales_config(Path(service.config.config_path))
    client = service.data_client
    sid = service.config.sheet_ids.get(state.record_id) or HistoryFiller(client).find_sheet(
        token, cfg
    )
    return Grid(read_sheet(token, sid, client=client), cfg)


def _stable(client, *grids):
    for grid in grids:
        if revision(client, grid.token, grid.sid) != grid.revision:
            raise ValueError("核对期间表格发生变化，停止本次写入")


def unchanged(service, state, summary):
    previous = _previous(service, state)
    if not previous:
        return False
    last, target = previous
    ref = service.store.get_step(last, "original")
    if not ref or ref.status != "copied" or ref.source_token != state.source_token:
        raise ValueError("上次原始备份不完整，停止重复搬运")
    baseline = _read(service, state, ref.target_token)
    current = _read(service, state, state.source_token)
    if baseline.structure != current.structure:
        return False
    old = _read(service, state, target.target_token)
    if old.products != current.products:
        raise ValueError("市场部表与本次商品清单不一致，请核对原链接")
    _stable(service.data_client, current, old)
    summary.unchanged = 1
    summary.result = "unchanged"
    summary.reason = "同单结构未变，保留原交付，不重复填写"
    summary.target_url = target.target_url
    if target == last:
        outcome = service.store.get_outcome(last)
        if outcome is None:
            raise ValueError("原交付缺少填充结果，请先核对")
        for field in ("history_status", "forecast_status", "fill_degraded", "notification_details"):
            if field in outcome:
                setattr(summary, field, outcome[field])
        if outcome.get("reason"):
            summary.reason += "。上次结果为" + outcome["reason"]
    return True


def _ranges(sid, changes):
    columns = {}
    for addr, value in changes.items():
        col, n = re.fullmatch(r"([A-Z]+)(\d+)", addr).groups()
        columns.setdefault(col, {})[int(n)] = value
    ranges = []
    for col, items in columns.items():
        last = None
        for n, value in sorted(items.items()):
            if last is None or n != last + 1:
                start = n
                ranges.append({"values": []})
            ranges[-1]["range"] = f"{sid}!{col}{start}:{col}{n}"
            ranges[-1]["values"].append([value])
            last = n
    return ranges


def submit(client, grid, plan):
    """每次写前核对版本，不重试结果未知的写请求。"""
    base = "/open-apis/sheets/v2/spreadsheets/" + quote(grid.token, safe="") + "/"
    expected = grid.revision
    blocks = _ranges(grid.sid, plan.values)

    def write(endpoint, body):
        nonlocal expected
        if revision(client, grid.token, grid.sid) != expected:
            raise ValueError("表格已被修改，请先核对")
        client._request("POST", base + endpoint, json_body=body, retry=False)
        expected += 1
        if revision(client, grid.token, grid.sid) != expected:
            raise ValueError("写入版本异常，保留备份并停止")

    if plan.insert:
        first, count = plan.insert
        write(
            "insert_dimension_range",
            {
                "dimension": {
                    "sheetId": grid.sid,
                    "majorDimension": "ROWS",
                    "startIndex": first - 1,
                    "endIndex": first - 1 + count,
                },
                "inheritStyle": "BEFORE" if first > grid.height + 1 else "AFTER",
            },
        )
    for n in range(0, len(blocks), 50):
        write("values_batch_update", {"valueRanges": blocks[n : n + 50]})


def _verify(after, expected):
    if (
        after.number() != expected["row_count"]
        or sorted(after.snapshot["merges"]) != sorted(expected["merges"])
        or after.cells.keys() != expected["cells"].keys()
    ):
        raise ValueError("重搬后布局核验不一致")
    for addr, cell in after.cells.items():
        if content(cell) != content(expected["cells"][addr]):
            raise ValueError(f"重搬后 {addr} 核验不一致")
        if cell.get("formula") and str(cell.get("value")).startswith("#"):
            raise ValueError(f"重搬后 {addr} 公式异常")


def refresh_delivery(service, state, original, filled, outcome):
    previous = _previous(service, state)
    if not previous:
        return None
    _, target = previous
    if outcome["fill_degraded"]:
        raise ValueError("重搬填充失败，保留原市场部表，不切换到未填副本")
    store = service.store
    client = service.data_client

    def read(token):
        return _read(service, state, token)

    def backup(stage, token, label):
        return copy_step(
            service, state, stage, token, state.backup_folder_token, state.backup_name + "-" + label
        ).target_token

    def prepare(grid, pristine, plan):
        # 交付明确被拒绝后恢复时，已验证的隔离副本可以直接复用。
        try:
            _verify(grid, plan.expected)
            return grid
        except ValueError:
            _verify(grid, pristine)
        submit(client, grid, plan)
        checked = read(grid.token)
        _verify(checked, plan.expected)
        return checked

    current = read(state.source_token)
    if read(original.target_token).structure != current.structure:
        raise ValueError("原表结构在备份后已变化，请重新核对")
    old = read(target.target_token)
    fresh = read(filled.target_token)
    if fresh.products != current.products:
        raise ValueError("处理副本与原表商品不一致")
    _stable(client, current, old)
    prior = backup("prior", old.token, "更新前运营备份")
    _verify(read(prior), old.snapshot)
    plan = change_plan(old, fresh)
    if plan is not None:
        trial = read(backup("trial", prior, "原表更新核验"))
        prepare(trial, old.snapshot, plan)
        _stable(client, current, fresh, old)
        store.refresh_notice(state, "已更新原表，继续使用原链接，运营已填内容保留。")
        step = CopyStep(
            "delivery",
            fresh.token,
            state.delivery_folder_token,
            old.snapshot["title"],
            uuid.uuid4().hex,
        )
        if not store.begin_step(state, step):
            raise ValueError("已有原表更新占位，请核对")
        submit(client, old, plan)
        _verify(read(old.token), plan.expected)
        result = CopyResult(step.name, old.token, "sheet", target.target_url)
        return store.finish_step(state, step, result, service._now_text())

    migration = carry(old, fresh)
    plan = blank_plan(fresh, migration.values)
    candidate = read(backup("candidate", fresh.token, "运营需求迁移核验"))
    checked = prepare(candidate, fresh.snapshot, plan)
    notice = f"结构已变，请使用新链接。按商品编码和平台保留了 {len(migration.values)} 格人工需求。"
    if migration.conflicts:
        notice += f" {migration.conflicts} 格有冲突，保留新表已有值，请核对。"
    if migration.removed:
        notice += f" {migration.removed} 格商品或栏位已取消，保留在旧表。"
    notice += " 自加参考列及备注请核对原表。"
    _stable(client, current, checked, old)
    store.refresh_notice(state, notice)
    return copy_step(
        service, state, "delivery", candidate.token, state.delivery_folder_token, state.target_name
    )
