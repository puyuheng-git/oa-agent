"""跨进程 Run 事件流：Worker publish，API SSE subscribe。"""

from __future__ import annotations

import json
import queue
import threading
from collections import defaultdict
from typing import Any, Iterator, Protocol

CHANNEL_PREFIX = "run:stream:"
TERMINAL_EVENTS = frozenset({"done", "error"})


class RunStreamBackend(Protocol):
    def publish_raw(self, run_id: str, payload: str) -> None: ...
    def subscribe_raw(self, run_id: str, *, heartbeat_sec: float) -> Iterator[str | None]: ...
    def subscriber_count(self, run_id: str) -> int: ...


class MemoryRunStream:
    """进程内 fan-out；ROLE=all 与单测使用。带缓冲，避免订阅晚于 done。"""

    def __init__(self, buffer_limit: int = 64) -> None:
        self._lock = threading.Lock()
        self._subs: dict[str, list[queue.Queue[str | None]]] = defaultdict(list)
        self._buf: dict[str, list[str]] = defaultdict(list)
        self._buffer_limit = buffer_limit

    def publish_raw(self, run_id: str, payload: str) -> None:
        with self._lock:
            buf = self._buf[run_id]
            buf.append(payload)
            if len(buf) > self._buffer_limit:
                del buf[: len(buf) - self._buffer_limit]
            targets = list(self._subs.get(run_id, ()))
        for q in targets:
            try:
                q.put_nowait(payload)
            except queue.Full:
                pass

    def subscribe_raw(self, run_id: str, *, heartbeat_sec: float) -> Iterator[str | None]:
        q: queue.Queue[str | None] = queue.Queue(maxsize=256)
        with self._lock:
            for old in self._buf.get(run_id, ()):
                try:
                    q.put_nowait(old)
                except queue.Full:
                    break
            self._subs[run_id].append(q)
        try:
            while True:
                try:
                    yield q.get(timeout=heartbeat_sec)
                except queue.Empty:
                    yield None  # 心跳占位
        finally:
            with self._lock:
                subs = self._subs.get(run_id, [])
                if q in subs:
                    subs.remove(q)
                if not subs:
                    self._subs.pop(run_id, None)

    def subscriber_count(self, run_id: str) -> int:
        with self._lock:
            return len(self._subs.get(run_id, ()))


class RedisRunStream:
    def __init__(self, client: Any) -> None:
        self.client = client

    def _channel(self, run_id: str) -> str:
        return f"{CHANNEL_PREFIX}{run_id}"

    def publish_raw(self, run_id: str, payload: str) -> None:
        self.client.publish(self._channel(run_id), payload)

    def subscribe_raw(self, run_id: str, *, heartbeat_sec: float) -> Iterator[str | None]:
        pubsub = self.client.pubsub(ignore_subscribe_messages=True)
        pubsub.subscribe(self._channel(run_id))
        try:
            while True:
                msg = pubsub.get_message(timeout=heartbeat_sec)
                if msg is None:
                    yield None
                    continue
                if msg.get("type") != "message":
                    continue
                data = msg.get("data")
                if isinstance(data, bytes):
                    data = data.decode()
                yield data
        finally:
            try:
                pubsub.unsubscribe(self._channel(run_id))
                pubsub.close()
            except Exception:  # noqa: BLE001
                pass

    def subscriber_count(self, run_id: str) -> int:
        # 生产可查 PUBSUB NUMSUB；测试很少用
        try:
            reply = self.client.pubsub_numsub(self._channel(run_id))
            if isinstance(reply, list) and len(reply) >= 2:
                return int(reply[1])
            if isinstance(reply, dict):
                return int(next(iter(reply.values()), 0))
        except Exception:  # noqa: BLE001
            return 0
        return 0


def publish(backend: RunStreamBackend, run_id: str, event: str, data: dict) -> None:
    payload = json.dumps({"event": event, "data": data}, ensure_ascii=False, default=str)
    backend.publish_raw(run_id, payload)


def subscribe(
    backend: RunStreamBackend, run_id: str, *, heartbeat_sec: float = 15.0
) -> Iterator[tuple[str, dict] | tuple[str, None]]:
    """产出 (event, data)；心跳为 (\"\", None)。遇到 done/error 后仍由调用方 break。"""
    for raw in backend.subscribe_raw(run_id, heartbeat_sec=heartbeat_sec):
        if raw is None:
            yield ("", None)
            continue
        msg = json.loads(raw)
        event = str(msg.get("event") or "")
        data = msg.get("data") if isinstance(msg.get("data"), dict) else {}
        yield (event, data)
        if event in TERMINAL_EVENTS:
            return
