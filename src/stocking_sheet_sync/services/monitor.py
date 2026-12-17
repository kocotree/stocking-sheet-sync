"""独立于 Web/Worker 的轻量巡检。只读业务系统，告警状态保存在独立卷。"""

from __future__ import annotations

import hashlib
import json
import logging
import time
import uuid
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import quote

import httpx

from stocking_sheet_sync.infrastructure.feishu.client import FeishuClient
from stocking_sheet_sync.infrastructure.postgres import database
from stocking_sheet_sync.infrastructure.state import StateStore
from stocking_sheet_sync.services.source_filter import exclusive_source_reason
from stocking_sheet_sync.services.sync import matches_required_fields, parse_source_sheet
from stocking_sheet_sync.settings import load_config

LOG = logging.getLogger(__name__)
INTERVAL = 300
STALE_SECONDS = 900
STATE = Path("/app/monitor/alerts.json")


def monitor_recipient(cfg):
    user = cfg.monitor_open_id
    if not user or user not in cfg.notify_open_ids or user not in cfg.failure_notify_open_ids:
        raise ValueError("巡检接收人必须明确指定，并在成功、失败通知名单中")
    return user


def health(db, recipient, now):
    issues = {}
    active, stalled, overdue = db.health(recipient, now - STALE_SECONDS)
    if not active:
        issues["worker"] = "后台消费线程失去运行锁"
    if stalled:
        issues["queue"] = "最早的搬运任务已超过15分钟未结束"
    if overdue:
        issues["notification"] = "有发给你的搬运结果超过15分钟未送达"
    return issues


def records(config, data):
    """仅拉取筛选字段及原表链接，完整翻页才视为一次成功巡检。"""
    if not config.required_fields:
        raise ValueError("缺少待处理记录筛选条件")
    path = (
        f"/open-apis/bitable/v1/apps/{quote(config.base_app_token, safe='')}"
        f"/tables/{quote(config.base_table_id, safe='')}/records/search"
    )
    params = {"page_size": "100"}
    body = {
        "field_names": [config.link_field_name, *config.required_fields],
        "filter": {
            "conjunction": "and",
            "conditions": [
                {"field_name": k, "operator": "is", "value": [v]}
                for k, v in config.required_fields.items()
            ],
        },
    }
    seen = set()
    while True:
        page = data._request("POST", path, params=dict(params), json_body=body)
        for row in page["items"]:
            if matches_required_fields(row["fields"], config.required_fields):
                yield (
                    row["record_id"],
                    parse_source_sheet(row["fields"].get(config.link_field_name)),
                )
        if not page["has_more"]:
            return
        cursor = page["page_token"]
        if not cursor or cursor in seen:
            raise ValueError("分页异常")
        params["page_token"] = cursor
        seen.add(cursor)


def reconcile(config, data, store):
    missing = {}
    for rid, sheet in records(config, data):
        if not sheet:
            missing[rid] = "需求收集中的记录缺少有效下单表格链接"
            continue
        source, title = sheet.token, sheet.title
        if sheet.mention_type == "Wiki":
            source, kind, name = data.resolve_wiki_node(source)
            title = name or title
            if kind != "sheet":
                missing[rid] = "下单链接不是电子表格"
                continue
        if exclusive_source_reason(title, config.config_path):
            continue
        state = store.latest_order(rid)
        if not state or state.source_token != source or state.status != "copied":
            missing[rid] = f"{title} 尚未找到本次交付记录"
        elif state.workflow == "triple":
            target = store.working_target(state)
            step = store.get_step(target, "delivery")
            if not step or step.status != "copied" or step.target_token != target.target_token:
                missing[rid] = f"{title} 交付记录不完整"
    return missing


def advance(state, scope, issues, send):
    """连续两次异常通知一次。失败重试复用消息身份，恢复单独通知。"""
    observed = {scope + "/" + name: message for name, message in issues.items()}
    for key in sorted(set(observed) | {k for k in state if k.startswith(scope + "/")}):
        if key in observed:
            if key not in state:
                state[key] = {"id": uuid.uuid4().hex, "alerted": False}
                continue
            if state[key]["alerted"]:
                continue
        elif not state[key]["alerted"]:
            del state[key]
            continue
        identity = state[key]["id"] + ("-alert" if key in observed else "-resolved")
        try:
            send(key, observed.get(key, ""), hashlib.sha256(identity.encode()).hexdigest()[:32])
        except Exception:
            LOG.error("巡检消息未送达，将重试 %s", key)
            continue
        if key in observed:
            state[key]["alerted"] = True
        else:
            del state[key]


def probe(config, recipient, check_orders):
    result = {}
    try:
        resp = httpx.get("http://stocking-sheet-sync:5000/healthz", timeout=5, trust_env=False)
        resp.raise_for_status()
        if resp.json()["status"] != "ok":
            raise ValueError
    except Exception:
        result["service"] = "搬运服务健康检查失败"
    orders = None
    with ExitStack() as stack:
        try:
            db = stack.enter_context(database(config))
            store = StateStore(db)
            result.update(health(db, recipient, time.time()))
        except Exception:
            result["database"] = "状态库或队列读取失败，暂时无法检查待处理记录"
            return result, None
        if check_orders:
            try:
                client = FeishuClient(
                    config, config.feishu_data_app_id, config.feishu_data_app_secret, "monitor"
                )
                stack.callback(client.close)
                orders = reconcile(config, client, store)
            except Exception:
                LOG.error("未完成飞书记录核对")
    return result, orders


def main():
    config = load_config()
    recipient = monitor_recipient(config)
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    message = FeishuClient(
        config, config.feishu_message_app_id, config.feishu_message_app_secret, "monitor"
    )

    def send(key, details, uid):
        label = "下单需求巡检异常" if details else "下单需求巡检恢复"
        target = key.split("/", 1)[1]
        description = details or "该项检查已恢复正常"
        lines = [
            {
                "tag": "div",
                "text": {"tag": "plain_text", "content": description + "（" + target + "）"},
            }
        ]
        if key.startswith("order/"):
            url = (
                f"https://kocotree.feishu.cn/base/{config.base_app_token}"
                f"?table={config.base_table_id}&record={target}"
            )
            lines.append({"tag": "markdown", "content": f"[查看原始记录]({url})"})
        card = {
            "header": {
                "template": "orange" if details else "green",
                "title": {"tag": "plain_text", "content": label},
            },
            "elements": lines,
        }
        message.send_card(recipient, card, message_uuid=uid)

    i = 0
    while True:
        started = time.monotonic()
        check_orders = i % 3 == 0
        issues, orders = probe(config, recipient, check_orders)
        if "database" in issues:
            for name in ("worker", "queue", "notification"):
                if "system/" + name in state:
                    issues[name] = issues["database"]
        advance(state, "system", issues, send)
        if check_orders:
            advance(state, "base", {} if orders is not None else {"read": "不能核对下单记录"}, send)
            if orders is not None:
                advance(state, "order", orders, send)
        tmp = STATE.with_suffix(".tmp")
        tmp.write_text(json.dumps(state))
        tmp.replace(STATE)
        print(
            f"巡检完成 服务异常={len(issues)} 核单={check_orders} "
            f"未交付={len(orders) if orders is not None else '-'}",
            flush=True,
        )
        i += 1
        time.sleep(max(1, INTERVAL - time.monotonic() + started))


if __name__ == "__main__":
    main()
