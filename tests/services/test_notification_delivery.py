"""真实任务协调与内存状态库 下的通知交付、补发和早期失败回归。"""

from contextlib import nullcontext
from unittest.mock import Mock

import pytest

from stocking_sheet_sync.infrastructure.queue import QueuedTask
from stocking_sheet_sync.services.sync import SyncService
from stocking_sheet_sync.services.worker import process_one
from tests.services.test_three_copy import setup


def test_source_record_read_failure_sends_failure_card(tmp_path, monkeypatch):
    service, client, _, _, _, _, _ = setup(tmp_path)

    def unavailable(_):
        raise ConnectionError("源记录读取超时")

    monkeypatch.setattr(client, "get_base_record", unavailable)
    result = service.run_record("rec_test", force=True, request_id="event-1")
    assert result.result == "failed"
    assert client.sent_to == ["ou_failure"]
    card = str(client.sent_cards[0])
    assert "rec_test" in card and "源记录读取超时" in card


def test_failed_notification_is_recovered_after_restart_without_copying(tmp_path, monkeypatch):
    service, client, redis, clock, _, _, _ = setup(tmp_path)
    real_send = client.send_card

    def reject(*args, **kwargs):
        raise ConnectionError("消息服务暂不可用")

    monkeypatch.setattr(client, "send_card", reject)
    assert service.run_record("rec_test").result == "copied"
    assert client.sent_to == [] and client.copy_count == 3
    assert any("notifications" in key for key in redis.strings)

    restarted = SyncService(service.config, client, client, service.store, now_provider=clock)
    monkeypatch.setattr(client, "send_card", real_send)
    clock.advance(minutes=2)
    restarted.retry_notifications()
    assert client.sent_to == ["ou_test"] and client.copy_count == 3
    restarted.retry_notifications()
    assert client.sent_to == ["ou_test"]


def test_failed_recipient_does_not_resend_successful_recipient(tmp_path, monkeypatch):
    from dataclasses import replace

    service, client, _, clock, _, _, _ = setup(tmp_path)
    service.config = replace(service.config, notify_open_ids=("ou_test", "ou_other"))
    real_send = client.send_card

    def partial(recipient, card, **kwargs):
        if recipient == "ou_test":
            raise ConnectionError("一个收件人不可达")
        real_send(recipient, card, **kwargs)

    monkeypatch.setattr(client, "send_card", partial)
    assert service.run_record("rec_test").result == "copied"
    assert client.sent_to == ["ou_other"]
    service.retry_notifications()
    assert client.sent_to == ["ou_other"]
    clock.advance(minutes=2)
    monkeypatch.setattr(client, "send_card", real_send)
    service.retry_notifications()
    assert client.sent_to == ["ou_other", "ou_test"]
    assert client.copy_count == 3


def test_notification_persistence_failure_recovers_existing_delivery(tmp_path, monkeypatch):
    service, client, redis, _, _, _, _ = setup(tmp_path)
    original_set = redis.set

    def unavailable(key, *args, **kwargs):
        if "notifications" in key:
            raise ConnectionError("通知无法保存")
        return original_set(key, *args, **kwargs)

    monkeypatch.setattr(redis, "set", unavailable)
    with pytest.raises(RuntimeError, match="通知"):
        service.run_record("rec_test", force=True, request_id="event-1")
    assert client.copy_count == 3 and client.sent_to == []
    monkeypatch.setattr(redis, "set", original_set)
    result = service.run_record("rec_test", force=True, request_id="event-1")
    assert result.result == "unchanged"
    assert client.copy_count == 3 and client.sent_to == ["ou_test"]


def test_exhausted_recovered_task_notifies_before_acknowledging(tmp_path):
    service, client, _, _, _, _, _ = setup(tmp_path)
    queue = Mock()
    queue.take.return_value = QueuedTask("1-0", "rec_test")
    queue.status.return_value = {"attempts": "3"}
    assert not process_one(queue, service, service.config)
    assert client.sent_to == ["ou_failure"] and client.copy_count == 0
    assert queue.finish.call_args.args[1] == "failed"


def test_unhandled_final_task_failure_notifies(tmp_path, monkeypatch):
    service, client, _, _, _, _, _ = setup(tmp_path)
    queue = Mock()
    queue.take.return_value = QueuedTask("1-0", "rec_test")
    queue.status.return_value = {"attempts": "2"}
    queue.begin.return_value = 3

    def unavailable(*args, **kwargs):
        raise ConnectionError("任务启动阶段失败")

    monkeypatch.setattr(service, "run_record", unavailable)
    assert not process_one(queue, service, service.config)
    assert client.sent_to == ["ou_failure"]
    assert "任务启动阶段失败" in str(client.sent_cards[0])
    assert queue.finish.call_args.args[1] == "failed"


def test_replayed_batch_does_not_repeat_delivered_notification(tmp_path):
    service, client, _, _, _, _, _ = setup(tmp_path)
    assert service.run_record("rec_test", force=True, request_id="event-1").result == "copied"
    assert service.run_record("rec_test", force=True, request_id="event-1").result == "unchanged"
    assert client.sent_to == ["ou_test"] and client.copy_count == 3


def test_single_copy_persistence_failure_also_restores_notification(tmp_path, monkeypatch):
    from tests.services.test_sync_service import make_service

    service, client, redis, _ = make_service(tmp_path)
    real_set = redis.set

    def unavailable(key, *args, **kwargs):
        if "notifications" in key:
            raise ConnectionError("通知无法保存")
        return real_set(key, *args, **kwargs)

    monkeypatch.setattr(redis, "set", unavailable)
    with pytest.raises(RuntimeError, match="通知"):
        service.run_record("rec_test")
    monkeypatch.setattr(redis, "set", real_set)
    assert service.run_record("rec_test").result == "unchanged"
    assert client.copy_count == 1 and client.sent_to == ["ou_test"]


def test_expired_notification_claim_cannot_acknowledge_new_sender(tmp_path):
    from stocking_sheet_sync.infrastructure.notification_outbox import NotificationPersistenceError

    service, _, _, _, _, _, _ = setup(tmp_path)
    outbox = service.store.notifications
    key = outbox.enqueue("event", "ou_test", {"schema": "2.0"}, 100)
    first = outbox.claim(key, 100, 300)
    assert first is not None and outbox.claim(key, 200, 300) is None
    second = outbox.claim(key, 401, 300)
    assert second is not None
    assert second.data["uuid"] == first.data["uuid"]
    with pytest.raises(NotificationPersistenceError):
        outbox.complete(first, 402)
    outbox.complete(second, 403, "om_delivered")
    assert outbox.claim(key, 800, 300) is None


def test_missing_delivery_ack_resends_same_uuid_without_copying(tmp_path, monkeypatch):
    service, client, redis, clock, _, _, _ = setup(tmp_path)
    uuids = []
    real_send = client.send_card

    def delivered(recipient, card, **kwargs):
        uuids.append(kwargs["message_uuid"])
        return real_send(recipient, card, **kwargs)

    monkeypatch.setattr(client, "send_card", delivered)
    original_replace = redis.replace

    def lost_ack(key, expected, *args, **kwargs):
        if "notifications" in key and args and '"status": "sent"' in args[0]:
            raise ConnectionError("发送成功但保存回执失败")
        return original_replace(key, expected, *args, **kwargs)

    monkeypatch.setattr(redis, "replace", lost_ack)
    with pytest.raises(RuntimeError, match="通知结果未保存"):
        service.run_record("rec_test")
    assert client.copy_count == 3 and len(uuids) == 1
    monkeypatch.setattr(redis, "replace", original_replace)
    clock.advance(minutes=20)
    service.retry_notifications()
    assert uuids == [uuids[0], uuids[0]] and client.copy_count == 3


def test_consumer_retries_notifications_without_any_new_order(tmp_path, monkeypatch):
    from threading import Event

    from stocking_sheet_sync.services import consumer

    service, client, _, clock, _, _, _ = setup(tmp_path)
    real_send = client.send_card

    def reject(*args, **kwargs):
        raise ConnectionError("暂不可达")

    monkeypatch.setattr(client, "send_card", reject)
    service.run_record("rec_test")
    monkeypatch.setattr(client, "send_card", real_send)
    clock.advance(minutes=2)
    stop = Event()
    queue, owner = Mock(), Mock()
    owner.acquire_run_lock.return_value = "worker-token"

    def no_tasks():
        stop.set()
        return None

    queue.take.side_effect = no_tasks
    monkeypatch.setattr(consumer, "database", lambda _: nullcontext(Mock()))
    monkeypatch.setattr(consumer, "TaskQueue", lambda *args: queue)
    monkeypatch.setattr(consumer, "RunLock", lambda *a, **kw: owner)
    monkeypatch.setattr(consumer, "RunLease", lambda *a: Mock())
    monkeypatch.setattr(consumer, "build_service", lambda *a, **kw: service)
    consumer.consume_session(service.config, stop, Event())
    assert client.sent_to == ["ou_test"] and client.copy_count == 3


def test_notification_persistence_does_not_exhaust_business_retries(tmp_path, monkeypatch):
    from stocking_sheet_sync.infrastructure.notification_outbox import NotificationPersistenceError

    service, client, _, _, _, _, _ = setup(tmp_path)
    queue = Mock()
    queue.take.return_value = QueuedTask("1-0", "rec_test")
    queue.status.return_value = {"attempts": "2"}
    queue.begin.return_value = 3

    def unavailable(*args, **kwargs):
        raise NotificationPersistenceError("成功通知暂时无法落库")

    monkeypatch.setattr(service, "run_record", unavailable)
    assert process_one(queue, service, service.config)
    queue.finish.assert_not_called()
    assert queue.defer.call_args.kwargs["busy"] is True
    assert client.sent_to == []


@pytest.mark.parametrize("attempts", ["0", "3"])
def test_worker_recovers_delivered_result_without_reading_source(tmp_path, monkeypatch, attempts):
    service, client, redis, _, _, _, fills = setup(tmp_path)
    original_set = redis.set

    def unavailable(key, *args, **kwargs):
        if "notifications" in key:
            raise ConnectionError("通知无法保存")
        return original_set(key, *args, **kwargs)

    monkeypatch.setattr(redis, "set", unavailable)
    with pytest.raises(RuntimeError, match="通知"):
        service.run_record("rec_test", force=True, request_id="webhook-1-0")
    monkeypatch.setattr(redis, "set", original_set)

    def inaccessible(_):
        raise AssertionError("恢复已交付结果不应再次读取或筛选源记录")

    monkeypatch.setattr(client, "get_base_record", inaccessible)
    queue = Mock()
    queue.take.return_value = QueuedTask("1-0", "rec_test")
    queue.status.return_value = {"attempts": attempts}
    queue.begin.return_value = 1
    assert not process_one(queue, service, service.config)
    assert queue.finish.call_args.args[1] == "completed"
    assert queue.finish.call_args.args[2]["target_url"].endswith("copy-3")
    assert client.sent_to == ["ou_test"] and client.copy_count == 3 and len(fills) == 1


def test_worker_recovers_single_copy_notification_without_refilling(tmp_path, monkeypatch):
    from dataclasses import replace

    from tests.services.test_sync_service import make_service

    service, client, redis, _ = make_service(tmp_path)
    service.config = replace(service.config, fill_history_enabled=True)
    fills = []

    def partial(*args):
        fills.append(1)
        return {"status": "retryable", "reason": "来源需要核实"}

    service.history_filler = partial
    original_set = redis.set

    def unavailable(key, *args, **kwargs):
        if "notifications" in key:
            raise ConnectionError("通知无法保存")
        return original_set(key, *args, **kwargs)

    monkeypatch.setattr(redis, "set", unavailable)
    with pytest.raises(RuntimeError, match="通知"):
        service.run_record("rec_test", force=True, request_id="webhook-1-0")
    monkeypatch.setattr(redis, "set", original_set)
    queue = Mock()
    queue.take.return_value = QueuedTask("1-0", "rec_test")
    queue.status.return_value = {"attempts": "1"}
    assert not process_one(queue, service, service.config)
    assert fills == [1] and client.copy_count == 1
    assert set(client.sent_to) == {"ou_test", "ou_failure"}
    assert "仅搬运完成" in str(client.sent_cards[0])


def test_final_failed_summary_gets_explicit_terminal_alert(tmp_path, monkeypatch):
    service, client, _, _, _, _, _ = setup(tmp_path)

    def unavailable(_):
        raise ConnectionError("源记录读取超时")

    monkeypatch.setattr(client, "get_base_record", unavailable)
    queue = Mock()
    queue.take.return_value = QueuedTask("1-0", "rec_test")
    queue.status.return_value = {"attempts": "2"}
    queue.begin.return_value = 3
    assert not process_one(queue, service, service.config)
    assert client.sent_to == ["ou_failure", "ou_failure"]
    assert "停止自动重试" in str(client.sent_cards[-1])


def test_invalid_saved_delivery_alerts_instead_of_blocking_consumer(tmp_path, monkeypatch):
    service, client, _, _, _, _, _ = setup(tmp_path)

    def invalid(*args):
        raise ValueError("已保存的批次状态损坏")

    monkeypatch.setattr(service.store, "get_request_state", invalid)
    queue = Mock()
    queue.take.return_value = QueuedTask("1-0", "rec_test")
    queue.status.return_value = {"attempts": "2"}
    queue.begin.return_value = 3
    assert not process_one(queue, service, service.config)
    assert client.sent_to == ["ou_failure"]
    assert "批次状态损坏" in str(client.sent_cards[-1])
    assert queue.finish.call_args.args[1] == "failed"
