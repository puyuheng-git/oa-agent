# backend/tests/test_ready_context_view.py
from oa_agent.runtime.subagents.snapshot import PAGE_SNAPSHOT_END, PAGE_SNAPSHOT_START
from oa_agent.runtime.material.view import (
    ReadyContextView,
    MaterialEntry,
    page_digest_block,
    view_from_message,
)

def test_view_from_message_strips_snapshot():
    wire = f"帮我看看\n\n{PAGE_SNAPSHOT_START}\nrow1\n{PAGE_SNAPSHOT_END}"
    view = view_from_message(wire)
    assert view.employee == "帮我看看"
    assert PAGE_SNAPSHOT_START not in view.employee
    assert view.page is None

def test_page_digest_block_and_no_raw_in_human():
    view = ReadyContextView(
        employee="问表",
        page=MaterialEntry(material_id="mat_1", kind="page_l1", digest="标题X 共10行"),
        attachments=[],
        observations=[],
        memory="",
    )
    block = page_digest_block(view)
    assert "mat_1" in block
    assert "标题X" in block
    assert PAGE_SNAPSHOT_START not in block