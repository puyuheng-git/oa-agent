# backend/oa_agent/runtime/material/attachments.py
from __future__ import annotations

from typing import Any

from oa_agent.runtime.material.view import MaterialEntry, new_material_id


def _registry(ctx: Any) -> dict[str, MaterialEntry]:
    reg = getattr(ctx, "material_attachments", None)
    if not isinstance(reg, dict):
        reg = {}
        ctx.material_attachments = reg
    return reg


def _truncate_digest(text: str, *, max_chars: int) -> str:
    cleaned = (text or "").strip()
    if not cleaned:
        return ""
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[:max_chars].rstrip() + "…"


def upsert_attachment_material(
    ctx: Any,
    file_id: str,
    filename: str,
    full_text: str,
    *,
    digest_chars: int = 1500,
) -> MaterialEntry:
    """首次投影附件全文为 digest；同 file_id 复用 material_id，不重复扩写 digest。"""
    fid = (file_id or "").strip()
    if not fid:
        raise ValueError("file_id required")
    reg = _registry(ctx)
    existing = reg.get(fid)
    if existing is not None:
        return existing
    header = f"【{filename or fid}】\n" if (filename or "").strip() else ""
    digest = _truncate_digest(header + (full_text or ""), max_chars=digest_chars)
    entry = MaterialEntry(
        material_id=new_material_id(),
        kind="attachment",
        digest=digest,
        blob_ref=fid,
    )
    reg[fid] = entry
    return entry


def attachment_digest_blocks(ctx: Any, *, file_ids: list[str] | None = None) -> str:
    reg = _registry(ctx)
    ids = [i for i in (file_ids or list(reg.keys())) if i]
    parts: list[str] = []
    for fid in ids:
        entry = reg.get(fid)
        if entry is None or not (entry.digest or "").strip():
            continue
        parts.append(
            f"## 附件材料 material_id={entry.material_id} kind={entry.kind} file_id={fid}\n"
            f"{entry.digest.strip()}\n"
            "（完整附件未注入主上下文；需细节时按 material_id 加深）"
        )
    return "\n\n".join(parts)


def register_files_projection(ctx: Any, files, *, digest_chars: int = 1500) -> list[str]:
    """将 LoadedFile 列表投影进 material_attachments，返回 file_id 顺序。"""
    from oa_agent.chat.attachment_loop import _full_entry

    order: list[str] = []
    for item in files or []:
        fid = (getattr(item, "file_id", "") or "").strip()
        if not fid:
            continue
        order.append(fid)
        text = _full_entry(item)
        upsert_attachment_material(
            ctx,
            fid,
            getattr(item, "filename", "") or "",
            text,
            digest_chars=digest_chars,
        )
    return order


def attachment_mem_prompt_block(
    ctx: Any,
    files,
    *,
    extra_unfenced: str = "",
    digest_chars: int = 1500,
) -> str:
    """主上下文用的附件块：仅 digest，不含全文 fence。"""
    order = register_files_projection(ctx, files, digest_chars=digest_chars)
    block = attachment_digest_blocks(ctx, file_ids=order)
    extra = (extra_unfenced or "").strip()
    if extra and block:
        return block + "\n\n" + extra
    return block or extra