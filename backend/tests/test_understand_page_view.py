"""主路径 human 不得带快照：Ready Context View + _understand human 选择逻辑。"""
from __future__ import annotations

from pathlib import Path
from datetime import date
from types import SimpleNamespace

from oa_agent.runtime.graphs import oa_assistant
from oa_agent.runtime.material.orchestrator import prepare_materials
from oa_agent.runtime.material.view import (
    ReadyContextView,
    assert_main_human_safe,
    page_digest_block,
)
from oa_agent.runtime.subagents.snapshot import PAGE_SNAPSHOT_END, PAGE_SNAPSHOT_START
from oa_agent.security.prompt_guard import prepare_user_text


def test_main_human_from_view_has_no_snapshot():
    msg = f"问\n\n{PAGE_SNAPSHOT_START}\nSECRET_ROW\n{PAGE_SNAPSHOT_END}"
    ctx = SimpleNamespace(config={"page_tier_enabled": True, "page_auto_l2": False}, recorder=None)
    view = prepare_materials(ctx, msg)
    human = prepare_user_text(view.employee)
    assert_main_human_safe(human)
    assert "SECRET_ROW" not in human
    mem = page_digest_block(view)
    assert PAGE_SNAPSHOT_START not in human
    assert mem and ("SECRET_ROW" in mem or "规模" in mem or "|" in mem)


def test_understand_llm_human_uses_ready_view(monkeypatch):
    """_understand 的 llm_select 必须使用 ready_view.employee，不得含快照块。"""
    msg = f"帮我看看\n\n{PAGE_SNAPSHOT_START}\nSECRET_ROW\n{PAGE_SNAPSHOT_END}"
    captured_humans: list[str] = []

    def fake_invoke(_ctx, messages, **kwargs):
        captured_humans.append(messages[-1][1])
        return {"action": "chat", "reply": "ok"}

    monkeypatch.setattr(oa_assistant, "_invoke_decision_json", fake_invoke)
    monkeypatch.setattr(
        oa_assistant,
        "_fit_model_messages",
        lambda messages, pairs, ctx: (messages, False),
    )

    def fake_route(message, **kwargs):
        sel = kwargs.get("llm_select")
        if sel is not None:
            sel(message, {}, {})
        return {"intent": "chat", "chat_reply": "ok", "intent_source": "test"}

    monkeypatch.setattr(oa_assistant, "route_tools", fake_route)

    ctx = oa_assistant.RunContext(
        recorder=SimpleNamespace(event=lambda *a, **k: None),
        identity=SimpleNamespace(oa="alice"),
        executor=SimpleNamespace(registry=SimpleNamespace(names=lambda: [], get=lambda n: None)),
        today=date(2026, 12, 10),
        skills=[],
        config={"chat_mode": "llm", "intent_mode": "auto"},
        model=object(),
    )
    ctx.ready_view = ReadyContextView(employee="帮我看看")
    state = {"message": msg, "history": []}
    oa_assistant._understand(state, ctx, {})

    assert captured_humans, "llm_select should invoke model"
    assert_main_human_safe(captured_humans[0])
    assert "SECRET_ROW" not in captured_humans[0]


def test_messages_assembled_before_fit_like_understand(monkeypatch):
    """回归：先 View 组装再 fit；page digest 在 system 记忆侧，human 无快照标记。"""
    secret_row = "SECRET_TABLE_CELL_42"
    msg = f"汇总一下\n\n{PAGE_SNAPSHOT_START}\n{secret_row}\n|a|b|\n|1|2|\n{PAGE_SNAPSHOT_END}"

    def skip_l1(*a, **k):
        from oa_agent.runtime.material.view import MaterialEntry, new_material_id

        return MaterialEntry(material_id=new_material_id(), kind="page_l1", digest="L1: 深服排名 2 行")

    monkeypatch.setattr("oa_agent.runtime.material.orchestrator.run_page_l1", skip_l1)
    monkeypatch.setattr(
        "oa_agent.runtime.subagents.api.spawn_and_run",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no l2")),
    )

    ctx = SimpleNamespace(
        config={"page_tier_enabled": True, "page_auto_l2": False},
        recorder=None,
        _base_long_term_memory="",
    )
    state = {"message": msg, "history": [], "memory": ""}
    view = prepare_materials(ctx, msg)
    ctx.ready_view = view
    mem_parts: list[str] = []
    block = page_digest_block(view)
    if block:
        mem_parts.append(block)
    ltm = "\n\n".join(mem_parts).strip()
    memory_blocks: list[str] = []
    if ltm:
        memory_blocks.append("\n" + ltm)
    human = prepare_user_text(view.employee)
    system_prompt = "你是助手。" + "".join(memory_blocks)
    messages = [("system", system_prompt), ("human", human)]

    assert_main_human_safe(human)
    assert secret_row not in human
    assert "页面材料" in system_prompt and "material_id=" in system_prompt
    assert "L1:" in system_prompt

    fitted, _user_cut = oa_assistant._fit_model_messages(messages, [], oa_assistant.RunContext(
        recorder=SimpleNamespace(event=lambda *a, **k: None),
        identity=SimpleNamespace(oa="u"),
        executor=SimpleNamespace(registry=SimpleNamespace(names=lambda: [], get=lambda n: None)),
        today=date(2026, 12, 10),
        skills=[],
        config={},
        model=None,
    ))
    sys_txt = fitted[0][1]
    hum_txt = fitted[-1][1]
    assert PAGE_SNAPSHOT_START not in hum_txt
    assert "页面材料" in sys_txt


def test_prepare_materials_not_gated_by_skip_attach_source():
    """回归：材料准备不得因 skip_attach 被跳过（仅附件环路与 skip_attach 相关）。"""
    src = Path(oa_assistant.__file__).read_text(encoding="utf-8")
    i_prep = src.find("prepare_materials(ctx, message)")
    i_guided = src.find("_attachment_prompt_only", i_prep)
    assert i_prep > 0 and i_guided > i_prep
    chunk = src[i_prep - 200 : i_prep]
    assert "if not skip_attach" not in chunk