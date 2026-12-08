"""Run 内主/子 Agent：创建、恢复（保上下文）、销毁。

契约见 docs/superpowers/specs/2026-12-08-subagent-runtime-contract.md。
"""

from oa_agent.runtime.subagents.registry import (
    MAX_PARALLEL,
    SubAgentRecord,
    SubAgentRegistry,
)
from oa_agent.runtime.subagents.snapshot import (
    PAGE_SNAPSHOT_END,
    PAGE_SNAPSHOT_START,
    employee_text_without_snapshot,
    split_page_snapshot,
)
from oa_agent.runtime.subagents.runner import run_subagent

__all__ = [
    "MAX_PARALLEL",
    "PAGE_SNAPSHOT_END",
    "PAGE_SNAPSHOT_START",
    "SubAgentRecord",
    "SubAgentRegistry",
    "employee_text_without_snapshot",
    "run_subagent",
    "split_page_snapshot",
]
