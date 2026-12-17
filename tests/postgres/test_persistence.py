import json
import time
from dataclasses import replace

import pytest

from tests.services.test_three_copy import setup


def test_unprepared_or_wrong_namespace_cannot_accept_orders(empty_db):
    from stocking_sheet_sync.infrastructure.migration import install
    from stocking_sheet_sync.infrastructure.queue import Inbox

    with pytest.raises(Exception, match="初始化|ss_install"):
        Inbox(empty_db)
    install(empty_db, empty=True)
    with pytest.raises(RuntimeError, match="命名空间"):
        Inbox(replace(empty_db, state_prefix="other"))
    with pytest.raises(ValueError, match="STATE_DATABASE_URL"):
        Inbox(replace(empty_db, state_database_url=""))


def test_recover_pending_before_new_orders_and_fence_previous_worker(db, config):
    from stocking_sheet_sync.infrastructure.postgres import RunLock, database
    from stocking_sheet_sync.infrastructure.queue import Inbox, TaskQueue

    inbox = Inbox(config)
    first = inbox.enqueue("rec_1")
    second = inbox.enqueue("rec_2")
    assert first != second and inbox.wake.is_set()
    owner = RunLock(db, worker=True)
    token = owner.acquire_run_lock(300)
    old = TaskQueue(db, token, 604800)
    task = old.take()
    assert task.task_id == first and old.begin(task) == 1
    with database(config) as fresh:
        new_owner = RunLock(fresh, worker=True)
        assert new_owner.acquire_run_lock(300) is None
        db.conn.execute("UPDATE ss_leases SET expires_at=now()")
        assert not owner.renew_run_lock(token, 300)
        new_token = new_owner.acquire_run_lock(300)
        owner.release_run_lock(token)
        queue = TaskQueue(fresh, new_token, 604800)
        assert queue.take() == task
        with pytest.raises(RuntimeError):
            old.finish(task, "failed", {})
        assert queue.begin(task) == 2
        queue.defer(task, "busy", busy=True)
        assert queue.status(first)["attempts"] == "1"
        queue.finish(task, "completed", {"ok": True})
        assert queue.take().task_id == second
        assert json.loads(queue.status(first)["result"]) == {"ok": True}
        with pytest.raises(RuntimeError):
            queue.begin(task)
        db.conn.execute("UPDATE ss_jobs SET expires_at=now() WHERE task_id=%s", (first,))
        assert not queue.status(first)
        queue.cleanup()
        assert db.conn.execute("SELECT task_id FROM ss_jobs").fetchall() == [(second,)]


def test_real_store_recovers_delivered_copy_and_outbox_across_restart(db, config, tmp_path):
    from stocking_sheet_sync.infrastructure.notification_outbox import NotificationPersistenceError
    from stocking_sheet_sync.infrastructure.postgres import database
    from stocking_sheet_sync.infrastructure.state import StateStore

    service, client, _, _, ops, files, fills = setup(tmp_path)
    service.store = StateStore(db)
    first = service.run_record("rec_test", force=True, request_id="batch-1")
    assert first.result == "copied"
    files["copy-3"]["manual"] = 0
    with database(config) as fresh:
        service.store = StateStore(fresh)
        again = service.run_record("rec_test", force=True, request_id="batch-1")
        assert again.target_url == first.target_url and again.result == "unchanged"
        assert len(ops) == 3 and fills == ["copy-2"] and files["copy-3"]["manual"] == 0
        assert service.store.latest_order("rec_test").request_id == "batch-1"
        box = service.store.notifications
        key = box.enqueue("event", "me", {"title": "下单"}, 1)
        claim = box.claim(key, 1, 30)
        assert not list(box.due(30))
        assert list(box.due(31)) == [key]
        retry = StateStore(db).notifications.claim(key, 31, 30)
        assert retry.data["uuid"] == claim.data["uuid"]
        with pytest.raises(NotificationPersistenceError):
            box.complete(claim, 32)
        box.defer(retry, 32, "timeout")
        assert not list(box.due(151))
        box.complete(box.claim(key, 152, 30), 153)
        assert not list(box.due(500))
        assert len(client.sent_to) == 1


def test_monitor_detects_stale_work_and_only_owners_messages(db, config):
    from stocking_sheet_sync.infrastructure.postgres import RunLock
    from stocking_sheet_sync.infrastructure.queue import Inbox
    from stocking_sheet_sync.infrastructure.state import StateStore
    from stocking_sheet_sync.services.monitor import health

    assert set(health(db, "me", time.time())) == {"worker"}
    RunLock(db, worker=True).acquire_run_lock(300)
    Inbox(config).enqueue("rec_a")
    StateStore(db).notifications.enqueue("e", "me", {}, time.time())
    assert not health(db, "me", time.time())
    assert set(health(db, "me", time.time() + 901)) == {"queue", "notification"}
    assert set(health(db, "other", time.time() + 901)) == {"queue"}


def test_expired_worker_cannot_enter_notification_recovery(db, config):
    from stocking_sheet_sync.infrastructure.postgres import RunLock
    from stocking_sheet_sync.infrastructure.queue import Inbox, TaskQueue

    Inbox(config).enqueue("rec")
    token = RunLock(db, worker=True).acquire_run_lock(300)
    queue = TaskQueue(db, token, 604800)
    db.conn.execute("UPDATE ss_leases SET expires_at=now()")
    with pytest.raises(RuntimeError):
        queue.take()


def test_sales_database_is_rejected_before_connecting(empty_db):
    from stocking_sheet_sync.infrastructure.postgres import connect

    with pytest.raises(ValueError, match="只读"):
        connect(replace(empty_db, state_database_url="postgresql://localhost/data_warehouse_rpa"))


def test_real_postgres_repeated_webhook_preserves_zero_and_manual_value_on_insert(
    db, tmp_path, monkeypatch
):
    from stocking_sheet_sync.infrastructure.state import StateStore
    from tests.services.test_refresh import actions, sheet

    service, client, ops, files, fills, run = actions(tmp_path, monkeypatch)
    service.store = StateStore(db)
    first = run(1)
    cells = files["copy-3"]["cells"]
    cells["E5"] = {"value": 0}
    cells["F5"] = {"value": 19}
    assert run(2).target_url == first.target_url
    assert len(ops) == 3 and len(client.sent_cards) == 1
    files["source-token"] = sheet(("111", "333", "222"))
    assert run(3).target_url == first.target_url
    assert files["copy-3"]["cells"]["E6"] == {"value": 0}
    assert files["copy-3"]["cells"]["F6"] == {"value": 19}
    assert run(4).result == "unchanged"
    assert len(fills) == 2 and len(client.sent_cards) == 2


def test_database_disconnect_after_delivery_restores_same_task_without_recopy(
    config, tmp_path, monkeypatch
):
    from psycopg import OperationalError

    from stocking_sheet_sync.infrastructure.postgres import RunLock, database
    from stocking_sheet_sync.infrastructure.queue import Inbox, TaskQueue
    from stocking_sheet_sync.infrastructure.state import StateStore
    from stocking_sheet_sync.services.worker import process_one
    from tests.services.test_refresh import actions

    service, client, ops, files, fills, _ = actions(tmp_path, monkeypatch)
    task_id = Inbox(config).enqueue("rec_test")
    with database(config) as db:
        token = RunLock(db, worker=True).acquire_run_lock(300)
        queue = TaskQueue(db, token, 604800)
        service.store = StateStore(db)
        task = queue.take()
        queue.begin(task)
        assert service.run_record(
            task.record_id, force=True, request_id="webhook-" + task_id
        ).copied
        # 直接断开底层连接，覆盖直连和事务池的恢复路径。
        getattr(db.conn, "connection", db.conn).close()
        with pytest.raises(OperationalError):
            queue.finish(task, "completed", {})
    with database(config) as recovered:
        recovered.conn.execute("UPDATE ss_leases SET expires_at=now()")
        token = RunLock(recovered, worker=True).acquire_run_lock(300)
        queue = TaskQueue(recovered, token, 604800)
        service.store = StateStore(recovered)
        assert process_one(queue, service, config) is False
        assert queue.status(task_id)["status"] == "completed" and queue.take() is None
        assert len(ops) == 3 and len(client.sent_cards) == 1 and len(fills) == 1


def test_webhook_wakes_idle_consumer_and_shuts_down_without_an_open_transaction(
    config, tmp_path, monkeypatch, db
):
    from threading import Event, Thread

    from stocking_sheet_sync.entrypoints.web import create_app
    from stocking_sheet_sync.infrastructure.queue import Inbox
    from stocking_sheet_sync.infrastructure.state import StateStore
    from stocking_sheet_sync.services import consumer
    from tests.services.test_refresh import actions

    service, client, ops, *_ = actions(tmp_path, monkeypatch)
    inbox = Inbox(config)
    stop, idle, done = Event(), Event(), Event()
    app = create_app(config, service=inbox)

    def build(config, resources, db):
        service.store = StateStore(db)
        return service

    monkeypatch.setattr(consumer, "build_service", build)
    original_wait = inbox.wake.wait

    def wait(timeout):
        if idle.is_set():
            done.set()
        idle.set()
        return original_wait(timeout)

    monkeypatch.setattr(inbox.wake, "wait", wait)
    thread = Thread(target=consumer.consume_session, args=(config, stop, inbox.wake), daemon=True)
    thread.start()
    try:
        assert idle.wait(3)
        result = app.test_client().post(
            "/webhooks/base-record",
            json={"record_id": "rec_test"},
            headers={"Authorization": f"Bearer {config.webhook_secret}"},
        )
        assert result.status_code == 202
        assert done.wait(3)
        assert db.conn.execute(
            "SELECT status FROM ss_jobs WHERE task_id=%s", (result.json["task_id"],)
        ).fetchone() == ("completed",)
        assert len(ops) == 3 and len(client.sent_cards) == 1
        assert db.conn.execute(
            "SELECT count(*) FROM pg_stat_activity "
            "WHERE application_name='stocking-sheet-sync' AND state='idle in transaction'"
        ).fetchone() == (0,)
    finally:
        stop.set()
        inbox.wake.set()
        thread.join(timeout=3)
    assert not thread.is_alive()
    assert not db.conn.execute("SELECT * FROM ss_leases").fetchall()
