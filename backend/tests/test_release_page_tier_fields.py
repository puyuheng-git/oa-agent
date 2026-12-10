"""发布配置：页面分阶项与 DEFAULT_CONFIG 对齐。"""
from oa_agent.runtime.graphs import travel_query
from oa_agent.runtime.releases import FIELDS

_PAGE_TIER_KEYS = (
    "page_tier_enabled",
    "page_auto_l2",
    "page_escalate_row_threshold",
    "page_l0_max_chars",
    "page_l1_max_output_tokens",
    "page_l1_model_id",
)


def test_page_tier_keys_in_default_config_and_release_fields():
    field_by_key = {f["key"]: f for f in FIELDS}
    for key in _PAGE_TIER_KEYS:
        assert key in travel_query.DEFAULT_CONFIG
        meta = field_by_key[key]
        assert (meta.get("label") or "").strip()
        assert (meta.get("help") or "").strip()