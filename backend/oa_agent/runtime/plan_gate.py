"""Plan / Execute 闸：是否需要员工确认计划，以及计划 payload 组装。"""

from __future__ import annotations

from typing import Any

from oa_agent.runtime.react.tool_contract import contract_for_spec

AGENT_MODES = frozenset({"auto", "plan_first", "execute"})

# 可逆 / 下载类：不进「确认执行计划」（格式不明时走对话追问）
PLAN_GATE_EXEMPT_TOOL_NAMES = frozenset({
    "builtin.export",
    "builtin.export_bundle",
    "builtin.sheet_query",
})
PLAN_GATE_EXEMPT_BUILTIN_IDS = frozenset({
    "sys.export",
    "sys.export_bundle",
    "sys.sheet_query",
})


def normalize_agent_mode(raw: Any) -> str:
    mode = str(raw or "auto").strip().lower()
    return mode if mode in AGENT_MODES else "auto"


def step_is_side_effect(step: dict, tools: dict) -> bool:
    name = str((step or {}).get("tool") or "")
    pair = tools.get(name) if tools else None
    spec = pair[0] if isinstance(pair, tuple) else pair
    return contract_for_spec(spec).is_side_effect


def step_triggers_plan_confirm(step: dict, tools: dict) -> bool:
    """非豁免的副作用步骤才会触发计划闸。"""
    name = str((step or {}).get("tool") or "").strip()
    if not name:
        return False
    if name in PLAN_GATE_EXEMPT_TOOL_NAMES:
        return False
    pair = tools.get(name) if tools else None
    spec = pair[0] if isinstance(pair, tuple) else pair
    if spec is not None:
        builtin_id = str(getattr(spec, "builtin_id", "") or "")
        if builtin_id in PLAN_GATE_EXEMPT_BUILTIN_IDS:
            return False
    return step_is_side_effect(step, tools)


def needs_plan_confirm(
    *,
    agent_mode: Any,
    steps: list[dict] | None,
    tools: dict | None = None,
    plan_approved: bool = False,
) -> bool:
    if plan_approved:
        return False
    mode = normalize_agent_mode(agent_mode)
    if mode == "execute":
        return False
    steps = [s for s in (steps or []) if isinstance(s, dict) and (s.get("tool") or "").strip()]
    if not steps:
        return False
    tools = tools or {}
    # 仅当存在「非豁免副作用」时才弹计划确认（导出 / sheet_query 等直接执行）
    if not any(step_triggers_plan_confirm(s, tools) for s in steps):
        return False
    # auto / plan_first：有真实写副作用则确认
    return mode in ("auto", "plan_first")


def build_plan_payload(
    *,
    steps: list[dict],
    tools: dict | None = None,
    message: str = "",
) -> dict:
    """员工确认卡用的计划摘要。"""
    tools = tools or {}
    items = []
    risky = False
    for i, step in enumerate(steps or [], start=1):
        if not isinstance(step, dict):
            continue
        name = str(step.get("tool") or "").strip()
        if not name:
            continue
        pair = tools.get(name)
        spec = pair[0] if isinstance(pair, tuple) else pair
        side = contract_for_spec(spec).is_side_effect
        if side:
            risky = True
        label = ""
        if spec is not None:
            label = str(getattr(spec, "summary", "") or "")[:80]
        args = step.get("args") if isinstance(step.get("args"), dict) else {}
        arg_keys = sorted(str(k) for k in list(args.keys())[:12])
        items.append({
            "index": i,
            "tool": name,
            "summary": label,
            "side_effect": side,
            "arg_keys": arg_keys,
        })
    lines = ["请确认是否按以下计划执行："]
    if (message or "").strip():
        lines.append(f"你的问题：{(message or '').strip()[:200]}")
    for it in items:
        risk = "（写/副作用）" if it["side_effect"] else ""
        extra = f"：{it['summary']}" if it["summary"] else ""
        keys = f"，参数 {', '.join(it['arg_keys'])}" if it["arg_keys"] else ""
        lines.append(f"{it['index']}. {it['tool']}{risk}{extra}{keys}")
    if risky:
        lines.append("注意：包含写操作或副作用，确认后才会执行。")
    return {
        "kind": "agent_plan",
        "plan_text": "\n".join(lines),
        "steps": items,
        "risky": risky,
        "message_preview": (message or "").strip()[:200],
    }
