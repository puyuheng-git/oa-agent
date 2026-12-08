"""子 Agent 小循环：保 transcript；只读工具白名单；结果交回主 Agent。"""

from __future__ import annotations

import json
import logging
from typing import Any, Callable

from oa_agent.runtime.subagents.allowlist import describe_allowlist, filter_tools_for_subagent
from oa_agent.runtime.subagents.registry import SubAgentRecord, SubAgentRegistry
from oa_agent.runtime.subagents.types import resolve_type_spec

log = logging.getLogger(__name__)

DEFAULT_MAX_ROUNDS = 4
RESULT_CHARS = 12000


def run_subagent(
    *,
    ctx: Any,
    registry: SubAgentRegistry,
    record: SubAgentRecord,
    ask_json: Callable[[list], dict],
    parent_tools: dict | None = None,
    max_rounds: int | None = None,
    followup: str | None = None,
) -> dict[str, Any]:
    """跑子循环直到 done/need_parent 或预算耗尽。返回给主 Agent 的 observation 载荷。"""
    overrides = ctx.config.get("subagent_type_overrides") if getattr(ctx, "config", None) else None
    type_spec = resolve_type_spec(record.type, overrides if isinstance(overrides, dict) else None)
    default_rounds = type_spec.max_rounds
    cfg_rounds = ctx.config.get("subagent_max_rounds") if getattr(ctx, "config", None) else None
    rounds = max(
        1,
        int(
            max_rounds
            if max_rounds is not None
            else (cfg_rounds if cfg_rounds is not None else default_rounds)
            or DEFAULT_MAX_ROUNDS
        ),
    )
    tools = filter_tools_for_subagent(
        record.type, parent_tools or {}, overrides=overrides if isinstance(overrides, dict) else None,
    )
    tool_names = sorted(tools.keys())
    allow_text = describe_allowlist(record.type, tool_names)

    if followup:
        registry.append_followup(record.subagent_id, followup)

    registry.mark_running(record.subagent_id)
    _emit_progress(ctx, record, "running", f"子 Agent（{record.label or record.type}）工作中…")

    try:
        last_payload: dict[str, Any] = {}
        for _ in range(rounds):
            if ctx.should_cancel and ctx.should_cancel():
                last_payload = {
                    "status": "need_parent",
                    "result": "子任务已取消",
                    "facts": [],
                }
                break
            decision = ask_json(_messages_for(record, allow_text, type_spec.system_prompt))
            status = str(decision.get("status") or "").strip().lower()
            if status == "tool":
                tool_name = str(decision.get("tool") or "").strip()
                args = decision.get("args") if isinstance(decision.get("args"), dict) else {}
                obs = _call_tool(ctx, record, tools, tool_name, args)
                record.append_turn("assistant", json.dumps(decision, ensure_ascii=False))
                record.append_turn("tool", obs)
                continue
            result = str(decision.get("result") or "").strip()
            facts = decision.get("facts") if isinstance(decision.get("facts"), list) else []
            if status not in ("done", "need_parent"):
                # 容错：有 result 当 done
                if result:
                    status = "done"
                else:
                    record.append_turn("assistant", json.dumps(decision, ensure_ascii=False))
                    record.append_turn("system", "请只输出约定 JSON（done / need_parent / tool）。")
                    continue
            last_payload = {
                "status": status,
                "result": result[:RESULT_CHARS],
                "facts": [str(x) for x in facts[:40]],
            }
            if record.type == "verify":
                verdict = str(decision.get("verdict") or "").strip().lower()
                if verdict not in ("pass", "fail"):
                    # 从 result 文本兜底
                    low = result.lower()
                    if "fail" in low or "不通过" in result or "不符" in result:
                        verdict = "fail"
                    else:
                        verdict = "pass" if status == "done" else "fail"
                last_payload["verdict"] = verdict
            record.append_turn("assistant", json.dumps(last_payload, ensure_ascii=False))
            break
        else:
            last_payload = {
                "status": "need_parent",
                "result": record.last_result or "子 Agent 轮次用尽，请主 Agent 接手或缩小目标后 resume。",
                "facts": [],
            }
            if record.type == "verify":
                last_payload["verdict"] = "fail"

        text = _format_result(record, last_payload)
        registry.mark_idle(record.subagent_id, last_result=text)
        _emit_progress(ctx, record, "idle", f"子 Agent（{record.label or record.type}）已交回结果")
        out = {
            "ok": True,
            "subagent_id": record.subagent_id,
            "type": record.type,
            "status": last_payload.get("status") or "done",
            "result": last_payload.get("result") or "",
            "facts": last_payload.get("facts") or [],
            "text": text,
        }
        if "verdict" in last_payload:
            out["verdict"] = last_payload["verdict"]
        return out
    except Exception as exc:  # noqa: BLE001
        log.warning("subagent run failed id=%s: %s", record.subagent_id, type(exc).__name__)
        try:
            registry.mark_idle(record.subagent_id, last_result=f"子 Agent 失败：{type(exc).__name__}")
        except Exception:  # noqa: BLE001
            pass
        _emit_progress(ctx, record, "failed", f"子 Agent（{record.label or record.type}）失败")
        fail = {
            "ok": False,
            "subagent_id": record.subagent_id,
            "type": record.type,
            "status": "need_parent",
            "result": f"子 Agent 执行失败（{type(exc).__name__}），请主 Agent 改派或直接处理。",
            "facts": [],
            "text": f"子 Agent {record.subagent_id} 失败：{type(exc).__name__}",
        }
        if record.type == "verify":
            fail["verdict"] = "fail"
        return fail


def _messages_for(record: SubAgentRecord, allow_text: str, system_prompt: str) -> list[dict]:
    # 控制 transcript 体积：保留 system 首条材料 + 最近对话
    turns = list(record.transcript)
    if len(turns) > 24:
        head = turns[:2]
        tail = turns[-20:]
        turns = head + [{"role": "system", "content": "…中间轮次已省略…"}] + tail
    body = "\n\n".join(f"[{t.get('role')}] {t.get('content')}" for t in turns)
    return [
        {"role": "system", "content": system_prompt},
        {
            "role": "user",
            "content": (
                f"subagent_id={record.subagent_id} type={record.type}\n"
                f"{allow_text}\n\n"
                f"对话与材料：\n{body}"
            ),
        },
    ]


def _call_tool(ctx: Any, record: SubAgentRecord, tools: dict, name: str, args: dict) -> str:
    if not name or name not in tools:
        return json.dumps({"ok": False, "error": f"工具不可用或不在白名单：{name}"}, ensure_ascii=False)
    pair = tools[name]
    spec = pair[0] if isinstance(pair, tuple) else pair
    # 再拦一层：禁止 subagent 嵌套与写工具
    from oa_agent.runtime.subagents.allowlist import BLOCKED_FOR_SUBAGENT, is_write_effect

    if name in BLOCKED_FOR_SUBAGENT or is_write_effect(spec):
        return json.dumps({"ok": False, "error": f"子 Agent 禁止调用：{name}"}, ensure_ascii=False)
    try:
        _emit_progress(ctx, record, "tool", f"子 Agent 调用工具：{name}")
        out = ctx.executor.execute(name, args or {}, ctx.identity, ctx.recorder, "subagent")
        data = out.get("data") if isinstance(out, dict) else out
        if isinstance(data, dict) and isinstance(data.get("text"), str):
            payload = {"ok": True, "tool": name, "text": data["text"][:8000]}
        else:
            payload = {"ok": True, "tool": name, "data": data}
        return json.dumps(payload, ensure_ascii=False, default=str)[:10000]
    except Exception as exc:  # noqa: BLE001
        return json.dumps(
            {"ok": False, "tool": name, "error": f"{type(exc).__name__}: {exc}"},
            ensure_ascii=False,
        )[:4000]


def _format_result(record: SubAgentRecord, payload: dict[str, Any]) -> str:
    facts = payload.get("facts") or []
    fact_lines = "\n".join(f"- {f}" for f in facts[:20])
    parts = [
        f"【子 Agent 结果】id={record.subagent_id} type={record.type} status={payload.get('status')}",
        str(payload.get("result") or "").strip(),
    ]
    if payload.get("verdict"):
        parts.insert(1, f"verdict={payload.get('verdict')}")
    if fact_lines:
        parts.append("关键事实：\n" + fact_lines)
    return "\n".join(p for p in parts if p).strip()


def _emit_progress(ctx: Any, record: SubAgentRecord, phase: str, label: str) -> None:
    rec = getattr(ctx, "recorder", None)
    if rec is None:
        return
    try:
        rec.event(
            "subagent_progress",
            node_name="subagent",
            status=phase,
            metadata={
                "kind": "subagent",
                "subagent_id": record.subagent_id,
                "subagent_type": record.type,
                "label": label,
            },
        )
    except Exception:  # noqa: BLE001
        pass
