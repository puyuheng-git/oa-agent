"""完成前证据校验：硬声明与业务数字须有本轮 observation 依据。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

_EXPORT_CLAIM = re.compile(
    r"(已(?:经)?(?:导出|下载|生成(?:了)?文件|保存(?:为|成)?文件)|导出成功|文件已准备好|给你发(?:了)?(?:一份)?(?:文件|表格))",
    re.I,
)
_WRITE_CLAIM = re.compile(
    r"(已(?:经)?(?:提交|办理|写入|创建|更新|删除)|提交成功|办理完成)",
    re.I,
)
# 较长数字 ID / 金额（避免误伤年份）
_BIZ_NUM = re.compile(r"(?<![.\d])(\d{5,}|\d+\.\d{2})(?![.\d])")


@dataclass(frozen=True)
class VerifyResult:
    ok: bool
    reason: str = ""
    replan: bool = False


def _obs_blob(observations: list[Any] | None) -> str:
    parts: list[str] = []
    for obs in observations or []:
        if isinstance(obs, dict):
            parts.append(str(obs.get("summary") or ""))
            parts.append(str(obs.get("status") or ""))
            err = obs.get("error")
            if isinstance(err, dict):
                parts.append(str(err.get("message") or ""))
            data = obs.get("data")
            if data is not None:
                parts.append(str(data)[:4000])
            parts.append(str(obs.get("tool") or ""))
        else:
            parts.append(str(obs)[:2000])
    return "\n".join(parts)


def _successful_export(observations: list[Any] | None) -> bool:
    for obs in observations or []:
        if not isinstance(obs, dict):
            continue
        tool = str(obs.get("tool") or "")
        status = str(obs.get("status") or "").lower()
        if status in ("error", "cancelled", "failed"):
            continue
        if "export" in tool.lower() or tool.endswith("builtin.export"):
            return True
        summary = str(obs.get("summary") or "")
        if "export" in summary.lower() and status in ("ok", "success", ""):
            return True
    return False


def _successful_write(observations: list[Any] | None) -> bool:
    for obs in observations or []:
        if not isinstance(obs, dict):
            continue
        status = str(obs.get("status") or "").lower()
        if status in ("error", "cancelled", "failed"):
            continue
        tool = str(obs.get("tool") or "").lower()
        if any(x in tool for x in ("submit", "write", "create", "update", "delete", "skill_create", "skill_update")):
            return True
    return False


def verify_reply(
    *,
    draft: str,
    observations: list[Any] | None = None,
    enabled: bool = True,
) -> VerifyResult:
    if not enabled:
        return VerifyResult(ok=True)
    text = (draft or "").strip()
    if not text:
        return VerifyResult(ok=True)
    obs_text = _obs_blob(observations)

    if _EXPORT_CLAIM.search(text) and not _successful_export(observations):
        return VerifyResult(
            ok=False,
            reason="回复声称已导出/生成文件，但本轮没有成功的导出工具结果。",
            replan=True,
        )
    if _WRITE_CLAIM.search(text) and not _successful_write(observations):
        # 允许「已记住」类记忆话术：无工具也常见
        if re.search(r"已(?:经)?记住|已记下", text):
            return VerifyResult(ok=True)
        return VerifyResult(
            ok=False,
            reason="回复声称已提交/办理/写入，但本轮没有对应的成功工具结果。",
            replan=True,
        )

    nums = _BIZ_NUM.findall(text)
    if nums and observations:
        missing = [n for n in nums if n not in obs_text]
        # 仅当多数数字都找不到时失败，避免误杀举例
        if missing and len(missing) >= max(1, (len(nums) + 1) // 2):
            return VerifyResult(
                ok=False,
                reason=f"回复中的业务数字（如 {missing[0]}）未出现在本轮工具结果中。",
                replan=True,
            )
    return VerifyResult(ok=True)
