from __future__ import annotations

import json
import logging
from typing import Any, Protocol

log = logging.getLogger(__name__)


class KvLike(Protocol):
    def get(self, key: str) -> str | None: ...

    def set(self, key: str, value: str, ttl: int) -> None: ...


def progress_key(run_id: str) -> str:
    return f"run:progress:{run_id}"


def save_progress(kv: KvLike, run_id: str, snap: dict, ttl_seconds: int) -> None:
    try:
        kv.set(
            progress_key(run_id),
            json.dumps(snap, ensure_ascii=False, default=str),
            max(60, int(ttl_seconds)),
        )
    except Exception:  # noqa: BLE001
        log.exception("保存 run progress 失败 run_id=%s", run_id)


def load_progress(kv: KvLike, run_id: str) -> dict | None:
    try:
        raw = kv.get(progress_key(run_id))
        return json.loads(raw) if raw else None
    except Exception:  # noqa: BLE001
        log.exception("读取 run progress 失败 run_id=%s", run_id)
        return None