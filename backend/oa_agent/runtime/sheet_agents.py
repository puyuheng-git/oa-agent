"""大表问答：进程内 Supervisor + 按 sheet/子任务 fan-out（不拆微服务）。"""

from __future__ import annotations

import json
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable

from oa_agent.chat.sheet_index import load_profile
from oa_agent.chat.sheet_query import run_query

log = logging.getLogger(__name__)

MAX_WORKERS = 2
MAX_SUBTASKS = 4


def profile_is_large(profile: dict[str, Any] | None, *, threshold: int = 3000) -> bool:
    if not profile:
        return False
    return int(profile.get("row_count") or 0) >= threshold


def run_sheet_agents(
    *,
    data_dir,
    tenant_id: str,
    file_id: str,
    user_message: str,
    ask_json: Callable[[list], dict],
) -> dict[str, Any]:
    """返回 {kind, answer, steps}；kind=answer|delegate。

    ask_json(messages) → 模型 JSON（与附件环一致）。
    """
    profile = load_profile(data_dir, tenant_id, file_id) or {}
    catalog = _profile_text(file_id, profile)
    plan = _plan(ask_json, catalog, user_message)
    action = str(plan.get("action") or "")
    if action == "tool":
        return {"kind": "delegate", "answer": "", "steps": list(plan.get("steps") or [])}
    if action == "answer" and str(plan.get("answer") or "").strip():
        return {"kind": "answer", "answer": str(plan.get("answer")).strip(), "steps": []}

    tasks = list(plan.get("tasks") or [])[:MAX_SUBTASKS]
    if not tasks:
        # Supervisor 直接查一次
        sql = str(plan.get("sql") or "").strip()
        if sql:
            try:
                result = run_query(data_dir=data_dir, tenant_id=tenant_id, file_id=file_id, sql=sql)
                answer = _finalize(ask_json, catalog, user_message, [{"task": "main", "result": result}])
                return {"kind": "answer", "answer": answer, "steps": []}
            except Exception as exc:  # noqa: BLE001
                return {
                    "kind": "answer",
                    "answer": (
                        f"查询未成功（{type(exc).__name__}）。"
                        "请换条件重试，或说明要筛选的列/聚合方式；不要只说处理不了。"
                    ),
                    "steps": [],
                }
        answer = str(plan.get("answer") or "").strip()
        return {
            "kind": "answer",
            "answer": answer or "请说明要按哪些列筛选或汇总，我可以继续查表。",
            "steps": [],
        }

    results: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futs = {
            pool.submit(_worker, data_dir, tenant_id, file_id, ask_json, catalog, user_message, task): task
            for task in tasks
        }
        for fut in as_completed(futs):
            try:
                results.append(fut.result())
            except Exception as exc:  # noqa: BLE001
                results.append({"task": futs[fut], "error": f"{type(exc).__name__}: {exc}"})

    answer = _finalize(ask_json, catalog, user_message, results)
    return {"kind": "answer", "answer": answer, "steps": []}


def _worker(data_dir, tenant_id, file_id, ask_json, catalog, user_message, task) -> dict[str, Any]:
    goal = task if isinstance(task, str) else str((task or {}).get("goal") or task)
    decision = ask_json([
        {"role": "user", "content": catalog},
        {
            "role": "user",
            "content": (
                f"员工问题：{user_message}\n"
                f"你的子任务：{goal}\n"
                "只返回 JSON："
                '{"action":"query","sql":"SELECT ... FROM s_<sheet> ..."} 或 '
                '{"action":"answer","answer":"..."}\n'
                "表名必须是 profile 中的 s_<sheet> 视图；只读 SELECT；不要编造单元格。"
            ),
        },
    ])
    if str(decision.get("action") or "") == "query":
        sql = str(decision.get("sql") or "")
        result = run_query(data_dir=data_dir, tenant_id=tenant_id, file_id=file_id, sql=sql)
        return {"task": goal, "result": result}
    return {"task": goal, "answer": str(decision.get("answer") or "").strip()}


def _plan(ask_json, catalog: str, user_message: str) -> dict:
    return ask_json([
        {"role": "user", "content": catalog},
        {
            "role": "user",
            "content": (
                f"员工问题：{user_message}\n"
                "你是表格分析 Supervisor。只返回一个 JSON：\n"
                '1) {"action":"answer","answer":"..."}\n'
                '2) {"action":"query","sql":"SELECT ..."}\n'
                '3) {"action":"fanout","tasks":[{"goal":"子任务1"},{"goal":"子任务2"}]}\n'
                '4) {"action":"tool","steps":[{"tool":"...","args":{}}]}\n'
                "多 sheet 或需要并行维度分析时用 fanout（最多 4 个）；简单聚合直接 query。"
                "失败时想办法换 SQL/拆任务，禁止只说处理不了。"
            ),
        },
    ])


def _finalize(ask_json, catalog: str, user_message: str, results: list[dict]) -> str:
    payload = json.dumps(results, ensure_ascii=False, default=str)[:60_000]
    decision = ask_json([
        {"role": "user", "content": catalog},
        {
            "role": "user",
            "content": (
                f"员工问题：{user_message}\n"
                f"子任务结果 JSON：\n{payload}\n"
                '请用 {"action":"answer","answer":"..."} 汇总给员工（简体中文 Markdown）。'
                "数字必须来自结果；不要编造。若结果不足，说明还缺什么并给出下一步。"
            ),
        },
    ])
    return str(decision.get("answer") or "").strip() or "已完成查询，但未能整理出摘要。请换个问法或指定列名。"


def _profile_text(file_id: str, profile: dict[str, Any]) -> str:
    lines = [
        f"file_id={file_id}",
        f"filename={profile.get('filename') or ''}",
        f"row_count={profile.get('row_count') or 0}",
        "可用视图：",
    ]
    for sheet in profile.get("sheets") or []:
        name = sheet.get("name")
        lines.append(f"- s_{name}（{sheet.get('rows')} 行）列：" + ", ".join(
            str(c.get("name")) for c in (sheet.get("columns") or [])[:40]
        ))
        sample = sheet.get("sample_rows") or []
        if sample:
            lines.append("  样例：" + json.dumps(sample[:5], ensure_ascii=False))
    return "\n".join(lines)
