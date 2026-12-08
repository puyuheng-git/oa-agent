from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timezone
from typing import Any

from oa_agent.observability.progress_store import load_progress, save_progress
from oa_agent.observability.redact import redact

log = logging.getLogger(__name__)

PROGRESS_SUMMARY_LIMIT = 60

_SKILL_BUILTIN_IDS = {
    "builtin.skill",
    "builtin.skill_read",
    "builtin.skill_exec",
    "builtin.skill_create",
    "builtin.skill_update",
}

_STEP_DEFS = (
    ("understand", "理解需求"),
    ("call_tool", "调用工具"),
    ("respond", "生成回复"),
    ("remember", "收尾记忆"),
)


def default_steps() -> list[dict]:
    return [{"id": i, "title": t, "status": "pending"} for i, t in _STEP_DEFS]


def activity_kind(metadata: dict | None, tool_name: str | None = None) -> str:
    meta = metadata or {}
    kind = str(meta.get("kind") or "")
    if kind in ("subagent",):
        return "subagent"
    if kind in ("mcp",):
        return "mcp"
    if kind in ("open_oa_invoke", "oa_web_invoke"):
        return "oa_invoke"
    builtin_id = str(meta.get("builtin_id") or tool_name or "")
    if kind == "builtin" and (builtin_id in _SKILL_BUILTIN_IDS or "skill" in builtin_id):
        return "skill"
    if "subagent" in str(tool_name or "") or "subagent" in builtin_id:
        return "subagent"
    return "tool"


def employee_summary(text: str | None) -> str | None:
    if not text:
        return None
    out = redact(str(text), PROGRESS_SUMMARY_LIMIT)
    return out or None


def _iso_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _loads_summary(raw: Any) -> dict | None:
    """RunRecorder 已把摘要收成字符串；只解析对象，不把原文当员工摘要。"""
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text.startswith("{"):
        return None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _tool_start_summary(raw: Any) -> str:
    """开始调用只展示参数名；没有 arg_names 时不落任何参数值。"""
    data = _loads_summary(raw)
    names = data.get("arg_names") if data else None
    if isinstance(names, list):
        parts = [str(name).strip() for name in names if str(name).strip()]
        if parts:
            shown = employee_summary("、".join(parts))
            if shown:
                return shown
    return "调用中"


def _tool_end_summary(event: dict) -> str | None:
    """结束时优先用结果条数；错误再脱敏，其余不回放输出原文。"""
    data = _loads_summary(event.get("output_summary"))
    if data is not None and "result_count" in data:
        shown = employee_summary(f"返回 {data['result_count']} 条")
        return shown or "已完成"
    err = event.get("error_summary")
    if err:
        return employee_summary(str(err))
    if str(event.get("status") or "ok") == "ok":
        return "已完成"
    return None


def _waiting_view(status: str) -> tuple[str, str]:
    low = status.lower()
    if "confirmation" in low:
        return "waiting_confirmation", "等待你的确认…"
    if "input" in low:
        return "waiting_input", "等待你补充信息…"
    return "waiting_human", "等待人工处理…"


def bind_progress(rec: Any, kv: Any, ttl_seconds: int, on_progress: Any = None) -> Any:
    """挂上投影器。KV 已有快照则先恢复，避免续写把 seq 打回 0。"""
    projector = ProgressProjector(rec.run_id)
    prior = load_progress(kv, rec.run_id)
    if isinstance(prior, dict):
        projector.hydrate(prior)
    rec.progress = projector

    def _emit(snap: dict) -> None:
        save_progress(kv, rec.run_id, snap, ttl_seconds)
        if on_progress is None:
            return
        try:
            on_progress(snap)
        except Exception:  # noqa: BLE001 — 进度回调失败不挡主流程
            log.exception("on_progress 回调失败")

    rec.on_progress = _emit
    _emit(projector.snapshot())
    return projector


class ProgressProjector:
    """从 RunRecorder 事件字典投影员工 RunProgress 快照。"""

    def __init__(self, run_id: str):
        self.run_id = run_id
        self._lock = threading.Lock()
        self.seq = 0
        self.phase = "queued"
        self.current_label = "任务排队中…"
        self.progress = 5
        self.steps = default_steps()
        self.activities: list[dict] = []
        self._activity_by_key: dict[str, dict] = {}
        self.todos: list[dict] = []

    def hydrate(self, snap: dict) -> None:
        """把已持久化的快照灌回投影器，后续事件在此基础上累加。"""
        if not isinstance(snap, dict):
            return
        if snap.get("seq") is not None:
            try:
                self.seq = int(snap["seq"])
            except (TypeError, ValueError):
                pass
        phase = snap.get("phase")
        if isinstance(phase, str) and phase:
            self.phase = phase
        label = snap.get("current_label")
        if isinstance(label, str) and label:
            self.current_label = label
        if snap.get("progress") is not None:
            try:
                self.progress = int(snap["progress"])
            except (TypeError, ValueError):
                pass
        steps = snap.get("steps")
        if isinstance(steps, list) and steps:
            copied = [dict(step) for step in steps if isinstance(step, dict) and step.get("id")]
            if copied:
                self.steps = copied
        activities = snap.get("activities")
        if isinstance(activities, list):
            copied_acts: list[dict] = []
            index: dict[str, dict] = {}
            for act in activities:
                if not isinstance(act, dict):
                    continue
                item = dict(act)
                copied_acts.append(item)
                name = item.get("name")
                if name:
                    index[str(name)] = item
            self.activities = copied_acts
            self._activity_by_key = index
        todos = snap.get("todos")
        if isinstance(todos, list):
            self.todos = [dict(t) for t in todos if isinstance(t, dict)]

    def snapshot(self) -> dict:
        return {
            "run_id": self.run_id,
            "seq": self.seq,
            "phase": self.phase,
            "current_label": self.current_label,
            "progress": self.progress,
            "steps": [dict(s) for s in self.steps],
            "activities": [dict(a) for a in self.activities],
            "todos": [dict(t) for t in self.todos],
            "updated_at": _iso_now(),
        }

    def apply(self, event: dict) -> dict:
        with self._lock:
            self.seq = int(event.get("seq") or self.seq)
            et = event.get("event_type") or ""
            status_raw = str(event.get("status") or "")
            # run_end 必须收束，不能因 status 含 waiting 停在等待文案
            if et == "run_end":
                self._on_run_end(status_raw)
            elif et == "run_waiting_human":
                self.phase, self.current_label = _waiting_view("waiting_human")
            elif et == "run_waiting_confirmation":
                self.phase, self.current_label = _waiting_view("waiting_confirmation")
            elif et == "node_interrupted" and status_raw.lower().startswith("waiting_"):
                self.phase, self.current_label = _waiting_view(status_raw)
            elif et in ("run_start",):
                self.phase, self.current_label, self.progress = "queued", "任务排队中…", 5
            elif et == "node_start":
                self._on_node_start(event.get("node_name"))
            elif et == "node_end":
                self._on_node_end(event.get("node_name"), event.get("status"))
            elif et == "tool_call_start":
                self._on_tool_start(event)
            elif et == "tool_call_end":
                self._on_tool_end(event)
            elif et == "decision_repair":
                # 协议纠错中：顶部心跳，避免员工以为卡住
                self.phase = "understanding"
                self.current_label = "正在自我纠正…"
                self.progress = max(self.progress, 20)
                self._set_step("understand", "running")
            elif et == "subagent_progress":
                self._on_subagent_progress(event)
            elif et == "todo_progress":
                meta = event.get("metadata") if isinstance(event.get("metadata"), dict) else {}
                todos = meta.get("todos")
                if isinstance(todos, list):
                    self.todos = [dict(t) for t in todos if isinstance(t, dict)]
            return self.snapshot()

    def _set_step(self, step_id: str, status: str) -> None:
        for s in self.steps:
            if s["id"] == step_id:
                s["status"] = status
                break

    def _on_node_start(self, node: str | None) -> None:
        if node == "understand":
            self.phase, self.current_label, self.progress = "understanding", "正在理解需求…", max(self.progress, 15)
            self._set_step("understand", "running")
        elif node == "call_tool":
            self.phase, self.current_label, self.progress = "calling_tools", "正在调用工具…", max(self.progress, 40)
            self._set_step("understand", "completed")
            self._set_step("call_tool", "running")
        elif node == "respond":
            self.phase, self.current_label, self.progress = "responding", "正在生成回复…", max(self.progress, 75)
            self._set_step("call_tool", "completed")
            self._set_step("respond", "running")
        elif node == "remember":
            self.phase, self.current_label, self.progress = "remembering", "正在整理记忆…", max(self.progress, 90)
            self._set_step("respond", "completed")
            self._set_step("remember", "running")

    def _on_node_end(self, node: str | None, status: str | None) -> None:
        if node in ("understand", "call_tool", "respond", "remember"):
            self._set_step(node, "failed" if status == "error" else "completed")

    def _on_subagent_progress(self, event: dict) -> None:
        meta = event.get("metadata_json") or event.get("metadata") or {}
        if not isinstance(meta, dict):
            meta = {}
        label = str(meta.get("label") or "").strip() or "子 Agent 工作中…"
        status = str(event.get("status") or "")
        sid = str(meta.get("subagent_id") or "subagent")
        key = f"subagent:{sid}"
        act = self._activity_by_key.get(key)
        if act is None:
            act = {
                "id": key,
                "kind": "subagent",
                "name": str(meta.get("subagent_type") or "subagent"),
                "status": "running",
                "summary": label,
                "duration_ms": None,
                "started_at": _iso_now(),
                "finished_at": None,
            }
            self._activity_by_key[key] = act
            self.activities.append(act)
        else:
            act["summary"] = label
        if status in ("idle", "destroyed", "failed"):
            act["status"] = "failed" if status == "failed" else "succeeded"
            act["finished_at"] = _iso_now()
        else:
            act["status"] = "running"
        self.phase = "calling_tools"
        self.current_label = label
        self.progress = max(self.progress, 40)
        self._set_step("call_tool", "running")

    def _on_tool_start(self, event: dict) -> None:
        meta = event.get("metadata_json") or event.get("metadata") or {}
        name = event.get("tool_name") or "tool"
        kind = activity_kind(meta if isinstance(meta, dict) else {}, name)
        key = f"{name}:{self.seq}"
        act = {
            "id": key,
            "kind": kind,
            "name": name,
            "status": "running",
            "summary": _tool_start_summary(event.get("input_summary")),
            "duration_ms": None,
            "started_at": _iso_now(),
            "finished_at": None,
        }
        self._activity_by_key[name] = act
        self.activities.append(act)
        self.phase = "calling_tools"
        self._set_step("call_tool", "running")
        label_kind = {
            "tool": "工具", "skill": "Skill", "mcp": "MCP", "oa_invoke": "OA", "subagent": "子 Agent",
        }.get(kind, "工具")
        self.current_label = f"正在调用{label_kind}：{name}"
        self.progress = max(self.progress, 45)

    def _on_tool_end(self, event: dict) -> None:
        name = event.get("tool_name") or "tool"
        act = self._activity_by_key.get(name)
        if act is None:
            return
        ok = (event.get("status") or "ok") == "ok"
        act["status"] = "succeeded" if ok else "failed"
        act["duration_ms"] = event.get("duration_ms")
        act["finished_at"] = _iso_now()
        act["summary"] = _tool_end_summary(event)
        self.current_label = f"{'已完成' if ok else '调用失败'}：{name}"

    def _on_run_end(self, status: str | None) -> None:
        st = (status or "").lower()
        if st in ("succeeded", "ok", "completed"):
            self.phase, self.current_label, self.progress = "succeeded", "已完成", 100
            for s in self.steps:
                if s["status"] == "running":
                    s["status"] = "completed"
        elif st in ("cancelled", "canceled"):
            self.phase, self.current_label = "cancelled", "已取消"
            for s in self.steps:
                if s["status"] == "running":
                    s["status"] = "skipped"
        elif st.startswith("waiting_") or st == "waiting_input":
            self.phase, self.current_label = _waiting_view(st)
            for s in self.steps:
                if s["status"] == "running":
                    s["status"] = "completed"
        elif st in ("failed", "error", "timed_out"):
            self.phase, self.current_label = "failed", "执行失败"
            for s in self.steps:
                if s["status"] == "running":
                    s["status"] = "failed"
        else:
            self.phase, self.current_label = "failed", "执行失败"
            for s in self.steps:
                if s["status"] == "running":
                    s["status"] = "failed"
