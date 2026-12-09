"""供 builtin / understand 调用的子 Agent 门面。"""

from __future__ import annotations

from typing import Any, Callable

from oa_agent.runtime.subagents.registry import SubAgentRegistry
from oa_agent.runtime.subagents.runner import run_subagent
from oa_agent.runtime.subagents.snapshot import split_page_snapshot


def ensure_registry(ctx: Any) -> SubAgentRegistry:
    reg = getattr(ctx, "subagents", None)
    if isinstance(reg, SubAgentRegistry):
        return reg
    run_id = getattr(getattr(ctx, "recorder", None), "run_id", None) or "run"
    reg = SubAgentRegistry(str(run_id))
    ctx.subagents = reg
    return reg


def make_ask_json(ctx: Any, record: Any) -> Callable[[list], dict]:
    """绑定当前子 Agent：思考增量走 emit_subagent_delta，调用标记写入 call_meta。"""
    from oa_agent.runtime.graphs.oa_assistant import _invoke_decision_json

    def ask_json(messages: list) -> dict:
        def on_think(piece: str) -> None:
            ctx.emit_subagent_delta(
                subagent_id=record.subagent_id,
                type_name=record.type,
                label=record.label or record.type,
                text=piece,
            )

        # 四键由 invoke_json 白名单截断到列宽；这里只填当前 record
        call_meta = {
            "call_kind": "subagent",
            "subagent_label": record.label or record.type,
            "subagent_type": record.type,
            "subagent_id": record.subagent_id,
        }
        return _invoke_decision_json(
            ctx, messages,
            on_delta=None,
            on_reply_emitted=None,
            on_think=on_think,
            node_name="subagent",
            call_meta=call_meta,
        )

    return ask_json


def spawn_and_run(
    ctx: Any,
    *,
    type_name: str,
    goal: str,
    input_material: str = "",
    label: str = "",
) -> dict[str, Any]:
    registry = ensure_registry(ctx)
    record = registry.create(
        type_name=type_name,
        goal=goal,
        input_material=input_material,
        label=label,
    )
    return run_subagent(
        ctx=ctx,
        registry=registry,
        record=record,
        ask_json=make_ask_json(ctx, record),
        parent_tools=ctx.tools() if hasattr(ctx, "tools") else {},
    )


def message_and_run(ctx: Any, *, subagent_id: str, message: str) -> dict[str, Any]:
    registry = ensure_registry(ctx)
    record = registry.get(subagent_id)
    if record is None or record.status == "destroyed":
        raise RuntimeError(f"子 Agent 不可用：{subagent_id}")
    return run_subagent(
        ctx=ctx,
        registry=registry,
        record=record,
        ask_json=make_ask_json(ctx, record),
        parent_tools=ctx.tools() if hasattr(ctx, "tools") else {},
        followup=message,
    )


def destroy_subagent(ctx: Any, *, subagent_id: str) -> dict[str, Any]:
    registry = ensure_registry(ctx)
    pub = registry.destroy(subagent_id)
    rec = getattr(ctx, "recorder", None)
    if rec is not None:
        try:
            rec.event(
                "subagent_progress",
                node_name="subagent",
                status="destroyed",
                metadata={
                    "kind": "subagent",
                    "subagent_id": subagent_id,
                    "label": f"子 Agent 已销毁：{subagent_id}",
                },
            )
        except Exception:  # noqa: BLE001
            pass
    return {"ok": True, "text": f"已销毁子 Agent {subagent_id}", **pub}


def maybe_auto_spawn_page(ctx: Any, message: str) -> str | None:
    """有页面快照且尚无 page 子 Agent 时自动 spawn；返回注入主 Agent 的摘要文本。"""
    employee, snapshot = split_page_snapshot(message or "")
    if not snapshot:
        return None
    registry = ensure_registry(ctx)
    existing = registry.find_by_type("page")
    if existing is not None:
        # 已有 page 实例：把本轮问题作为 followup
        out = message_and_run(
            ctx,
            subagent_id=existing.subagent_id,
            message=f"员工本轮问题：{employee or '（无文字，请概括页面）'}",
        )
        return str(out.get("text") or "")
    goal = (
        "理解员工当前 OA 页面完整内容，提炼与员工问题相关的事实与表格/表单要点；"
        "完整保留关键行列信息，不要丢列；输出供主 Agent 继续决策的结论。"
    )
    material = f"员工问题：{employee or '（未提问，请概括页面）'}\n\n【页面快照】\n{snapshot}"
    out = spawn_and_run(
        ctx,
        type_name="page",
        goal=goal,
        input_material=material,
        label="页面理解",
    )
    return str(out.get("text") or "")
