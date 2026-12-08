"""运行内动态 Todo：校验 ops 并应用到列表。"""

from __future__ import annotations

from typing import Any

STATUSES = frozenset({"pending", "in_progress", "done", "cancelled"})
OPS = frozenset({"create", "update", "cancel"})


def public_todos(todos: list[dict] | None) -> list[dict]:
    out = []
    for t in todos or []:
        if not isinstance(t, dict):
            continue
        item = {
            "id": str(t.get("id") or ""),
            "title": str(t.get("title") or ""),
            "status": str(t.get("status") or "pending"),
        }
        if t.get("evidence"):
            item["evidence"] = str(t.get("evidence"))[:240]
        if item["id"] and item["title"]:
            out.append(item)
    return out


def has_open_todos(todos: list[dict] | None) -> bool:
    for t in todos or []:
        if not isinstance(t, dict):
            continue
        if str(t.get("status") or "") in ("pending", "in_progress"):
            return True
    return False


def apply_todo_ops(
    todos: list[dict] | None,
    ops: list[dict] | None,
) -> tuple[list[dict], list[str]]:
    """返回 (新列表, 错误信息)。非法 op 跳过且不破坏已有项。"""
    current = [dict(t) for t in public_todos(todos)]
    by_id = {t["id"]: t for t in current}
    errors: list[str] = []
    seq = 0
    for raw in ops or []:
        if not isinstance(raw, dict):
            errors.append("todo_op 必须是对象")
            continue
        op = str(raw.get("op") or "").strip().lower()
        if op not in OPS:
            errors.append(f"未知 todo op：{op or '(空)'}")
            continue
        if op == "create":
            title = str(raw.get("title") or "").strip()
            if not title:
                errors.append("create 缺少 title")
                continue
            tid = str(raw.get("id") or "").strip()
            if not tid:
                seq += 1
                tid = f"todo_{len(by_id) + seq}"
            if tid in by_id:
                errors.append(f"todo id 已存在：{tid}")
                continue
            status = str(raw.get("status") or "pending").strip().lower()
            if status not in STATUSES:
                status = "pending"
            item = {"id": tid, "title": title[:200], "status": status}
            ev = str(raw.get("evidence") or "").strip()
            if ev:
                item["evidence"] = ev[:240]
            by_id[tid] = item
            current.append(item)
            continue
        tid = str(raw.get("id") or "").strip()
        if not tid or tid not in by_id:
            errors.append(f"未知 todo id：{tid or '(空)'}")
            continue
        item = by_id[tid]
        if op == "cancel":
            item["status"] = "cancelled"
            continue
        # update
        if "title" in raw and str(raw.get("title") or "").strip():
            item["title"] = str(raw.get("title")).strip()[:200]
        if "status" in raw:
            st = str(raw.get("status") or "").strip().lower()
            if st not in STATUSES:
                errors.append(f"非法 status：{st}")
            else:
                item["status"] = st
        if "evidence" in raw:
            item["evidence"] = str(raw.get("evidence") or "")[:240]
    return current, errors
