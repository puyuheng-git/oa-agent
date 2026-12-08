"""页面快照标记拆分（与对话壳 composeWireMessage 对齐）。"""

from __future__ import annotations

PAGE_SNAPSHOT_START = "<!-- OA_PAGE_SNAPSHOT_V1 -->"
PAGE_SNAPSHOT_END = "<!-- /OA_PAGE_SNAPSHOT_V1 -->"


def split_page_snapshot(message: str) -> tuple[str, str | None]:
    """拆出员工原文与快照块正文（不含起止标记）。无快照时第二项为 None。"""
    text = message or ""
    start = text.find(PAGE_SNAPSHOT_START)
    if start < 0:
        return text.strip(), None
    end = text.find(PAGE_SNAPSHOT_END, start)
    if end < 0:
        employee = text[:start].strip()
        body = text[start + len(PAGE_SNAPSHOT_START) :].strip()
        return employee, body or None
    employee = f"{text[:start]}{text[end + len(PAGE_SNAPSHOT_END):]}".strip()
    body = text[start + len(PAGE_SNAPSHOT_START) : end].strip()
    return employee, body or None


def employee_text_without_snapshot(message: str) -> str:
    """规则意图只用员工原文，避免页上「导出」按钮文案误触发。"""
    employee, _ = split_page_snapshot(message)
    return employee
