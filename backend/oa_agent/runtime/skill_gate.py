"""Skill 硬门禁：匹配打分、注入决策、未加载则拦截依赖工具。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable

SKILL_EXEC = "builtin.skill_exec"
SKILL_LOAD = "builtin.skill"
SKILL_READ = "builtin.skill_read"

# 未加载时一律拦截
DEPENDENT_ALWAYS = frozenset({SKILL_EXEC})

_TOKEN_RE = re.compile(r"[\w\u4e00-\u9fff]+", re.UNICODE)


@dataclass
class SkillGateDecision:
    matched: list[str] = field(default_factory=list)
    scores: dict[str, float] = field(default_factory=dict)
    injected_content: str = ""
    loaded_names: set[str] = field(default_factory=set)
    forced: bool = False

    def is_loaded(self, name: str) -> bool:
        n = (name or "").strip()
        return bool(n) and (n in self.loaded_names or self.forced and n in self.matched)


def _tokens(text: str) -> set[str]:
    return {t.lower() for t in _TOKEN_RE.findall(text or "") if len(t) >= 2}


def _score_pack(message: str, pack: Any, *, has_attachments: bool = False) -> float:
    """简易相关度：name / display / description 词重叠 + 附件加成。"""
    msg_toks = _tokens(message)
    if not msg_toks and not has_attachments:
        return 0.0
    name = str(getattr(pack, "name", "") or "")
    display = str(getattr(pack, "display_name", "") or "")
    desc = str(getattr(pack, "description", "") or "")
    blob = f"{name} {display} {desc}"
    pack_toks = _tokens(blob)
    if not pack_toks:
        return 0.0
    overlap = msg_toks & pack_toks
    base = len(overlap) / max(len(pack_toks), 1)
    # 名称整词命中加权
    if name and name.lower() in (message or "").lower():
        base = max(base, 0.9)
    if has_attachments and name in ("docx", "pdf", "pptx", "xlsx"):
        base = max(base, 0.5)
    return min(1.0, base)


def threshold_ratio(config: dict | None) -> float:
    raw = (config or {}).get("skill_gate_threshold", 35)
    try:
        n = float(raw)
    except (TypeError, ValueError):
        n = 35.0
    if n <= 1.0:
        return max(0.0, min(1.0, n))
    return max(0.0, min(1.0, n / 100.0))


def evaluate(
    *,
    message: str,
    packs: Iterable[Any],
    forced_skill_content: str = "",
    already_loaded: Iterable[str] | None = None,
    config: dict | None = None,
    has_attachments: bool = False,
) -> SkillGateDecision:
    """产出门禁决策；forced 正文优先视为已加载。"""
    thr = threshold_ratio(config)
    decision = SkillGateDecision()
    loaded = {str(x).strip() for x in (already_loaded or []) if str(x).strip()}
    decision.loaded_names |= loaded

    forced = (forced_skill_content or "").strip()
    if forced:
        decision.forced = True
        decision.injected_content = forced
        # 从 forced 块里尽量解析 name="..."
        m = re.search(r'<skill_content\s+name="([^"]+)"', forced)
        if m:
            decision.matched.append(m.group(1))
            decision.loaded_names.add(m.group(1))
        else:
            decision.matched.append("__forced__")
            decision.loaded_names.add("__forced__")

    scored: list[tuple[float, Any]] = []
    for pack in packs or []:
        if getattr(pack, "disable_model_invocation", False):
            continue
        if not getattr(pack, "enabled", True):
            continue
        score = _score_pack(message, pack, has_attachments=has_attachments)
        name = str(getattr(pack, "name", "") or "")
        if not name:
            continue
        decision.scores[name] = score
        if score >= thr:
            scored.append((score, pack))

    scored.sort(key=lambda x: (-x[0], str(getattr(x[1], "name", ""))))
    inject_parts: list[str] = []
    if decision.injected_content:
        inject_parts.append(decision.injected_content)
    for score, pack in scored[:3]:
        name = str(pack.name)
        if name not in decision.matched:
            decision.matched.append(name)
        body = str(getattr(pack, "skill_md", "") or "").strip()
        # 元数据命中但未预读全文：标记需 load，不假装已加载
        if body:
            decision.loaded_names.add(name)
            if name not in (decision.injected_content or ""):
                inject_parts.append(
                    f'<skill_content name="{name}">\n{body[:12000]}\n</skill_content>'
                )
    if inject_parts and not decision.injected_content:
        decision.injected_content = "\n\n".join(inject_parts)
    elif inject_parts and decision.forced:
        # forced 已有；附加匹配包仅当有正文
        extra = [p for p in inject_parts[1:] if p]
        if extra:
            decision.injected_content = decision.injected_content + "\n\n" + "\n\n".join(extra)
    return decision


def mark_loaded(decision: SkillGateDecision, name: str) -> None:
    n = (name or "").strip()
    if n:
        decision.loaded_names.add(n)
        if n not in decision.matched:
            decision.matched.append(n)


def check_tool_allowed(
    decision: SkillGateDecision,
    tool_name: str,
    *,
    skill_name: str | None = None,
) -> tuple[bool, str]:
    """未加载则拦截 skill_exec 及明确绑定 skill 的调用。"""
    name = (tool_name or "").strip()
    if name not in DEPENDENT_ALWAYS and not skill_name:
        return True, ""
    required = (skill_name or "").strip()
    if name == SKILL_EXEC:
        if required and decision.is_loaded(required):
            return True, ""
        if required:
            return False, f"请先 builtin.skill 加载「{required}」再执行 skill_exec"
        # 未指明包名：若本轮有任一已加载匹配包则放行
        if decision.loaded_names - {"__forced__"}:
            return True, ""
        if decision.forced:
            return True, ""
        return False, "请先 builtin.skill 加载对应 Skill 包再执行 skill_exec"
    if required and not decision.is_loaded(required):
        return False, f"Skill「{required}」尚未加载，请先调用 builtin.skill"
    return True, ""
