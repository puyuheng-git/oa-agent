"""子 Agent 工具白名单：窄于主 Agent；禁止嵌套 subagent_*；general 仅只读。"""

from __future__ import annotations

from typing import Iterable

# 子 Agent 不得再开子 Agent
SUBAGENT_BUILTIN_IDS = frozenset({
    "sys.subagent_spawn",
    "sys.subagent_message",
    "sys.subagent_destroy",
})

SUBAGENT_TOOL_NAMES = frozenset({
    "builtin.subagent_spawn",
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
    "builtin.web_search",
    "builtin.cron",
}) | SUBAGENT_TOOL_NAMES

# page：以材料为主，允许极窄只读补数
PAGE_EXTRA_ALLOW = frozenset({
    "builtin.time",
    "builtin.calc",
    "builtin.sheet_profile",
    "builtin.sheet_query",
    "builtin.skill",
    "builtin.skill_read",
    "builtin.memory",
})

# general：主侧可见工具中的只读子集（再减去 BLOCKED）
GENERAL_READ_BUILTINS = frozenset({
    "builtin.time",
    "builtin.calc",
    "builtin.sheet_profile",
    "builtin.sheet_query",
    "builtin.skill",
    "builtin.skill_read",
    "builtin.memory",
    "builtin.fs_read",
})


def is_write_effect(spec) -> bool:
    """是否按契约视为写/不可逆（子 Agent general 也拒绝）。"""
    from oa_agent.runtime.react.tool_contract import contract_for_spec

    return contract_for_spec(spec).is_side_effect


def filter_tools_for_subagent(
    type_name: str,
    parent_tools: dict,
) -> dict:
    """从主 Agent 候选工具中筛出子 Agent 可用集。

    parent_tools: name -> (ToolSpec, SkillState|None)，与 RunContext.tools() 同形。
    """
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
        if type_name == "page":
            if name.startswith("builtin.") and name not in PAGE_EXTRA_ALLOW:
                continue
            # 非 builtin 的业务只读 Tool 也允许（合同已滤写）
        elif type_name == "general":
            if name.startswith("builtin.") and name not in GENERAL_READ_BUILTINS:
                continue
        else:
            # 未知类型：仅内置只读白名单
            if name not in GENERAL_READ_BUILTINS:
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
