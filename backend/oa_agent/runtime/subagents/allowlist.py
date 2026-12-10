"""子 Agent 工具白名单：窄于主 Agent；禁止嵌套 subagent_*；专精类型只读。"""

from __future__ import annotations

from typing import Iterable

from oa_agent.runtime.subagents.types import (
    ALLOWED_TYPES,
    GENERAL_READ_BUILTINS,
    PAGE_EXTRA_ALLOW,
    resolve_type_spec,
)

# 子 Agent 不得再开子 Agent
SUBAGENT_BUILTIN_IDS = frozenset({
    "sys.subagent_spawn",
    "sys.subagent_spawn_batch",
    "sys.subagent_await",
    "sys.subagent_message",
    "sys.subagent_destroy",
})

SUBAGENT_TOOL_NAMES = frozenset({
    "builtin.subagent_spawn",
    "builtin.subagent_spawn_batch",
    "builtin.subagent_await",
    "builtin.subagent_message",
    "builtin.subagent_destroy",
})

# 明确禁止交给子 Agent 的写/危险能力
BLOCKED_FOR_SUBAGENT = frozenset({
    "builtin.export",
    "builtin.export_bundle",
    "builtin.skill_exec",
    "builtin.script",
    "builtin.skill_create",
    "builtin.skill_update",
    "builtin.fs_write",
    "builtin.http",
    "builtin.cron",
}) | SUBAGENT_TOOL_NAMES


def is_write_effect(spec) -> bool:
    """是否按契约视为写/不可逆（子 Agent general 也拒绝）。"""
    from oa_agent.runtime.react.tool_contract import contract_for_spec

    return contract_for_spec(spec).is_side_effect


def filter_tools_for_subagent(
    type_name: str,
    parent_tools: dict,
    *,
    overrides: dict | None = None,
) -> dict:
    """从主 Agent 候选工具中筛出子 Agent 可用集。

    parent_tools: name -> (ToolSpec, SkillState|None)，与 RunContext.tools() 同形。
    """
    try:
        spec_t = resolve_type_spec(type_name, overrides)
    except ValueError:
        spec_t = resolve_type_spec("general", overrides)
    out: dict = {}
    for name, pair in (parent_tools or {}).items():
        spec = pair[0] if isinstance(pair, tuple) else pair
        if name in BLOCKED_FOR_SUBAGENT:
            continue
        builtin_id = str(getattr(spec, "builtin_id", "") or "")
        if builtin_id in SUBAGENT_BUILTIN_IDS:
            continue
        if is_write_effect(spec):
            continue
        if name.startswith("builtin."):
            if name not in spec_t.builtin_allow:
                continue
        elif not spec_t.allow_non_builtin_read:
            continue
        out[name] = pair
    return out


def describe_allowlist(type_name: str, names: Iterable[str]) -> str:
    items = sorted(names)
    if not items:
        return f"类型 {type_name}：当前无可用只读工具，只能基于给定材料作答或 need_parent。"
    preview = "、".join(items[:12])
    more = f" 等 {len(items)} 个" if len(items) > 12 else ""
    return f"类型 {type_name} 可用只读工具：{preview}{more}。写操作请 status=need_parent 交回主 Agent。"


__all__ = [
    "ALLOWED_TYPES",
    "BLOCKED_FOR_SUBAGENT",
    "GENERAL_READ_BUILTINS",
    "PAGE_EXTRA_ALLOW",
    "SUBAGENT_BUILTIN_IDS",
    "SUBAGENT_TOOL_NAMES",
    "describe_allowlist",
    "filter_tools_for_subagent",
    "is_write_effect",
]
