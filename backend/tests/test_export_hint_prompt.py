"""导出格式提示：未指定时自动选或先问。"""
from oa_agent.runtime.graphs import oa_assistant as m


def test_export_hint_covers_auto_format_and_ask():
    text = m.EXPORT_HINT
    assert "format" in text.lower() or "格式" in text
    assert "xlsx" in text.lower()
    assert "询问" in text or "先问" in text
    assert "builtin.export" in text
    assert "导出.xlsx" in text  # 仍禁止硬填


def test_export_hint_wired_into_source():
    src = open(m.__file__, encoding="utf-8").read()
    assert "EXPORT_HINT" in src
    assert "prompt + EXPORT_HINT" in src or "+= EXPORT_HINT" in src or "+ EXPORT_HINT" in src