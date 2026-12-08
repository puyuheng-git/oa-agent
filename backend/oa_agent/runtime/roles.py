"""进程角色：api / worker / wecom / all（本地单进程兼容）。"""

from __future__ import annotations

import os
from enum import StrEnum


ROLE_ENV = "OA_AGENT_ROLE"


class AgentRole(StrEnum):
    ALL = "all"
    API = "api"
    WORKER = "worker"
    WECOM = "wecom"


def parse_role(raw: str | None = None) -> AgentRole:
    text = (raw if raw is not None else os.environ.get(ROLE_ENV) or "").strip().lower()
    if not text:
        return AgentRole.ALL
    try:
        return AgentRole(text)
    except ValueError as exc:
        allowed = ", ".join(r.value for r in AgentRole)
        raise ValueError(f"{ROLE_ENV} 无效：{raw!r}；允许：{allowed}") from exc


def current_role() -> AgentRole:
    return parse_role(os.environ.get(ROLE_ENV))


def is_multi_instance_role(role: AgentRole | None = None) -> bool:
    """api/worker/wecom 为多实例部署角色，禁止静默 SQLite checkpointer。"""
    r = role if role is not None else current_role()
    return r != AgentRole.ALL


def runs_http_api(role: AgentRole | None = None) -> bool:
    r = role if role is not None else current_role()
    return r in (AgentRole.ALL, AgentRole.API)


def runs_worker_loop(role: AgentRole | None = None) -> bool:
    r = role if role is not None else current_role()
    return r in (AgentRole.ALL, AgentRole.WORKER)


def runs_wecom(role: AgentRole | None = None) -> bool:
    r = role if role is not None else current_role()
    return r in (AgentRole.ALL, AgentRole.WECOM)
