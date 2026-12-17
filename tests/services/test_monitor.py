from dataclasses import replace
from unittest.mock import Mock

import pytest

from stocking_sheet_sync.services.monitor import advance, health, monitor_recipient, reconcile
from tests.services.test_three_copy import setup


def test_alerts_are_deduplicated_and_recover_once():
    cards = []
    state = {}

    def tick(issues):
        advance(
            state, "service", issues, lambda name, problem, uid: cards.append((name, problem, uid))
        )

    tick({"queue": "积压"})
    tick({})
    assert not cards and not state
    for _ in range(4):
        tick({"queue": "积压"})
    assert len(cards) == 1
    tick({})
    tick({})
    assert len(cards) == 2 and cards[1][1] == "" and cards[0][2] != cards[1][2]


def test_notification_failure_keeps_incident_and_id():
    state = {}
    send = Mock(side_effect=[OSError(), None])
    for _ in range(3):
        advance(state, "base", {"rec": "未交付"}, send)
    assert send.call_count == 2 and send.call_args_list[0] == send.call_args_list[1]
    advance(state, "service", {}, send)
    assert send.call_count == 2


def test_monitor_owner_must_be_configured_in_both_lists(tmp_path):
    service, *_ = setup(tmp_path)
    with pytest.raises(ValueError):
        monitor_recipient(service.config)
    cfg = replace(service.config, monitor_open_id="ou_test", failure_notify_open_ids=("ou_test",))
    assert monitor_recipient(cfg) == "ou_test"


def test_reconcile_missing_skipped_closed_and_delivered(tmp_path):
    s, client, *_ = setup(tmp_path)
    client._request = Mock()
    record = client.get_base_record("rec_test")

    def items(rid, fields):
        return {"record_id": rid, "fields": fields}

    records = [
        items("rec_test", record.fields),
        items("rec_blank", {"状态": "需求收集"}),
        items("rec_closed", {"状态": "完成"}),
        items(
            "rec_ex",
            {
                "状态": "需求收集",
                "下单表格": {"link": "https://example.feishu.cn/sheets/ex", "text": "抖音专供"},
            },
        ),
    ]
    client._request.return_value = {"items": records, "has_more": False}
    assert set(reconcile(s.config, client, s.store)) == {"rec_test", "rec_blank"}
    assert s.run_record("rec_test", force=True, request_id="webhook-1-0").copied
    assert set(reconcile(s.config, client, s.store)) == {"rec_blank"}
    assert client.copy_count == 3


def test_stale_queue_and_worker_owner_notifications():
    db = Mock()
    db.health.return_value = (True, False, False)
    assert not health(db, "me", 2000)
    db.health.return_value = (False, True, True)
    assert set(health(db, "me", 2000)) == {"worker", "queue", "notification"}
