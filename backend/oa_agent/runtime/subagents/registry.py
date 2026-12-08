"""Run 作用域子 Agent 注册表：create / resume / destroy；并行上限 2；禁止嵌套。"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any

from oa_agent.runtime.subagents.types import ALLOWED_TYPES

MAX_PARALLEL = 2


@dataclass
class SubAgentRecord:
    subagent_id: str
    type: str
    goal: str
    label: str = ""
    status: str = "idle"  # idle | running | destroyed
    input_material: str = ""
    transcript: list[dict[str, str]] = field(default_factory=list)
    last_result: str = ""
    created_at: float = field(default_factory=time.time)
    last_active_at: float = field(default_factory=time.time)

    def append_turn(self, role: str, content: str) -> None:
        self.transcript.append({"role": role, "content": content})
        self.last_active_at = time.time()

    def to_public(self) -> dict[str, Any]:
        return {
            "subagent_id": self.subagent_id,
            "type": self.type,
            "goal": self.goal,
            "label": self.label or self.type,
            "status": self.status,
            "turn_count": len(self.transcript),
            "last_result_preview": (self.last_result or "")[:240],
        }


class SubAgentRegistry:
    """绑定单次 run；线程安全。"""

    def __init__(self, run_id: str):
        self.run_id = run_id
        self._lock = threading.RLock()
        self._agents: dict[str, SubAgentRecord] = {}
        self._seq = 0

    def _next_id(self) -> str:
        self._seq += 1
        return f"sa_{self.run_id}_{self._seq}"

    def list_alive(self) -> list[SubAgentRecord]:
        with self._lock:
            return [a for a in self._agents.values() if a.status != "destroyed"]

    def running_count(self) -> int:
        with self._lock:
            return sum(1 for a in self._agents.values() if a.status == "running")

    def get(self, subagent_id: str) -> SubAgentRecord | None:
        with self._lock:
            return self._agents.get(subagent_id)

    def create(
        self,
        *,
        type_name: str,
        goal: str,
        input_material: str = "",
        label: str = "",
    ) -> SubAgentRecord:
        type_name = (type_name or "").strip().lower() or "general"
        if type_name not in ALLOWED_TYPES:
            raise ValueError(f"不支持的子 Agent 类型：{type_name}")
        goal = (goal or "").strip()
        if not goal:
            raise ValueError("缺少 goal")
        with self._lock:
            alive = [a for a in self._agents.values() if a.status != "destroyed"]
            # 并行指 running；创建时先占位为 idle，真正 run 时再标 running
            if len(alive) >= MAX_PARALLEL:
                raise RuntimeError(f"子 Agent 数量已达上限 {MAX_PARALLEL}，请先销毁空闲实例")
            sid = self._next_id()
            rec = SubAgentRecord(
                subagent_id=sid,
                type=type_name,
                goal=goal,
                label=(label or type_name).strip(),
                input_material=input_material or "",
                status="idle",
            )
            # 首轮材料写入 transcript，resume 时仍可见
            if rec.input_material:
                rec.append_turn("system", f"【初始材料】\n{rec.input_material}")
            rec.append_turn("user", f"【任务目标】\n{goal}")
            self._agents[sid] = rec
            return rec

    def mark_running(self, subagent_id: str) -> SubAgentRecord:
        with self._lock:
            rec = self._require_alive(subagent_id)
            running = sum(1 for a in self._agents.values() if a.status == "running")
            if rec.status != "running" and running >= MAX_PARALLEL:
                raise RuntimeError(f"并行运行中的子 Agent 已达上限 {MAX_PARALLEL}")
            rec.status = "running"
            rec.last_active_at = time.time()
            return rec

    def mark_idle(self, subagent_id: str, *, last_result: str = "") -> SubAgentRecord:
        with self._lock:
            rec = self._require_alive(subagent_id)
            rec.status = "idle"
            if last_result:
                rec.last_result = last_result
            rec.last_active_at = time.time()
            return rec

    def append_followup(self, subagent_id: str, message: str) -> SubAgentRecord:
        msg = (message or "").strip()
        if not msg:
            raise ValueError("缺少 message")
        with self._lock:
            rec = self._require_alive(subagent_id)
            rec.append_turn("user", msg)
            return rec

    def destroy(self, subagent_id: str) -> dict[str, Any]:
        with self._lock:
            rec = self._agents.get(subagent_id)
            if rec is None:
                raise KeyError(f"子 Agent 不存在：{subagent_id}")
            if rec.status == "destroyed":
                return rec.to_public()
            # 释放上下文，只留元数据摘要
            preview = rec.last_result
            rec.transcript.clear()
            rec.input_material = ""
            rec.status = "destroyed"
            rec.last_active_at = time.time()
            pub = rec.to_public()
            pub["last_result_preview"] = (preview or "")[:240]
            return pub

    def destroy_all(self) -> None:
        with self._lock:
            for sid in list(self._agents.keys()):
                try:
                    self.destroy(sid)
                except Exception:  # noqa: BLE001
                    pass

    def find_by_type(self, type_name: str) -> SubAgentRecord | None:
        with self._lock:
            for rec in self._agents.values():
                if rec.status != "destroyed" and rec.type == type_name:
                    return rec
            return None

    def _require_alive(self, subagent_id: str) -> SubAgentRecord:
        rec = self._agents.get(subagent_id)
        if rec is None:
            raise KeyError(f"子 Agent 不存在：{subagent_id}")
        if rec.status == "destroyed":
            raise RuntimeError(f"子 Agent 已销毁：{subagent_id}")
        return rec
