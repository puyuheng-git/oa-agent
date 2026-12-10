"""FanoutScheduler：并行、依赖、环检测、超时（不调真实模型）。"""

from __future__ import annotations

import threading
import time

import pytest

from oa_agent.runtime.subagents.scheduler import FanoutScheduler, TaskSpec, reset_global_slot


def test_independent_tasks_overlap_in_time():
    """两路无依赖任务应在 max_parallel≥2 时时间重叠。"""
    reset_global_slot()
    active = 0
    peak = 0
    lock = threading.Lock()
    overlapped = threading.Event()

    def run_task(_spec: TaskSpec) -> dict:
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
            if active >= 2:
                overlapped.set()
        time.sleep(0.15)
        with lock:
            active -= 1
        return {"status": "done"}

    sched = FanoutScheduler(max_parallel=2, run_task=run_task)
    batch_id = sched.submit(
        [
            TaskSpec(task_key="t1", type="general", goal="a"),
            TaskSpec(task_key="t2", type="explore", goal="b"),
        ]
    )
    results = sched.await_batch(batch_id)
    assert overlapped.is_set(), "两任务应同时进入 run_task"
    assert peak >= 2
    keys = {r["task_key"] for r in results}
    assert keys == {"t1", "t2"}
    assert all(r["status"] == "done" for r in results)


def test_cycle_in_depends_on_raises():
    reset_global_slot()
    sched = FanoutScheduler()
    with pytest.raises(ValueError, match="cycle|环|依赖"):
        sched.submit(
            [
                TaskSpec(task_key="a", type="general", goal="a", depends_on=["b"]),
                TaskSpec(task_key="b", type="general", goal="b", depends_on=["a"]),
            ]
        )


def test_timeout_marks_failed():
    reset_global_slot()

    def run_task(_spec: TaskSpec) -> dict:
        time.sleep(0.5)
        return {"status": "done"}

    sched = FanoutScheduler(max_parallel=1, default_timeout_ms=80, run_task=run_task)
    batch_id = sched.submit(
        [TaskSpec(task_key="slow", type="general", goal="wait", timeout_ms=80)]
    )
    results = sched.await_batch(batch_id)
    assert len(results) == 1
    assert results[0]["task_key"] == "slow"
    assert results[0]["status"] in ("timeout", "failed")


def test_cancel_mid_batch_marks_remaining_and_bounds_run_task():
    """主循环协作取消：未完成任务 cancelled，取消后不再调度 run_task。"""
    reset_global_slot()
    cancel_flip = threading.Event()
    first_started = threading.Event()
    run_keys: list[str] = []

    def should_cancel() -> bool:
        return cancel_flip.is_set()

    def run_task(spec: TaskSpec) -> dict:
        run_keys.append(spec.task_key)
        if spec.task_key == "t1":
            first_started.set()
        time.sleep(0.25)
        return {"status": "done"}

    sched = FanoutScheduler(max_parallel=1, run_task=run_task)
    batch_id = sched.submit(
        [
            TaskSpec(task_key="t1", type="general", goal="a"),
            TaskSpec(task_key="t2", type="general", goal="b"),
            TaskSpec(task_key="t3", type="general", goal="c"),
        ]
    )

    def await_batch() -> list[dict]:
        return sched.await_batch(batch_id, should_cancel=should_cancel)

    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(await_batch)
        assert first_started.wait(timeout=2.0), "t1 应已启动"
        cancel_flip.set()
        results = fut.result(timeout=5.0)

    assert len(results) == 3
    by_key = {r["task_key"]: r["status"] for r in results}
    assert by_key["t2"] == "cancelled"
    assert by_key["t3"] == "cancelled"
    assert by_key["t1"] in ("done", "cancelled")
    assert len(run_keys) <= 1, f"取消后不应再调度后续任务，实际 run_task={run_keys}"