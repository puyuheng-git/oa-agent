from types import SimpleNamespace

import pytest

from oa_agent.runtime.material.page_tiers import (
    PageL1Failed,
    extract_page_l0,
    run_page_l1,
    should_escalate_to_l2,
)


def test_l0_keeps_title_and_preview():
    snap = "# 深服回款排名\n\n|排名|姓名|\n|1|张三|\n|2|李四|\n"
    entry = extract_page_l0(snap, max_chars=500)
    assert entry.kind == "page_l0"
    assert entry.material_id.startswith("mat_")
    assert "深服回款排名" in entry.digest
    assert len(entry.digest) <= 500


def test_escalate_large_table():
    lines = ["|a|b|"] + [f"|{i}|x|" for i in range(100)]
    assert should_escalate_to_l2("\n".join(lines), "汇总", row_threshold=80) is True
    assert should_escalate_to_l2("|a|b|\n|1|2|", "看看", row_threshold=80) is False


def test_run_page_l1_success(monkeypatch):
    def fake_ask(_ctx, _messages, *, max_output_tokens):
        assert max_output_tokens == 400
        return "页面主题为排名，共 2 行数据。"

    monkeypatch.setattr("oa_agent.runtime.material.page_tiers._ask_l1", fake_ask)
    ctx = SimpleNamespace(config={}, recorder=object())
    entry = run_page_l1(ctx, "看看排名", "# T\n|a|\n", max_output_tokens=400)
    assert entry.kind == "page_l1"
    assert "排名" in entry.digest


def test_run_page_l1_failure(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("llm down")

    monkeypatch.setattr("oa_agent.runtime.material.page_tiers._ask_l1", boom)
    ctx = SimpleNamespace(config={}, recorder=object())
    with pytest.raises(PageL1Failed):
        run_page_l1(ctx, "问", "|a|", max_output_tokens=800)