"""批量子 Agent 结果汇总：供主 Agent observation，不含完整 transcript。"""

from __future__ import annotations

from typing import Any

_TASK_RESULT_MAX = 800


def summarize_batch_task(raw: dict[str, Any], *, max_result_chars: int = _TASK_RESULT_MAX) -> dict[str, Any]:
    """单任务结果压缩为 status/result(digest)/facts/verdict。"""
    row: dict[str, Any] = {
        "task_key": str(raw.get("task_key") or ""),
        "status": str(raw.get("status") or "unknown"),
    }
    result = str(raw.get("result") or raw.get("error") or "").strip()
    if result:
        if len(result) > max_result_chars:
            row["digest"] = result[:max_result_chars] + "…"
        else:
            row["result"] = result
    facts = raw.get("facts")
    if isinstance(facts, list) and facts:
        row["facts"] = [str(x) for x in facts[:40]]
    verdict = raw.get("verdict")
    if verdict:
        row["verdict"] = str(verdict)
    return row


def build_batch_observation(
    batch_id: str,
    raw_results: list[dict[str, Any]],
    *,
    degraded: bool = False,
) -> dict[str, Any]:
    """批次 observation 结构：batch_id + tasks[]，可选 degraded。"""
    out: dict[str, Any] = {
        "batch_id": batch_id,
        "tasks": [summarize_batch_task(r) for r in raw_results],
    }
    if degraded:
        out["degraded"] = True
    return out