# backend/oa_agent/runtime/material/orchestrator.py
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from oa_agent.runtime.material.page_tiers import (
    PageL1Failed,
    extract_page_l0,
    run_page_l1,
    should_escalate_to_l2,
)
from oa_agent.runtime.material.view import (
    MaterialEntry,
    ReadyContextView,
    get_cached_page_material,
    new_material_id,
    store_page_material,
    view_from_message,
)
from oa_agent.runtime.subagents.scheduler import FanoutScheduler, TaskSpec
from oa_agent.runtime.subagents.snapshot import split_page_snapshot


@dataclass
class _MaterialDagState:
    """单次 prepare 的 DAG 工作区，挂在 ctx._material_dag 上供调度回调读写。"""

    employee: str
    snapshot: str
    view: ReadyContextView
    l0_entry: MaterialEntry | None = None
    page_entry: MaterialEntry | None = None
    attachments: list[MaterialEntry] = field(default_factory=list)
    want_l2: bool = False


def _material_cancelled(ctx: Any, spec: TaskSpec | None = None) -> bool:
    """运行取消或单节点超时/取消事件。"""
    chk = getattr(ctx, "should_cancel", None)
    if callable(chk) and chk():
        return True
    mat = getattr(ctx, "material_should_cancel", None)
    if callable(mat) and mat():
        return True
    ev = getattr(spec, "cancel_event", None) if spec is not None else None
    return bool(ev is not None and ev.is_set())


def prepare_materials(ctx: Any, message: str) -> ReadyContextView:
    """strip_snapshot →（attach ∥ page 链）→ assemble_view；支持超时降级与快照幂等。"""
    cfg = getattr(ctx, "config", None) or {}
    # 与 engine 的 run 取消共用同一 callable，供 DAG await 协作退出
    run_cancel = getattr(ctx, "should_cancel", None)
    if callable(run_cancel):
        ctx.material_should_cancel = run_cancel
    _emit(ctx, "strip_snapshot", "running")
    view = view_from_message(message or "")
    employee, snapshot = split_page_snapshot(message or "")
    view.employee = employee or view.employee
    _emit(ctx, "strip_snapshot", "done")
    if cfg.get("page_tier_enabled", True) is False:
        ctx.ready_view = view
        return view
    if not snapshot:
        ctx.ready_view = view
        return view
    cached = get_cached_page_material(ctx, snapshot)
    if cached is not None:
        view.page = cached
        _attach_list_from_ctx(ctx, view)
        ctx.ready_view = view
        return view
    row_th = int(cfg.get("page_escalate_row_threshold") or 80)
    want_l2 = bool(cfg.get("page_auto_l2")) and should_escalate_to_l2(
        snapshot,
        employee,
        row_threshold=row_th,
    )
    state = _MaterialDagState(
        employee=employee or "",
        snapshot=snapshot,
        view=view,
        want_l2=want_l2 and not getattr(ctx, "_page_l2_done", False),
    )
    ctx._material_dag = state
    timeout_ms = int(cfg.get("material_node_timeout_ms") or 60_000)
    max_parallel = int(cfg.get("material_max_parallel") or 2)
    _run_material_dag(ctx, cfg, timeout_ms=timeout_ms, max_parallel=max_parallel)
    if state.page_entry is not None:
        view.page = store_page_material(ctx, snapshot, state.page_entry)
    _attach_list_from_ctx(ctx, view)
    state.view = view
    ctx.ready_view = view
    del ctx._material_dag
    return view


def _attach_list_from_ctx(ctx: Any, view: ReadyContextView) -> None:
    reg = getattr(ctx, "material_attachments", None)
    if isinstance(reg, dict) and reg:
        view.attachments = list(reg.values())


def _run_material_dag(
    ctx: Any,
    cfg: dict,
    *,
    timeout_ms: int,
    max_parallel: int,
) -> None:
    specs = _build_dag_specs(ctx)
    if not specs:
        _assemble_view_node(ctx)
        return

    def run_task(spec: TaskSpec) -> dict:
        if _material_cancelled(ctx, spec):
            return {"task_key": spec.task_key, "status": "cancelled"}
        handler = _NODE_HANDLERS.get(spec.type)
        if handler is None:
            return {"task_key": spec.task_key, "status": "failed", "error": "unknown node"}
        try:
            handler(ctx, cfg, spec)
            if _material_cancelled(ctx, spec):
                return {"task_key": spec.task_key, "status": "cancelled"}
            return {"task_key": spec.task_key, "status": "done"}
        except Exception as exc:  # noqa: BLE001
            return {"task_key": spec.task_key, "status": "failed", "error": str(exc)}

    from oa_agent.runtime.subagents.scheduler import (
        get_global_slot,
        global_slot_limit_from_config,
    )

    slot_lim = global_slot_limit_from_config(cfg)
    sched = FanoutScheduler(
        max_parallel=max(1, max_parallel),
        default_timeout_ms=timeout_ms,
        run_task=run_task,
        global_slot=get_global_slot(slot_lim),
    )
    batch_id = sched.submit(specs)
    should_cancel = getattr(ctx, "material_should_cancel", None)
    if not callable(should_cancel):
        should_cancel = getattr(ctx, "should_cancel", None)
    results = sched.await_batch(
        batch_id,
        should_cancel=should_cancel if callable(should_cancel) else None,
    )
    _apply_dag_timeouts(ctx, cfg, results)
    _assemble_view_node(ctx)


def _build_dag_specs(ctx: Any) -> list[TaskSpec]:
    state: _MaterialDagState = ctx._material_dag
    timeout_key = "material_node_timeout_ms"
    tmo = int((getattr(ctx, "config", None) or {}).get(timeout_key) or 60_000)
    specs = [
        TaskSpec(task_key="attach_summarize", type="attach_summarize", goal="", timeout_ms=tmo),
        TaskSpec(task_key="page_l0", type="page_l0", goal="", timeout_ms=tmo),
        TaskSpec(
            task_key="page_l1",
            type="page_l1",
            goal="",
            depends_on=["page_l0"],
            timeout_ms=tmo,
        ),
    ]
    if state.want_l2:
        specs.append(
            TaskSpec(
                task_key="page_l2",
                type="page_l2",
                goal="",
                depends_on=["page_l1"],
                timeout_ms=tmo,
            )
        )
    return specs


def _apply_dag_timeouts(ctx: Any, cfg: dict, results: list[dict]) -> None:
    by_key = {str(r.get("task_key")): r for r in results}
    state: _MaterialDagState = ctx._material_dag
    if by_key.get("page_l1", {}).get("status") == "timeout":
        if state.l0_entry is not None:
            state.page_entry = state.l0_entry
        _emit(ctx, "page_l1", "degraded")
    if by_key.get("page_l2", {}).get("status") == "timeout" and state.page_entry is not None:
        _emit(ctx, "page_l2", "degraded")


def _node_strip_snapshot_done(_ctx: Any, _cfg: dict, _spec: TaskSpec | None = None) -> None:
    pass


def _node_attach_summarize(ctx: Any, _cfg: dict, _spec: TaskSpec | None = None) -> None:
    state: _MaterialDagState = ctx._material_dag
    _emit(ctx, "attach_summarize", "running")
    reg = getattr(ctx, "material_attachments", None)
    if isinstance(reg, dict):
        state.attachments = list(reg.values())
    _emit(ctx, "attach_summarize", "done")


def _node_page_l0(ctx: Any, cfg: dict, _spec: TaskSpec | None = None) -> None:
    state: _MaterialDagState = ctx._material_dag
    _emit(ctx, "page_l0", "running")
    max_chars = int(cfg.get("page_l0_max_chars") or 4000)
    entry = extract_page_l0(state.snapshot, max_chars=max_chars)
    state.l0_entry = entry
    state.page_entry = entry
    _emit(ctx, "page_l0", "done")


def _node_page_l1(ctx: Any, cfg: dict, spec: TaskSpec | None = None) -> None:
    state: _MaterialDagState = ctx._material_dag
    if state.l0_entry is None:
        _node_page_l0(ctx, cfg, spec)
    if _material_cancelled(ctx, spec):
        return
    _emit(ctx, "page_l1", "running")
    max_l1_tokens = int(cfg.get("page_l1_max_output_tokens") or 800)
    try:
        entry = run_page_l1(
            ctx,
            state.employee,
            state.snapshot,
            max_output_tokens=max_l1_tokens,
            cancel_check=lambda: _material_cancelled(ctx, spec),
        )
        state.page_entry = entry
        _emit(ctx, "page_l1", "done")
    except PageL1Failed:
        state.page_entry = state.l0_entry
        _emit(ctx, "page_l1", "degraded")


def _node_page_l2(ctx: Any, _cfg: dict, spec: TaskSpec | None = None) -> None:
    state: _MaterialDagState = ctx._material_dag
    from oa_agent.runtime.subagents.api import spawn_and_run

    if _material_cancelled(ctx, spec):
        return
    _emit(ctx, "page_l2", "running")
    inp = f"员工问题：{state.employee or '（无）'}\n\n【页面快照】\n{state.snapshot}"
    out = spawn_and_run(
        ctx,
        type_name="page",
        goal="理解页面并提炼与员工问题相关的事实",
        input_material=inp,
        label="页面理解",
    )
    text = str((out or {}).get("text") or "").strip()
    digest = text[:8000] if text else (state.page_entry.digest if state.page_entry else "")
    state.page_entry = MaterialEntry(
        material_id=new_material_id(),
        kind="page_l2",
        digest=digest,
    )
    ctx._page_l2_done = True
    _emit(ctx, "page_l2", "done")


def _assemble_view_node(ctx: Any) -> None:
    _emit(ctx, "assemble_view", "running")
    state: _MaterialDagState = ctx._material_dag
    state.view.attachments = state.attachments
    _emit(ctx, "assemble_view", "done")


_NODE_HANDLERS: dict[str, Callable[..., None]] = {
    "attach_summarize": _node_attach_summarize,
    "page_l0": _node_page_l0,
    "page_l1": _node_page_l1,
    "page_l2": _node_page_l2,
}


def _emit(ctx: Any, node: str, status: str) -> None:
    rec = getattr(ctx, "recorder", None)
    if rec is None:
        return
    try:
        rec.event(
            "material_progress",
            node_name="material",
            status=status,
            metadata={"kind": "material", "node": node, "status": status},
        )
    except Exception:
        pass