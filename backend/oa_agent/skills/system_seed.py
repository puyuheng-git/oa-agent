"""系统自带 Skill 包清单：本地薄层 + 安装/启动时从 GitHub 拉取。"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class GithubSkillSource:
    """公开 GitHub 仓库中的系统 Skill 路径清单。"""

    url: str
    paths: tuple[str, ...]
    names: tuple[str, ...]  # 解析后的包名，用于缺包判断、避免无谓拉取


DISPLAY_NAME_OVERRIDES = {
    "oa-skill-persist": "OA Skill 落盘适配",
    "skill-creator": "Skill 创建助手",
    "docx": "Word 文档",
    "pdf": "PDF 文档",
    "pptx": "PPT 演示文稿",
    "xlsx": "Excel 表格",
    "grilling": "方案追问",
}

# Anthropic 官方 Office / skill-creator
ANTHROPIC_SKILLS = GithubSkillSource(
    url="https://github.com/anthropics/skills",
    paths=(
        "skills/docx",
        "skills/pdf",
        "skills/pptx",
        "skills/xlsx",
        "skills/skill-creator",
    ),
    names=("docx", "pdf", "pptx", "xlsx", "skill-creator"),
)

# Matt Pocock grilling（方案追问）
MATTPOCOCK_SKILLS = GithubSkillSource(
    url="https://github.com/mattpocock/skills",
    paths=("skills/productivity/grilling",),
    names=("grilling",),
)

GITHUB_SYSTEM_SKILLS: tuple[GithubSkillSource, ...] = (
    ANTHROPIC_SKILLS,
    MATTPOCOCK_SKILLS,
)

# OA 运行时桥接：不在 GitHub，仓库只保留这一份短正文
OA_SKILL_PERSIST_MD = """---
name: oa-skill-persist
display_name: OA Skill 落盘适配
description: >-
  OA 个人 Skill 落盘与修订适配。Use when the employee wants to save, create, update, or solidify a personal
  Skill after drafting with skill-creator; or when deciding Skill vs Memory.
---

# OA 个人 Skill 落盘适配

本说明是 **Anthropic skill-creator 的运行时桥接**，不替代 skill-creator。

## 与 skill-creator 的分工

1. **怎么写好 / 改好** → 遵循已安装的系统包 **skill-creator**（意图捕获、草稿、迭代 description）。
2. **写到哪里 / 何时生效** → 本说明 + 工具 `builtin.skill_create` / `builtin.skill_update`。
3. OA 聊天环境 **没有** Claude Code 式子代理 eval、`eval-viewer` 浏览器、可写技能目录；不要调用不存在的 eval 脚本，也不要往虚构路径写文件。

## Skill vs Memory

- **Memory**（`builtin.memory` / 「请记住」）：身份偏好、长期约束、短事实。
- **个人 Skill**：有明确触发场景 + 可复用分步指引，要当「能力」反复用。
- **不要固化**：一次性闲聊、未验证结论、纯叙事「这次怎么做的」。

## 落盘步骤（强制）

1. 用 skill-creator（若已启用）起草完整 `SKILL.md`（含 YAML `name` / `description`）。
2. 在对话中向员工展示草稿摘要；员工同意后再调工具。
3. **新建** → `builtin.skill_create`，参数 `skill_md` = 全文。工具会发起确认卡，**未确认不入库**。
4. **修改已有个人 Skill** → `builtin.skill_update`，参数 `name` + `skill_md`。同样走确认卡。
5. 工具返回「待确认」后，告知员工在确认卡上点确认；不要谎称已写入。

## 禁止

- 不要用短版自造流程替换 skill-creator 正文。
- 不要在未获员工确认时声称 Skill 已创建或已更新。
"""

LOCAL_SYSTEM_SKILLS: dict[str, str] = {
    "oa-skill-persist": OA_SKILL_PERSIST_MD,
}


def all_system_skill_names() -> set[str]:
    names = set(LOCAL_SYSTEM_SKILLS)
    for src in GITHUB_SYSTEM_SKILLS:
        names.update(src.names)
    return names


def display_name_for(pack_name: str, parsed_display: str = "") -> str:
    return DISPLAY_NAME_OVERRIDES.get(pack_name) or parsed_display or pack_name


def local_seed_files() -> list[tuple[str, dict[str, bytes]]]:
    """返回 [(name, files)]，仅本地清单项。"""
    out: list[tuple[str, dict[str, bytes]]] = []
    for name, skill_md in LOCAL_SYSTEM_SKILLS.items():
        out.append((name, {"SKILL.md": skill_md.encode("utf-8")}))
    return out


def fetch_github_source(source: GithubSkillSource) -> list[dict[str, Any]]:
    """拉取一个清单源；失败抛 SkillMdError（由调用方记录并跳过）。"""
    from oa_agent.skills.github_import import import_from_github

    return import_from_github(source.url, paths=list(source.paths))
