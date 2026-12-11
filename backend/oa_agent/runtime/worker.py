"""Run 队列消费者：占槽 → 线程池执行 → 发布流事件 → 释放槽。"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

from oa_agent.runtime.run_queue import (
    RunQueueBackend,
    acquire_slot,
    dequeue,
    release_slot,
)
from oa_agent.runtime.run_stream import RunStreamBackend, publish

log = logging.getLogger(__name__)

LEASE_PREFIX = "run:lease:"
# 与 schema runtime.run_worker_threads 上限对齐，池按此建，实际并发由 inflight 热限
POOL_MAX_WORKERS = 32
ExecuteFn = Callable[[str, dict], dict]
DispatchFn = Callable[[Callable[[], None]], None]


def lease_key(run_id: str) -> str:
    return f"{LEASE_PREFIX}{run_id}"


def touch_lease(kv: Any, run_id: str, ttl: int) -> None:
    kv.set(lease_key(run_id), "1", ttl)


def clear_lease(kv: Any, run_id: str) -> None:
    kv.delete(lease_key(run_id))


def has_lease(kv: Any, run_id: str) -> bool:
    return kv.get(lease_key(run_id)) is not None


def _execute_claimed(
    queue: RunQueueBackend,
    stream: RunStreamBackend,
    kv: Any,
    *,
    run_id: str,
    item: dict,
    execute: ExecuteFn,
) -> None:
    """在工作线程中执行已占槽任务，并在结束时释放槽与租约。"""
    try:
        publish(stream, run_id, "progress", {"phase": "running", "progress": 15, "current_label": "开始处理…"})
        result = execute(run_id, item)
        publish(stream, run_id, "done", result if isinstance(result, dict) else {"run_id": run_id})
    except Exception as exc:  # noqa: BLE001 — 单任务失败不拖垮 worker
        log.exception("Worker 执行失败 run_id=%s", run_id)
        publish(stream, run_id, "error", {"code": "INTERNAL_ERROR", "message": "处理失败，请稍后重试"})
        _ = exc
    finally:
        release_slot(queue, run_id)
        clear_lease(kv, run_id)


def process_one(
    queue: RunQueueBackend,
    stream: RunStreamBackend,
    kv: Any,
    *,
    execute: ExecuteFn,
    max_concurrent: int,
    slot_ttl: int,
    dequeue_timeout: float = 1.0,
    dispatch: DispatchFn | None = None,
) -> bool:
    """处理一条队列任务。空队列返回 False。

    默认同步执行（单测兼容）。传入 ``dispatch`` 时只负责占槽并把工作交给调用方调度。
    """
    item = dequeue(queue, timeout=dequeue_timeout)
    if item is None:
        return False
    run_id = str(item.get("run_id") or "")
    if not run_id:
        return True
    if not acquire_slot(queue, max_concurrent, run_id, slot_ttl):
        # 槽满：重新入队队尾并短暂退避
        from oa_agent.runtime.run_queue import enqueue

        meta = {k: v for k, v in item.items() if k != "run_id"}
        enqueue(queue, run_id, meta)
        time.sleep(0.05)
        return True
    touch_lease(kv, run_id, slot_ttl)

    def work() -> None:
        _execute_claimed(queue, stream, kv, run_id=run_id, item=item, execute=execute)

    if dispatch is not None:
        dispatch(work)
    else:
        work()
    return True


class RunWorker:
    """协调线程：出队占槽；执行线程池并发跑 graph。"""

    def __init__(
        self,
        queue: RunQueueBackend,
        stream: RunStreamBackend,
        kv: Any,
        *,
        execute: ExecuteFn,
        max_concurrent: Callable[[], int],
        slot_ttl: Callable[[], int],
        worker_threads: Callable[[], int] | None = None,
        name: str = "run-worker",
    ) -> None:
        self._queue = queue
        self._stream = stream
        self._kv = kv
        self._execute = execute
        self._max_concurrent = max_concurrent
        self._slot_ttl = slot_ttl
        self._worker_threads = worker_threads or (lambda: 4)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name=name, daemon=True)
        self._inflight = 0
        self._inflight_lock = threading.Lock()
        self._pool: ThreadPoolExecutor | None = None

    @property
    def inflight(self) -> int:
        with self._inflight_lock:
            return self._inflight

    def start(self) -> None:
        self._pool = ThreadPoolExecutor(max_workers=POOL_MAX_WORKERS, thread_name_prefix="run-exec")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)
        pool = self._pool
        self._pool = None
        if pool is not None:
            # 进行中的 run 尽量跑完；不取消已提交任务
            pool.shutdown(wait=True, cancel_futures=False)

    def _thread_limit(self) -> int:
        try:
            n = int(self._worker_threads())
        except Exception:  # noqa: BLE001
            n = 4
        return max(1, min(POOL_MAX_WORKERS, n))

    def _dispatch(self, work: Callable[[], None]) -> None:
        pool = self._pool
        if pool is None:
            work()
            return
        with self._inflight_lock:
            self._inflight += 1

        def wrapped() -> None:
            try:
                work()
            finally:
                with self._inflight_lock:
                    self._inflight -= 1

        pool.submit(wrapped)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                # 本进程线程上限打满则退避，避免无界从队列捞任务
                if self.inflight >= self._thread_limit():
                    time.sleep(0.05)
                    continue
                process_one(
                    self._queue,
                    self._stream,
                    self._kv,
                    execute=self._execute,
                    max_concurrent=int(self._max_concurrent()),
                    slot_ttl=int(self._slot_ttl()),
                    dequeue_timeout=1.0,
                    dispatch=self._dispatch,
                )
            except Exception:  # noqa: BLE001
                log.exception("Worker 循环异常")
                time.sleep(0.5)
