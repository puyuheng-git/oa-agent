from types import SimpleNamespace

from oa_agent.runtime.material.attachments import (
    attachment_digest_blocks,
    attachment_mem_prompt_block,
    upsert_attachment_material,
)
from oa_agent.chat.attachment_loop import LoadedFile
from oa_agent.chat.attachment_extract import Extracted


def _loaded(file_id: str, text: str) -> LoadedFile:
    return LoadedFile(
        file_id=file_id,
        filename="demo.txt",
        media_kind="text",
        size_bytes=len(text),
        sha256="abc",
        extracted=Extracted(
            text=text,
            profile="demo",
            sheets=[],
            pages=[],
            width=0,
            height=0,
        ),
    )


def test_upsert_second_call_stable_id_no_digest_growth():
    ctx = SimpleNamespace()
    body = "段落" + ("X" * 4000)
    first = upsert_attachment_material(ctx, "f-1", "a.txt", body, digest_chars=1500)
    second = upsert_attachment_material(ctx, "f-1", "a.txt", body + "NEW_TAIL", digest_chars=1500)
    assert first.material_id == second.material_id
    assert second is first
    assert len(second.digest) <= 1503
    assert "NEW_TAIL" not in second.digest
    b1 = attachment_digest_blocks(ctx, file_ids=["f-1"])
    b2 = attachment_digest_blocks(ctx, file_ids=["f-1"])
    assert b1 == b2
    assert first.material_id in b1


def test_mem_block_reuses_registry_without_duplicating_full():
    ctx = SimpleNamespace()
    huge = "Y" * 8000
    f = _loaded("f-2", huge)
    block1 = attachment_mem_prompt_block(ctx, [f])
    assert len(block1) < len(huge)
    assert "material_id=" in block1
    block2 = attachment_mem_prompt_block(ctx, [f])
    assert block1 == block2
    assert len(ctx.material_attachments) == 1


def test_attachment_prompt_only_full_mode_uses_digest_not_fence(monkeypatch):
    from oa_agent.runtime.graphs import oa_assistant as g

    huge = "Z" * 6000
    f = _loaded("f-full", huge)
    monkeypatch.setattr(
        g,
        "_sent_upload_rows",
        lambda _ctx, turn_ids=None: [{"file_id": "f-full", "filename": "big.txt"}],
    )
    monkeypatch.setattr(
        g,
        "_load_upload_files",
        lambda _ctx, rows: ([f], [], []),
    )
    ctx = SimpleNamespace()
    out = g._attachment_prompt_only(ctx, turn_ids=["f-full"])
    assert out is not None
    block = out["prompt_block"]
    assert "material_id=" in block
    assert len(block) < len(huge)
    assert huge not in block