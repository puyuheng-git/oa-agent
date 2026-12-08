"""Run 执行队列与集群并发槽（Memory 测 / Redis 生产）。"""

from __future__ import annotations

import json
import threading
import time
from typing import Any, Protocol

QUEUE_KEY = "run:queue"
SLOT_SET_KEY = "run:slots"
SLOT_KEY_PREFIX = "run:slot:"


class RunQueueBackend(Protocol):
    def enqueue_raw(self, payload: str) -> None: ...
    def dequeue_raw(self, timeout: float) -> str | None: ...
    def queue_raw_items(self) -> list[str]: ...
    def slot_count(self) -> int: ...
    def slot_add(self, run_id: str, ttl: int) -> bool: ...
    def slot_remove(self, run_id: str) -> None: ...


class MemoryRunQueue:
    """进程内 FIFO + 信号量，供单测与 OA_AGENT_ROLE=all 无 Redis 时兜底。"""

    def __init__(self) -> None:
        self._q: list[str] = []
        self._slots: dict[str, float] = {}
        self._cv = threading.Condition()

    def enqueue_raw(self, payload: str) -> None:
        with self._cv:
            self._q.append(payload)
            self._cv.notify()

    def dequeue_raw(self, timeout: float) -> str | None:
        deadline = time.monotonic() + max(0.0, timeout)
        with self._cv:
            while not self._q:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._cv.wait(timeout=remaining)
            return self._q.pop(0)

    def queue_raw_items(self) -> list[str]:
        with self._cv:
            return list(self._q)

    def _purge_slots(self) -> None:
        now = time.monotonic()
        dead = [rid for rid, exp in self._slots.items() if exp <= now]
        for rid in dead:
            self._slots.pop(rid, None)

    def slot_count(self) -> int:
        with self._cv:
            self._purge_slots()
            return len(self._slots)

    def slot_add(self, run_id: str, ttl: int) -> bool:
        with self._cv:
            self._purge_slots()
            if run_id in self._slots:
                self._slots[run_id] = time.monotonic() + ttl
                return True
            # 容量由调用方 acquire_slot 检查；此处只写入
            self._slots[run_id] = time.monotonic() + ttl
            return True

    def slot_remove(self, run_id: str) -> None:
        with self._cv:
            self._slots.pop(run_id, None)

    def dequeue(self, timeout: float = 1.0) -> dict[str, Any] | None:
        raw = self.dequeue_raw(timeout)
        return json.loads(raw) if raw else None


class RedisRunQueue:
    def __init__(self, client: Any) -> None:
        self.client = client

    def enqueue_raw(self, payload: str) -> None:
        self.client.lpush(QUEUE_KEY, payload)

    def dequeue_raw(self, timeout: float) -> str | None:
        # BRPOP 超时单位秒；0 表示立刻
        wait = max(1, int(timeout)) if timeout >= 1 else (1 if timeout > 0 else 0)
        if wait == 0:
            raw = self.client.rpop(QUEUE_KEY)
            return raw.decode() if isinstance(raw, bytes) else raw
        item = self.client.brpop(QUEUE_KEY, timeout=wait)
        if not item:
            return None
        _key, raw = item
        return raw.decode() if isinstance(raw, bytes) else raw

    def queue_raw_items(self) -> list[str]:
        items = self.client.lrange(QUEUE_KEY, 0, -1) or []
        # LPUSH 后左边是最新，右边是最旧；排队位置从最旧开始算 1
        out: list[str] = []
        for raw in reversed(items):
            out.append(raw.decode() if isinstance(raw, bytes) else raw)
        return out

    def slot_count(self) -> int:
        return int(self.client.scard(SLOT_SET_KEY) or 0)

    def slot_add(self, run_id: str, ttl: int) -> bool:
        pipe = self.client.pipeline()
        pipe.sadd(SLOT_SET_KEY, run_id)
        pipe.set(f"{SLOT_KEY_PREFIX}{run_id}", "1", ex=max(1, ttl))
        pipe.execute()
        return True

    def slot_remove(self, run_id: str) -> None:
        pipe = self.client.pipeline()
        pipe.srem(SLOT_SET_KEY, run_id)
        pipe.delete(f"{SLOT_KEY_PREFIX}{run_id}")
        pipe.execute()


def enqueue(backend: RunQueueBackend, run_id: str, meta: dict | None = None) -> None:
    payload = {"run_id": run_id, **(meta or {})}
    backend.enqueue_raw(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))


def dequeue(backend: RunQueueBackend, timeout: float = 1.0) -> dict[str, Any] | None:
    raw = backend.dequeue_raw(timeout)
    return json.loads(raw) if raw else None


def queue_position(backend: RunQueueBackend, run_id: str) -> int | None:
    for i, raw in enumerate(backend.queue_raw_items(), start=1):
        try:
            item = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if item.get("run_id") == run_id:
            return i
    return None


def _has_slot(backend: RunQueueBackend, run_id: str) -> bool:
    if isinstance(backend, MemoryRunQueue):
        with backend._cv:
            backend._purge_slots()
            return run_id in backend._slots
    if isinstance(backend, RedisRunQueue):
        return bool(backend.client.sismember(SLOT_SET_KEY, run_id))
    return False


def acquire_slot(backend: RunQueueBackend, max_concurrent: int, run_id: str, ttl: int) -> bool:
    """占并发槽；已持有则续约。满员且非本 run 返回 False。"""
    if _has_slot(backend, run_id):
        backend.slot_add(run_id, ttl)
        return True
    if backend.slot_count() >= max_concurrent:
        return False
    backend.slot_add(run_id, ttl)
    return True


def release_slot(backend: RunQueueBackend, run_id: str) -> None:
    backend.slot_remove(run_id)
