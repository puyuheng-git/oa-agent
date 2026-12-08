"""企微 Bot 长连接互斥：每 bot_id 一把 Redis/Memory 锁，支持主备抢占。"""

from __future__ import annotations

from typing import Protocol

LOCK_PREFIX = "wecom:lock:"


class _KV(Protocol):
    def get(self, key: str) -> str | None: ...
    def set(self, key: str, value: str, ttl: int) -> None: ...
    def set_nx(self, key: str, value: str, ttl: int) -> bool: ...
    def delete(self, key: str) -> None: ...


def lock_key(bot_id: str) -> str:
    return f"{LOCK_PREFIX}{bot_id}"


def try_acquire_bot_lock(kv: _KV, bot_id: str, owner: str, ttl: int) -> bool:
    """抢锁成功返回 True；已是本人持有则续约并返回 True。"""
    key = lock_key(bot_id)
    current = kv.get(key)
    if current == owner:
        kv.set(key, owner, ttl)
        return True
    return kv.set_nx(key, owner, ttl)


def renew_bot_lock(kv: _KV, bot_id: str, owner: str, ttl: int) -> bool:
    key = lock_key(bot_id)
    if kv.get(key) != owner:
        return False
    kv.set(key, owner, ttl)
    return True


def release_bot_lock(kv: _KV, bot_id: str, owner: str) -> None:
    key = lock_key(bot_id)
    if kv.get(key) == owner:
        kv.delete(key)
