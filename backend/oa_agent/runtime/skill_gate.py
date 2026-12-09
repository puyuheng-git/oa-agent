"""Skill 硬门禁：匹配打分、注入决策、未加载则拦截依赖工具。"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Any, Iterable

SKILL_EXEC = "builtin.skill_exec"
SKILL_LOAD = "builtin.skill"
SKILL_READ = "builtin.skill_read"

# 加载类：负责把 Skill 正文装进本轮；不得要求「已加载」（否则与 DSH 按需 load 循环）
SKILL_LOADERS = frozenset({SKILL_LOAD})
# 消费类：依赖已加载正文，未 load 则拦截
SKILL_CONSUMERS = frozenset({SKILL_EXEC, SKILL_READ})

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


def attachment_exts(names: Iterable[str] | None) -> set[str]:
    """从附件文件名提取扩展名（小写、无点），供与 pack.name 对齐打分。"""
    out: set[str] = set()
    for raw in names or []:
        base = os.path.basename(str(raw or "").replace("\\", "/"))
        _, ext = os.path.splitext(base)
        ext = ext.lstrip(".").lower()
        if not ext:
            continue
        out.add(ext)
        # 常见别名：与现有 Skill 包名对齐
        if ext == "xls":
            out.add("xlsx")
        elif ext == "doc":
            out.add("docx")
        elif ext == "markdown":
            out.add("md")
    return out


def _score_pack(
    message: str,
    pack: Any,
    *,
    attachment_exts: set[str] | None = None,
) -> float:
    """相关度：name/display/description 词重叠；附件扩展名与 pack.name 一致时加重。"""
    msg_toks = _tokens(message)
    exts = attachment_exts or set()
    if not msg_toks and not exts:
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
    if name and name.lower() in (message or "").lower():
        base = max(base, 0.9)
    # 附件后缀与包名一致 → 高相关（通用，不写死办公包清单）
    if name and name.lower() in exts:
        base = max(base, 0.85)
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
    attachment_names: Iterable[str] | None = None,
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
        m = re.search(r'<skill_content\s+name="([^"]+)"', forced)
        if m:
            decision.matched.append(m.group(1))
            decision.loaded_names.add(m.group(1))
        else:
            decision.matched.append("__forced__")
            decision.loaded_names.add("__forced__")

    exts = attachment_exts(attachment_names)
    # 仅知「有附件」但无文件名时：不盲加分；由目录层 _office_file_skill_context 控制可见性
    if has_attachments and not exts:
        exts = set()

    scored: list[tuple[float, Any]] = []
    for pack in packs or []:
        if getattr(pack, "disable_model_invocation", False):
            continue
        if not getattr(pack, "enabled", True):
            continue
        score = _score_pack(message, pack, attachment_exts=exts)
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
    """按工具角色门禁：loader 建立 loaded；consumer / 绑定 skill 的工具要求已加载。"""
    name = (tool_name or "").strip()
    required = (skill_name or "").strip()

    # 加载工具：本轮装正文的入口，不套用「须已加载」
    if name in SKILL_LOADERS:
        return True, ""

    # 既非消费类、也未声明 skill 绑定 → 与 Skill 门禁无关
    if name not in SKILL_CONSUMERS and not required:
        return True, ""

    if name == SKILL_EXEC or name == SKILL_READ:
        if required and decision.is_loaded(required):
            return True, ""
        if required:
            action = "skill_exec" if name == SKILL_EXEC else "skill_read"
            return False, f"请先 builtin.skill 加载「{required}」再执行 {action}"
        if decision.loaded_names - {"__forced__"}:
            return True, ""
        if decision.forced:
            return True, ""
        return False, "请先 builtin.skill 加载对应 Skill 包再继续"

    # 其它工具若 schema 绑定了 skill_name，同样要求本轮已加载
    if required and not decision.is_loaded(required):
        return False, f"Skill「{required}」尚未加载，请先调用 builtin.skill"
    return True, ""
