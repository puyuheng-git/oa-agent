"""附件决策：本轮 id 权威加载；全文注入主图；散文/坏 schema 收成 answer。"""

from __future__ import annotations

from types import SimpleNamespace

from oa_agent.chat.attachment_extract import Extracted, Sheet
from oa_agent.chat.attachment_loop import LoadedFile, project
from oa_agent.runtime.graphs import oa_assistant as g


def _sheet_file(file_id: str = "upl_1") -> LoadedFile:
    sheet = Sheet(
        name="Sheet1",
        columns=["序号", "菜单"],
        rows=[["1", "请款报销单"], ["2", ""]],
        numeric_summary="",
    )
    extracted = Extracted(
        text="Sheet1\n序号\t菜单\n1\t请款报销单\n2\t",
        profile="Sheet1 2行",
        sheets=[sheet],
        pages=[],
        width=0,
        height=0,
    )
    return LoadedFile(
        file_id=file_id,
        filename="demo.xlsx",
        media_kind="document",
        size_bytes=100,
        sha256="abc",
        extracted=extracted,
    )


def test_full_sheet_projection_is_full_without_images():
    files = [_sheet_file()]
    projection = project(files)
    assert projection.mode == "full"
    assert "请款报销单" in projection.full_text
    assert not projection.images


def test_full_text_prompt_block_skips_json_parsed():
    ctx = SimpleNamespace()
    files = [_sheet_file()]
    projection = project(files)
    out = g._full_text_prompt_block(ctx, files)
    assert out["parsed"] is None
    assert out["projection_mode"] == "full"
    assert out["has_images"] is False
    assert "请款报销单" in out["prompt_block"]
    assert "material_id=" in out["prompt_block"]
    assert "完整附件未注入主上下文" in out["prompt_block"]
    assert len(out["prompt_block"]) < len(projection.full_text)
    assert "请款报销单" in (getattr(ctx, "material_attachments", {}) or {}).get("upl_1").digest


def test_prose_after_think_becomes_attachment_answer():
    prose = "这是一个验收跟踪表，Sheet1 有请款报销单相关内容。"
    assert g._prose_as_attachment_answer(prose) == {
        "action": "answer",
        "answer": prose,
    }
    # 半截 JSON 不硬猜
    assert g._prose_as_attachment_answer('{"action": "answer", "answer":') is None
    assert g._prose_as_attachment_answer("   ") is None


def test_normalize_repairs_text_schema_to_answer():
    # json_fix 曾修成 {"text": "..."}，丢失 action
    fixed = g._normalize_attachment_decision({
        "text": "文件含三张表，主表是验收跟踪。",
    })
    assert fixed == {
        "action": "answer",
        "answer": "文件含三张表，主表是验收跟踪。",
    }
    assert g._normalize_attachment_decision({"action": "chat", "reply": "你好"}) == {
        "action": "answer",
        "answer": "你好",
    }
    # 无文字说明时模型常输出 clarify，须收成 answer，避免落入通用兜底
    assert g._normalize_attachment_decision({
        "action": "clarify",
        "question": "想让我怎么处理这些附件？",
    }) == {
        "action": "answer",
        "answer": "想让我怎么处理这些附件？",
    }
    keep = {"action": "read", "file_id": "upl_1", "row_offset": 0}
    assert g._normalize_attachment_decision(keep)["action"] == "read"


def test_empty_message_with_attachments_gets_hint():
    assert "仅发送了附件" in g._message_for_attachments("", has_attachment_material=True)
    assert g._message_for_attachments("看看表", has_attachment_material=True) == "看看表"
    assert g._message_for_attachments("", has_attachment_material=False) == ""


def test_image_full_entry_keeps_filename_without_text():
    from oa_agent.chat.attachment_loop import _full_entry

    extracted = Extracted(
        text="",
        profile="",
        sheets=[],
        pages=[],
        width=100,
        height=80,
        image_png=b"\x89PNG\r\n",
    )
    file = LoadedFile(
        file_id="upl_img",
        filename="123456.png",
        media_kind="image",
        size_bytes=10,
        sha256="abc",
        extracted=extracted,
    )
    body = _full_entry(file)
    assert "123456.png" in body
    assert "识图" in body


def test_guide_full_text_injects_prompt_not_parsed(monkeypatch):
    """小 xlsx：走 prompt_block 注入主理解，而不是 JSON 附件环 parsed。"""
    file = _sheet_file()
    rows = [{
        "file_id": file.file_id,
        "filename": file.filename,
        "media_kind": file.media_kind,
        "size_bytes": file.size_bytes,
        "sha256": file.sha256,
        "storage": "local",
        "object_key": "k",
        "index_status": "skipped",
        "row_count": None,
    }]

    monkeypatch.setattr(g, "_sent_upload_rows", lambda *_a, **_k: rows)
    monkeypatch.setattr(
        g, "_load_upload_files",
        lambda *_a, **_k: ([file], [{"file_id": file.file_id, "filename": file.filename}], []),
    )
    monkeypatch.setattr(g, "_ask_about_sheet_datasets", lambda *_a, **_k: None)
    called = {"ask": False}

    def boom(*_a, **_k):
        called["ask"] = True
        raise AssertionError("full text must not enter JSON attachment loop")

    monkeypatch.setattr(g, "_ask_about_files", boom)

    ctx = SimpleNamespace(model=object(), session_factory=object(), thread_id="thr_1",
                          identity=SimpleNamespace(oa="u1"), tenant_id="t")
    state = {"message": "这个文件都有什么", "attachment_ids": [file.file_id]}
    out = g._guide_attachments(state, ctx)
    assert called["ask"] is False
    assert out is not None
    assert out["parsed"] is None
    assert "请款报销单" in (out.get("prompt_block") or "")
