# backend/oa_agent/runtime/material/view.py
from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass, field
from typing import Any
from oa_agent.runtime.subagents.snapshot import (
    PAGE_SNAPSHOT_END,
    PAGE_SNAPSHOT_START,
    employee_text_without_snapshot,
)

@dataclass
class MaterialEntry:
    material_id: str
    kind: str
    digest: str
    blob_ref: str | None = None

@dataclass
class ReadyContextView:
    employee: str
    page: MaterialEntry | None = None
    attachments: list[MaterialEntry] = field(default_factory=list)
    observations: list[MaterialEntry] = field(default_factory=list)
    memory: str = ""

def new_material_id(prefix: str = "mat") -> str:
    return f"{prefix}_{secrets.token_hex(6)}"


def snapshot_hash(snapshot: str) -> str:
    """页面快照稳定键，用于 ctx 上幂等复用 material_id。"""
    raw = (snapshot or "").encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:20]


def _page_registry(ctx: Any) -> dict[str, MaterialEntry]:
    reg = getattr(ctx, "material_pages", None)
    if not isinstance(reg, dict):
        reg = {}
        ctx.material_pages = reg
    return reg


def get_cached_page_material(ctx: Any, snapshot: str) -> MaterialEntry | None:
    key = snapshot_hash(snapshot)
    return _page_registry(ctx).get(key)


def store_page_material(ctx: Any, snapshot: str, entry: MaterialEntry) -> MaterialEntry:
    """同快照哈希复用已有 material_id，并写回 ctx 注册表。"""
    key = snapshot_hash(snapshot)
    reg = _page_registry(ctx)
    existing = reg.get(key)
    mid = existing.material_id if existing is not None else entry.material_id
    stored = MaterialEntry(
        material_id=mid,
        kind=entry.kind,
        digest=entry.digest,
        blob_ref=key,
    )
    reg[key] = stored
    return stored


def view_from_message(message: str) -> ReadyContextView:
    return ReadyContextView(employee=employee_text_without_snapshot(message or ""))

def page_digest_block(view: ReadyContextView) -> str:
    if view.page is None or not (view.page.digest or "").strip():
        return ""
    p = view.page
    return (
        f"## 页面材料 material_id={p.material_id} kind={p.kind}\n"
        f"{p.digest.strip()}\n"
        "（完整快照未注入主上下文；需细节时按 material_id 加深）"
    )

def assert_main_human_safe(human: str) -> None:
    if PAGE_SNAPSHOT_START in (human or "") or PAGE_SNAPSHOT_END in (human or ""):
        raise AssertionError("main human must not contain raw page snapshot")