"""为 AppRuntime 装配 Run 队列与事件流（Memory 或 Redis）。"""

from __future__ import annotations

import logging
from typing import Any

from oa_agent.kv import RedisKV
from oa_agent.runtime.run_queue import MemoryRunQueue, RedisRunQueue, RunQueueBackend
from oa_agent.runtime.run_stream import MemoryRunStream, RedisRunStream, RunStreamBackend

log = logging.getLogger(__name__)


def build_queue_and_stream(kv_holder: Any) -> tuple[RunQueueBackend, RunStreamBackend]:
    current = getattr(kv_holder, "current", kv_holder)
    if isinstance(current, RedisKV):
        client = current.client
        log.info("Run 队列/事件流使用 Redis")
        return RedisRunQueue(client), RedisRunStream(client)
    log.info("Run 队列/事件流使用 Memory（单进程/未配置 Redis）")
    return MemoryRunQueue(), MemoryRunStream()
