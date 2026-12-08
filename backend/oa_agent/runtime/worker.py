"""Run 队列消费者：占槽 → 执行 → 发布流事件 → 释放槽。"""

from __future__ import annotations

import logging
import threading
import time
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
ExecuteFn = Callable[[str, dict], dict]


def lease_key(run_id: str) -> str:
    return f"{LEASE_PREFIX}{run_id}"


def touch_lease(kv: Any, run_id: str, ttl: int) -> None:
    kv.set(lease_key(run_id), "1", ttl)


def clear_lease(kv: Any, run_id: str) -> None:
    kv.delete(lease_key(run_id))


def has_lease(kv: Any, run_id: str) -> bool:
    return kv.get(lease_key(run_id)) is not None


def process_one(
    queue: RunQueueBackend,
    stream: RunStreamBackend,
    kv: Any,
    *,
    execute: ExecuteFn,
    max_concurrent: int,
    slot_ttl: int,
    dequeue_timeout: float = 1.0,
) -> bool:
    """处理一条队列任务。空队列返回 False。"""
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
    return True


class RunWorker:
    """后台循环线程。"""

    def __init__(
        self,
        queue: RunQueueBackend,
        stream: RunStreamBackend,
        kv: Any,
        *,
        execute: ExecuteFn,
        max_concurrent: Callable[[], int],
        slot_ttl: Callable[[], int],
        name: str = "run-worker",
    ) -> None:
        self._queue = queue
        self._stream = stream
        self._kv = kv
        self._execute = execute
        self._max_concurrent = max_concurrent
        self._slot_ttl = slot_ttl
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name=name, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                process_one(
                    self._queue,
                    self._stream,
                    self._kv,
                    execute=self._execute,
                    max_concurrent=int(self._max_concurrent()),
                    slot_ttl=int(self._slot_ttl()),
                    dequeue_timeout=1.0,
                )
            except Exception:  # noqa: BLE001
                log.exception("Worker 循环异常")
                time.sleep(0.5)
