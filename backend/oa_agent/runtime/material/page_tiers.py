from __future__ import annotations

from dataclasses import replace
from typing import Any, Callable

from oa_agent.runtime.llm import ModelCallError, build_chat_model, invoke_text
from oa_agent.runtime.material.view import MaterialEntry, new_material_id

L1_SYSTEM = (
    "你是 OA 页面材料压缩器。根据员工问题与页面快照，输出一段简短中文摘要："
    "页面主题、与问题相关的关键字段/数值、表格规模。不要编造快照中没有的内容。"
    "不要输出 JSON，不要复述完整表格。"
)


class PageL1Failed(Exception):
    """L1 摘要失败，调用方应保留 L0。"""


def extract_page_l0(snapshot: str, *, max_chars: int = 4000) -> MaterialEntry:
    """从页面快照提取 L0 结构摘要（标题、规模、表格预览）。"""
    text = (snapshot or "").strip()
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    title = next((ln.lstrip("#").strip() for ln in lines if ln.startswith("#")), "")
    table_lines = [ln for ln in lines if ln.startswith("|")]
    preview = "\n".join(table_lines[:12] if table_lines else lines[:20])
    digest = (
        f"标题：{title or '（无）'}\n"
        f"规模：约 {len(lines)} 行，表格行约 {len(table_lines)}\n"
        f"预览：\n{preview}"
    )
    if len(digest) > max_chars:
        digest = digest[: max_chars - 1] + "…"
    return MaterialEntry(
        material_id=new_material_id(),
        kind="page_l0",
        digest=digest,
        blob_ref=None,
    )


def should_escalate_to_l2(snapshot: str, employee: str, *, row_threshold: int = 80) -> bool:
    """启发式判断是否需要从 L0 升阶到 L2（大表或精确核对类问题）。"""
    table_rows = sum(1 for ln in (snapshot or "").splitlines() if ln.strip().startswith("|"))
    if table_rows >= row_threshold:
        return True
    q = employee or ""
    keys = ("核对", "每一行", "汇总全部", "精确", "计算")
    return any(k in q for k in keys)


def _l1_model_pairs(ctx: Any, cfg: dict) -> list[tuple[object, Any]]:
    """L1 模型候选：page_l1_model_pairs > router 池 > 主模型。"""
    pairs = getattr(ctx, "page_l1_model_pairs", None)
    if pairs:
        return list(pairs)
    candidates = getattr(ctx, "candidates", None)
    if callable(candidates):
        router_pairs = candidates(router=True)
        if router_pairs:
            return list(router_pairs)
        main_pairs = candidates(router=False)
        if main_pairs:
            return list(main_pairs)
    # 发布配置指定了 page_l1_model_id 但运行时尚未解析候选时，不猜测 DB
    if cfg.get("page_l1_model_id") not in (None, ""):
        return []
    return []


def _ask_l1(ctx: Any, messages: list, *, max_output_tokens: int) -> str:
    """调用模型生成 L1 纯文本；测试可 monkeypatch 此函数。"""
    cfg = getattr(ctx, "config", None) or {}
    pairs = _l1_model_pairs(ctx, cfg)
    if not pairs:
        raise ModelCallError("页面 L1 无可用模型")
    _chat_stub, mcfg = pairs[0]
    params = dict(mcfg.params or {})
    params["max_tokens"] = max(1, int(max_output_tokens))
    mcfg_l1 = replace(mcfg, params=params)
    chat_model = build_chat_model(mcfg_l1)
    rec = getattr(ctx, "recorder", None)
    if rec is None:
        raise ModelCallError("页面 L1 缺少 recorder")
    text = invoke_text(chat_model, mcfg_l1, messages, rec, "page_l1")
    return text.strip()


def run_page_l1(
    ctx: Any,
    employee: str,
    snapshot: str,
    *,
    max_output_tokens: int,
    cancel_check: Callable[[], bool] | None = None,
) -> MaterialEntry:
    """廉价 LLM 摘要；失败抛出 PageL1Failed，编排器保留 L0。"""
    if cancel_check and cancel_check():
        raise PageL1Failed("已取消")
    snap = (snapshot or "").strip()
    if not snap:
        raise PageL1Failed("无快照")
    emp = (employee or "").strip() or "（未提问）"
    human = (
        f"员工问题：{emp}\n\n"
        f"【页面快照】\n{snap[:12000]}"
    )
    messages = [("system", L1_SYSTEM), ("human", human)]
    if cancel_check and cancel_check():
        raise PageL1Failed("已取消")
    try:
        digest = _ask_l1(ctx, messages, max_output_tokens=max_output_tokens)
    except (ModelCallError, Exception) as exc:
        raise PageL1Failed(str(exc)) from exc
    if not digest:
        raise PageL1Failed("模型未输出摘要")
    cap = max(200, int(max_output_tokens) * 2)
    if len(digest) > cap:
        digest = digest[: cap - 1] + "…"
    return MaterialEntry(
        material_id=new_material_id(),
        kind="page_l1",
        digest=digest,
        blob_ref=None,
    )