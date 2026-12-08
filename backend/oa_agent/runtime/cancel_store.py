"""跨实例共享的 run 取消标记（Redis / Memory KV）。"""

from __future__ import annotations

from typing import Protocol

DEFAULT_CANCEL_TTL = 3600  # 覆盖单次 run 超时并留余量


class _KV(Protocol):
    def get(self, key: str) -> str | None: ...
    def set(self, key: str, value: str, ttl: int) -> None: ...
    def delete(self, key: str) -> None: ...


def cancel_key(run_id: str) -> str:
    return f"run:cancel:{run_id}"


def request_cancel(kv: _KV, run_id: str, ttl: int = DEFAULT_CANCEL_TTL) -> None:
    kv.set(cancel_key(run_id), "1", ttl)


def is_cancel_requested(kv: _KV, run_id: str) -> bool:
    return kv.get(cancel_key(run_id)) is not None


def clear_cancel(kv: _KV, run_id: str) -> None:
    kv.delete(cancel_key(run_id))
