"""后台线程串行消费状态库任务，并在连接异常后恢复。"""

import logging
from contextlib import ExitStack
from threading import Event
from time import monotonic

from stocking_sheet_sync.bootstrap import build_service
from stocking_sheet_sync.infrastructure.lease import RunLease, assert_run_lock
from stocking_sheet_sync.infrastructure.postgres import RunLock, database
from stocking_sheet_sync.infrastructure.queue import TaskQueue
from stocking_sheet_sync.services.worker import process_one

LOG = logging.getLogger(__name__)


def consume(config, stop: Event, wake: Event) -> None:
    """
    功能说明：后台串行处理队列，异常后重连；停止时完成当前任务后退出。

    参数：
        config：运行配置，包含状态库连接、锁和重试参数。
        wake：同进程入队唤醒信号。
        stop：主进程发送的停止事件。
    返回值：无；退出时释放本轮连接与锁。
    """
    while not stop.is_set():
        try:
            consume_session(config, stop, wake)
        except Exception:
            LOG.exception("后台处理异常，稍后重试，未完成任务保留")
            stop.wait(config.queue_retry_delay_seconds)


def consume_session(config, stop: Event, wake: Event) -> None:
    """
    功能说明：持有消费者独占锁，恢复并串行消费任务。

    参数：
        config：状态库和处理服务配置。
        wake：同进程入队唤醒信号。
        stop：停止信号，当前任务结束后检查。
    返回值：无；连接或失锁异常交由外层重连。
    """
    with ExitStack() as resources:
        db = resources.enter_context(database(config))
        owner = RunLock(db, worker=True)
        token = None
        while not stop.is_set() and token is None:
            token = owner.acquire_run_lock(config.lock_ttl_seconds)
            if token is None:
                stop.wait(config.queue_retry_delay_seconds)
        if token is None:
            return
        resources.callback(owner.release_run_lock, token)
        lease = RunLease(owner, token, config.lock_ttl_seconds)
        lease.start()
        resources.callback(lease.close)
        queue = TaskQueue(db, token, config.queue_result_ttl_seconds)
        service = build_service(config, resources, db=db)
        next_cleanup = 0
        LOG.info("后台消费者启动，优先恢复未确认任务")
        while not stop.is_set():
            assert_run_lock()
            wake.clear()
            if monotonic() >= next_cleanup:
                queue.cleanup()
                next_cleanup = monotonic() + 3600
            service.retry_notifications()
            retry = process_one(queue, service, config)
            if retry is None and not stop.is_set():
                wake.wait(30)
            elif retry:
                stop.wait(config.queue_retry_delay_seconds)
        LOG.info("后台消费者正常停止")
