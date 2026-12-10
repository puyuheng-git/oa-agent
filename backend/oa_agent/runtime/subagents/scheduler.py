"""子任务 fan-out 调度：依赖 DAG、并行上限、全局槽、超时与协作取消。"""

from __future__ import annotations

import threading
import time
import uuid
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from typing import Callable

# 与 Material 侧共享的进程内并发槽（惰性单例）
_GLOBAL_SLOT: GlobalSlot | None = None
_DEFAULT_GLOBAL_LIMIT = 4


def reset_global_slot(limit: int = _DEFAULT_GLOBAL_LIMIT) -> None:
    """测试或重配时重置全局槽（生产路径一般不调）。"""
    global _GLOBAL_SLOT
    _GLOBAL_SLOT = GlobalSlot(limit)


def global_slot_limit_from_config(cfg: dict | None) -> int:
    """全局并发槽上限：取材料 DAG 与子任务 fan-out 并行配置的较大值（默认各 2 → 2）。"""
    data = cfg if isinstance(cfg, dict) else {}
    mat = int(data.get("material_max_parallel") or 2)
    task = int(data.get("task_max_parallel") or 2)
    return max(1, mat, task)


def get_global_slot(limit: int = _DEFAULT_GLOBAL_LIMIT) -> GlobalSlot:
    global _GLOBAL_SLOT
    lim = max(1, int(limit))
    if _GLOBAL_SLOT is None:
        _GLOBAL_SLOT = GlobalSlot(lim)
    elif lim > getattr(_GLOBAL_SLOT, "limit", 0):
        _GLOBAL_SLOT = GlobalSlot(lim)
    return _GLOBAL_SLOT


class GlobalSlot:
    """跨调度器/Material 共享的 threading.Semaphore 包装。"""

    def __init__(self, limit: int) -> None:
        lim = max(1, int(limit))
        self.limit = lim
        self._sem = threading.Semaphore(lim)

    def acquire(self, blocking: bool = True, timeout: float | None = None) -> bool:
        if timeout is None:
            return self._sem.acquire(blocking=blocking)
        return self._sem.acquire(blocking=blocking, timeout=timeout)

    def release(self) -> None:
        self._sem.release()


@dataclass
class TaskSpec:
    task_key: str
    type: str
    goal: str
    input: str = ""
    label: str = ""
    depends_on: list[str] = field(default_factory=list)
    timeout_ms: int | None = None
    priority: int = 0
    cancel_event: threading.Event | None = None


def _default_run_task(spec: TaskSpec) -> dict:
    return {"task_key": spec.task_key, "status": "done", "result": {}}


def _detect_cycle(keys: set[str], specs_by_key: dict[str, TaskSpec]) -> None:
    """Kahn 拓扑：无法排出全部节点则存在环。"""
    indeg: dict[str, int] = {k: 0 for k in keys}
    adj: dict[str, list[str]] = {k: [] for k in keys}
    for key, spec in specs_by_key.items():
        for dep in spec.depends_on:
            if dep not in keys:
                raise ValueError(f"未知依赖 task_key：{dep}")
            adj[dep].append(key)
            indeg[key] += 1
    q = deque([k for k, d in indeg.items() if d == 0])
    seen = 0
    while q:
        node = q.popleft()
        seen += 1
        for nxt in adj[node]:
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                q.append(nxt)
    if seen != len(keys):
        raise ValueError("depends_on 形成环，无法调度")


@dataclass
class _BatchState:
    specs: list[TaskSpec]
    specs_by_key: dict[str, TaskSpec]
    results: dict[str, dict]
    failed_keys: set[str]


class FanoutScheduler:
    def __init__(
        self,
        *,
        max_parallel: int = 2,
        default_timeout_ms: int = 120_000,
        run_task: Callable[[TaskSpec], dict] | None = None,
        global_slot: GlobalSlot | None = None,
    ) -> None:
        self._max_parallel = max(1, int(max_parallel))
        self._default_timeout_ms = int(default_timeout_ms)
        self._run_task = run_task or _default_run_task
        self._global_slot = global_slot or get_global_slot()
        self._batches: dict[str, _BatchState] = {}
        self._lock = threading.Lock()

    def submit(self, specs: list[TaskSpec]) -> str:
        if not specs:
            raise ValueError("任务列表不能为空")
        keys: set[str] = set()
        specs_by_key: dict[str, TaskSpec] = {}
        for spec in specs:
            k = (spec.task_key or "").strip()
            if not k:
                raise ValueError("task_key 不能为空")
            if k in keys:
                raise ValueError(f"重复 task_key：{k}")
            keys.add(k)
            specs_by_key[k] = spec
        _detect_cycle(keys, specs_by_key)
        batch_id = f"batch_{uuid.uuid4().hex[:12]}"
        state = _BatchState(
            specs=list(specs),
            specs_by_key=specs_by_key,
            results={},
            failed_keys=set(),
        )
        with self._lock:
            self._batches[batch_id] = state
        return batch_id

    def await_batch(
        self,
        batch_id: str,
        *,
        should_cancel: Callable[[], bool] | None = None,
    ) -> list[dict]:
        with self._lock:
            state = self._batches.get(batch_id)
        if state is None:
            raise KeyError(f"未知 batch_id：{batch_id}")

        completed: set[str] = set()
        skipped: set[str] = set()
        in_flight: dict[str, Future] = {}
        cancel_requested = False

        def _mark_cancelled(key: str) -> None:
            skipped.add(key)
            state.failed_keys.add(key)
            if key not in state.results:
                state.results[key] = {"task_key": key, "status": "cancelled"}

        def _flush_cancelled_pending() -> None:
            """取消后：在飞任务记 cancelled，未启动任务不再调度。"""
            nonlocal cancel_requested
            cancel_requested = True
            for _key, fut in list(in_flight.items()):
                fut.cancel()
            for key in list(in_flight.keys()):
                _mark_cancelled(key)
            in_flight.clear()
            for spec in state.specs:
                k = spec.task_key
                if k not in state.results:
                    _mark_cancelled(k)

        def deps_satisfied(spec: TaskSpec) -> bool:
            return all(d in completed or d in skipped for d in spec.depends_on)

        def dep_failed(spec: TaskSpec) -> bool:
            return any(d in state.failed_keys or d in skipped for d in spec.depends_on)

        def ready_specs() -> list[TaskSpec]:
            ready: list[TaskSpec] = []
            for spec in state.specs:
                key = spec.task_key
                if key in state.results or key in completed or key in skipped or key in in_flight:
                    continue
                if not deps_satisfied(spec):
                    continue
                if dep_failed(spec):
                    skipped.add(key)
                    state.results[key] = {
                        "task_key": key,
                        "status": "skipped",
                        "reason": "dependency_failed",
                    }
                    continue
                ready.append(spec)
            ready.sort(key=lambda s: (-s.priority, s.task_key))
            return ready

        def _run_one(spec: TaskSpec) -> dict:
            if cancel_requested:
                return {"task_key": spec.task_key, "status": "cancelled"}
            if should_cancel and should_cancel():
                return {"task_key": spec.task_key, "status": "cancelled"}
            slot = self._global_slot
            slot.acquire()
            try:
                if cancel_requested or (should_cancel and should_cancel()):
                    return {"task_key": spec.task_key, "status": "cancelled"}
                timeout_ms = spec.timeout_ms
                if timeout_ms is None:
                    timeout_ms = self._default_timeout_ms
                timeout_sec = max(0.001, timeout_ms / 1000.0)
                out: dict | None = None
                err: BaseException | None = None
                task_cancel = threading.Event()
                spec.cancel_event = task_cancel

                def worker() -> None:
                    nonlocal out, err
                    if cancel_requested or (should_cancel and should_cancel()):
                        return
                    if task_cancel.is_set():
                        return
                    try:
                        out = self._run_task(spec)
                    except BaseException as e:  # noqa: BLE001
                        err = e

                t = threading.Thread(target=worker, daemon=True)
                t.start()
                deadline = time.monotonic() + timeout_sec
                while t.is_alive():
                    if cancel_requested or (should_cancel and should_cancel()):
                        task_cancel.set()
                        return {"task_key": spec.task_key, "status": "cancelled"}
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    slice_sec = min(0.05, remaining)
                    t.join(timeout=slice_sec)
                if t.is_alive():
                    # 超时：通知 worker 协作退出（daemon 线程可能仍在跑，但 run_task 可早停）
                    task_cancel.set()
                    return {"task_key": spec.task_key, "status": "timeout"}
                if err is not None:
                    return {
                        "task_key": spec.task_key,
                        "status": "failed",
                        "error": str(err),
                    }
                merged = dict(out or {})
                merged.setdefault("task_key", spec.task_key)
                merged.setdefault("status", "done")
                return merged
            finally:
                slot.release()

        with ThreadPoolExecutor(max_workers=self._max_parallel) as pool:
            while True:
                if should_cancel and should_cancel():
                    _flush_cancelled_pending()
                    break
                if cancel_requested:
                    break

                for spec in ready_specs():
                    if cancel_requested:
                        break
                    if len(in_flight) >= self._max_parallel:
                        break
                    key = spec.task_key
                    in_flight[key] = pool.submit(_run_one, spec)

                if not in_flight:
                    # 补扫 skipped（依赖失败）
                    before = len(skipped)
                    ready_specs()
                    if cancel_requested and len(skipped) == before:
                        _flush_cancelled_pending()
                    if not in_flight and len(state.results) >= len(state.specs):
                        break
                    if not in_flight and len(completed) + len(skipped) >= len(
                        state.specs
                    ):
                        break
                    if not in_flight:
                        break

                if not in_flight:
                    continue

                done_set, _ = wait(in_flight.values(), timeout=0.05, return_when="FIRST_COMPLETED")
                for key, fut in list(in_flight.items()):
                    if fut not in done_set and not fut.done():
                        continue
                    del in_flight[key]
                    try:
                        res = fut.result()
                    except Exception as e:  # noqa: BLE001
                        res = {"task_key": key, "status": "failed", "error": str(e)}
                    status = str(res.get("status") or "failed")
                    state.results[key] = res
                    if status in ("timeout", "failed", "cancelled"):
                        state.failed_keys.add(key)
                    else:
                        completed.add(key)

        if cancel_requested:
            _flush_cancelled_pending()

        order = [s.task_key for s in state.specs]
        return [state.results[k] for k in order if k in state.results]