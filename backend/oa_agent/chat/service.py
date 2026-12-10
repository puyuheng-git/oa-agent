"""运行编排：一次对话消"= 一次运行；转人工、恢复、终止、取消、重试也在这里收口"

身份只来自服务端会话：运行上下文（KV）只存会话引用，恢复/重试时重新加载并校验会话仍有效且属于同一员工"
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from typing import Callable

import sqlalchemy as sa
from sqlalchemy.exc import SQLAlchemyError

from oa_agent.auth import chat_launch
from oa_agent.auth.chat_launch import ChatSession
from oa_agent.chat import threads
from oa_agent.config.schema import GROUPS
from oa_agent.db.models import ExportFile, Run
from oa_agent.db.types import utcnow
from oa_agent.errors import AppError
from oa_agent.ids import new_run_id
from oa_agent.connectors.hub import ConnectorHub
from oa_agent.integrations.office_api import (
    DEFAULT_UPSTREAM,
    OfficeApiClient,
    OfficeApiError,
    employee_facing_error,
    mint_base_url,
    upstream_clients,
)
from oa_agent.db.models import Skill
from oa_agent.executor.catalog import SkillState
from oa_agent.executor.executor import Identity, ToolError, ToolExecutor
from oa_agent.executor.builtin_runtime import build_builtin_runtime
from oa_agent.executor.mcp_runtime import get_mcp_client
from oa_agent.executor.tags import EmptyTagProvider
from oa_agent.executor.visibility import PrincipalContext, VisibilityService
from oa_agent.observability import conversation
from oa_agent.observability.events import RunRecorder
from oa_agent.observability.progress import bind_progress
from oa_agent.runtime import confirmation
from oa_agent.runtime.confirmation import ConfirmationError
from oa_agent.runtime.graphs import travel_query, travel_reimburse_submit
from oa_agent.runtime.graphs.travel_query import RunCancelled, chat_enabled
from oa_agent.runtime.intervention import DEFAULT_EXPIRE_MINUTES, USER_CONFIRM, InterventionService
from oa_agent.executor.write_tools import WriteToolExecutor
from oa_agent.db.models import InterventionTask
from oa_agent.runtime.llm import ModelConfig, build_chat_model, resolve_candidates, resolve_model
from oa_agent.runtime import multi_agent, workflow_catalog
from oa_agent.runtime.multi_agent import DomainSpec
from oa_agent.runtime.subagents.registry import SubAgentRegistry
from oa_agent.runtime.releases import Release, ReleaseError
from oa_agent.runtime.run_service import (
    CANCEL_REQUESTED, CANCELLED, FAILED, QUEUED, RUNNING, SUCCEEDED, TERMINAL, WAITING_CONFIRMATION,
    WAITING_HUMAN, WAITING_INPUT, StaleState,
)
from oa_agent.executor.tool_routing import FALLBACK_RULE_TOOLS
from oa_agent.runtime_state import AppRuntime

log = logging.getLogger(__name__)

CHINA_TZ = timezone(timedelta(hours=8))
_tag_provider = EmptyTagProvider()

# 错误""「提示文案」配置组的字"
USER_MESSAGE_KEYS = {
    "OFFICE_TOKEN_EXPIRED": "office_token_expired",
    "OFFICE_API_NOT_CONFIGURED": "office_api_not_configured",
    "UPSTREAM_NOT_CONFIGURED": "upstream_not_configured",
    "INVALID_ARGUMENT": "invalid_argument",
    "TOOL_NOT_AVAILABLE": "tool_not_available",
    "SKILL_DISABLED": "skill_disabled",
    "RUN_CANCELLED": "run_cancelled",
    "HUMAN_TERMINATED": "human_terminated",
    "INTERVENTION_EXPIRED": "intervention_expired",
}


def load_settings(rt: AppRuntime, group: str) -> dict:
    """配置组的生效值（热生效；库不可用时沿用最近一次成功读取的值，保证对话不依赖监控库）"""
    if hasattr(rt, "group_settings"):
        return rt.group_settings(group)
    return GROUPS[group].defaults()


def setting(rt: AppRuntime, group: str, key: str):
    value = load_settings(rt, group).get(key)
    return GROUPS[group].field(key).default if value is None or value == "" else value


def text(rt: AppRuntime, key: str) -> str:
    """「提示文案」配置组里的文案"""
    return str(setting(rt, "messages", key))


def launch_policy(rt: AppRuntime) -> chat_launch.LaunchPolicy:
    """票据策略。chat 组只读一次库，避免每个字段各开一次连接。"""
    chat = load_settings(rt, "chat")

    def _int(key: str) -> int:
        value = chat.get(key)
        if value is None or value == "":
            spec = GROUPS["chat"].field(key)
            value = spec.default if spec is not None else 0
        return int(value)

    return chat_launch.LaunchPolicy(max_assertion_ttl=_int("assertion_max_ttl_seconds"),
                                    clock_skew=_int("assertion_clock_skew_seconds"),
                                    launch_ttl=_int("launch_code_ttl_seconds"),
                                    ticket_ttl=_int("ticket_ttl_minutes") * 60,
                                    remint_before=_int("remint_before_seconds"))


def office_client(rt: AppRuntime) -> OfficeApiClient:
    oa = load_settings(rt, "oa")
    try:
        return OfficeApiClient(mint_base_url(oa), oa.get("success_codes"))
    except OfficeApiError as exc:
        raise AppError(503, exc.code, exc.message) from exc


def tool_clients(rt: AppRuntime) -> dict[str, OfficeApiClient]:
    try:
        return upstream_clients(load_settings(rt, "oa"))
    except OfficeApiError as exc:
        raise AppError(503, exc.code, exc.message) from exc


def tool_connectors(rt: AppRuntime) -> ConnectorHub:
    try:
        return ConnectorHub.from_office_settings(load_settings(rt, "oa"))
    except OfficeApiError as exc:
        raise AppError(503, exc.code, exc.message) from exc


def write_workflows_enabled(rt: AppRuntime) -> bool:
    return bool(setting(rt, "runtime", "write_workflows_enabled"))


def _parse_model_id(raw) -> int | None:
    if raw is None or raw == "":
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _model_pairs(rt: AppRuntime, config: dict, *, capability: str | None = None,
                 model_tier: str | None = None, model_id: int | None = None,
                 use_release_pin: bool = True) -> list[tuple[object, ModelConfig]]:
    """按路由解析有序候选 [(chat_model, cfg)]，供运行失败顺延；无可用模型或规则模式返回空列表。
    use_release_pin=False 时不继承发布配置的 llm_model_id（路由阶段按 (text, small) 池取模型）。"""
    if config.get("intent_mode") == "rules":
        return []
    if model_id is not None:
        pinned = model_id
    elif use_release_pin:
        pinned = _parse_model_id(config.get("llm_model_id"))
    else:
        pinned = None
    try:
        with rt.session() as db:
            cands = resolve_candidates(db, rt.vault, rt.tenant_id, pinned, capability=capability,
                                       model_tier=model_tier)
    except SQLAlchemyError:
        log.exception("读取 LLM 配置失败，走规则解析")
        return []
    return [(build_chat_model(cfg), cfg) for cfg in cands]


def _model(rt: AppRuntime, config: dict, model_id: int | None = None):
    """首选候选 (chat_model, cfg)；无可用模型返回 None。"""
    pairs = _model_pairs(rt, config, model_id=model_id)
    return pairs[0] if pairs else None


def _page_l1_model_pairs(rt: AppRuntime, config: dict, runtime_routing: dict) -> list[tuple[object, ModelConfig]]:
    """L1 摘要模型：page_l1_model_id 优先，否则与路由小模型池一致。"""
    raw = config.get("page_l1_model_id")
    if raw is None or raw == "":
        raw = runtime_routing.get("page_l1_model_id")
    mid = _parse_model_id(raw)
    if mid is not None:
        return _model_pairs(rt, config, model_id=mid)
    return _router_model_pairs(rt, config, runtime_routing)


def _router_model_pairs(rt: AppRuntime, config: dict, runtime_routing: dict) -> list[tuple[object, ModelConfig]]:
    """路由模型候选：router_model_id（发布快照 > runtime 默认）；未配置则 (text, small) 池；都没有为空（回退主模型）。"""
    raw = config.get("router_model_id")
    if raw is None or raw == "":
        raw = runtime_routing.get("router_model_id")
    mid = _parse_model_id(raw)
    if mid is not None:
        return _model_pairs(rt, config, model_id=mid)
    # 不继承发布配置的 llm_model_id，否则主模型会排在 (text, small) 池之前
    return _model_pairs(rt, config, capability="text", model_tier="small", use_release_pin=False)


def _router_model(rt: AppRuntime, config: dict, runtime_routing: dict):
    """路由首选候选；未配置或解析失败则 None（路由阶段回退主模型）。"""
    pairs = _router_model_pairs(rt, config, runtime_routing)
    return pairs[0] if pairs else None


def _pairs_for(model, pairs: list) -> list:
    """候选列表须与 ctx.model 同源：_model 被替换（如测试桩）或首选不一致时，只保留 model 本身。"""
    if model is None:
        return []
    if pairs and pairs[0][1] == model[1]:
        return pairs
    return [model]


# ---- 发布配置 / Skill（P4、P5 "engine 提供；未提供时用代码默认值） ----

def current_release(rt: AppRuntime) -> Release:
    provider = getattr(rt.engine, "release_provider", None)
    if provider is None:
        return Release(None, None, dict(travel_query.DEFAULT_CONFIG))
    return provider.current()


def release_for_run(rt: AppRuntime, run: Run) -> Release:
    """运行绑定的发布快照：恢复时沿用，发布新版本不影响执行中的运行"""
    provider = getattr(rt.engine, "release_provider", None)
    if provider is None or not run.config_release_id:
        return Release(run.config_release_id, None, dict(travel_query.DEFAULT_CONFIG))
    try:
        return provider.get(run.config_release_id)
    except ReleaseError as exc:
        raise AppError(exc.status, exc.code, exc.message) from exc


def _iso_utc(value) -> str | None:
    if value is None:
        return None
    if getattr(value, "tzinfo", None) is None:
        return value.isoformat() + "Z" if hasattr(value, "isoformat") else None
    return value.isoformat()


def _skills_with_tools(rt: AppRuntime) -> list[SkillState]:
    engine = rt.engine
    if engine is None or not hasattr(engine, "available_skills"):
        return []
    return [s for s in engine.available_skills() if any(engine.registry.get(t) for t in s.tools)]


def visible_skills_for(rt: AppRuntime, oa: str, *, office_token: str = "") -> list[SkillState]:
    """按可见性规则裁"Skill；库不可用时不阻断，回退为不过滤"""
    skills = _skills_with_tools(rt)
    if not skills:
        return []
    tags = _tag_provider.load_tags(oa, office_token)
    principal = PrincipalContext(oa=oa, tags=tags)
    try:
        with rt.session() as db:
            names = [s.name for s in skills]
            rows = db.scalars(
                sa.select(Skill).where(Skill.tenant_id == rt.tenant_id, Skill.name.in_(names))
            ).all()
            name_to_id = {row.name: row.id for row in rows}
            visible_ids = VisibilityService.filter_skill_ids(
                db, tenant_id=rt.tenant_id, skill_ids=name_to_id.values(), principal=principal
            )
    except SQLAlchemyError:
        log.exception("Skill 可见性查询失败，回退为不过滤：oa=%s", oa)
        return skills
    out: list[SkillState] = []
    for skill in skills:
        sid = name_to_id.get(skill.name)
        if sid is None or sid in visible_ids:
            out.append(skill)
    return out


def skill_menu(rt: AppRuntime, *, oa: str | None = None, office_token: str = "") -> list[dict]:
    """员工欢迎页展示的可用功能：只含已启用、校验通过且至少有一个已注册 Tool "Skill"""
    skills = visible_skills_for(rt, oa, office_token=office_token) if oa else _skills_with_tools(rt)
    return [{
        "name": s.name,
        "display_name": s.display_name,
        "description": s.description,
        "examples": s.examples,
        "created_at": _iso_utc(getattr(s, "created_at", None)),
        "newest_tool_created_at": _iso_utc(getattr(s, "newest_tool_created_at", None)),
    } for s in skills]


def workflow_menu(rt: AppRuntime) -> list[dict]:
    """员工可见的固定 Workflow 目录（写类受 write_workflows_enabled 门禁）。"""
    return workflow_catalog.list_entries(write_enabled=write_workflows_enabled(rt))


def start_workflow(rt: AppRuntime, session: ChatSession, workflow_id: str, params: dict,
                   correlation_id: str, *, session_key: str = "") -> dict:
    """员工显式触发固定 Workflow（D12 按钮入口）。对话类请走普通消息。"""
    entry = workflow_catalog.get(workflow_id)
    if entry is None:
        raise AppError(404, "WORKFLOW_NOT_FOUND", "Workflow 不存在")
    if entry.kind != "write":
        raise AppError(422, "WORKFLOW_NOT_STARTABLE", "该流程请通过对话发起，无需单独启动")
    if entry.workflow_id == travel_reimburse_submit.WORKFLOW_ID:
        expense_id = params.get("expense_id")
        try:
            expense_id = int(expense_id)
        except (TypeError, ValueError):
            expense_id = 0
        return start_travel_reimburse_submit(rt, session, expense_id, correlation_id, session_key=session_key)
    raise AppError(501, "WORKFLOW_NOT_IMPLEMENTED", "该写流程尚未接入启动入口")


def chat_available(rt: AppRuntime) -> bool:
    """欢迎页提示用：当前发布允许聊天且有可用模型"""
    config = current_release(rt).config
    if not chat_enabled(config):
        return False
    try:
        with rt.session() as db:
            return resolve_model(db, rt.vault, rt.tenant_id, config.get("llm_model_id")) is not None
    except Exception:  # noqa: BLE001 —"只影响欢迎页文案
        log.exception("检查聊天可用性失")
        return False


def check_skills(rt: AppRuntime) -> None:
    checker = getattr(rt.engine, "skill_checker", None)
    if checker is not None:
        checker()


# ---- 运行上下文（KV"----

def _ctx_key(run_id: str) -> str:
    return f"run:ctx:{run_id}"


def _reply_key(run_id: str) -> str:
    return f"run:reply:{run_id}"


def remember_run(rt: AppRuntime, run_id: str, *, session_key: str, oa: str, thread_id: str, channel: str,
                 message: str, attachment_ids: list[str] | None = None,
                 correlation_id: str = "", parent_run_id: str | None = None,
                 operator: str | None = None) -> None:
    payload = {
        "session_key": session_key, "oa": oa, "thread_id": thread_id, "channel": channel,
        "message": message, "attachment_ids": list(attachment_ids or []),
        "correlation_id": correlation_id or "", "parent_run_id": parent_run_id, "operator": operator,
    }
    rt.kv.current.set(_ctx_key(run_id), json.dumps(payload, ensure_ascii=False),
                      int(setting(rt, "chat", "run_context_ttl_hours")) * 3600)


def run_context(rt: AppRuntime, run_id: str) -> dict | None:
    raw = rt.kv.current.get(_ctx_key(run_id))
    return json.loads(raw) if raw else None


def store_reply(rt: AppRuntime, run_id: str, reply: dict) -> None:
    conversation.record_reply(rt.session, run_id, reply)
    try:
        rt.kv.current.set(_reply_key(run_id), json.dumps(reply, ensure_ascii=False, default=str),
                          int(setting(rt, "chat", "reply_cache_minutes")) * 60)
    except Exception:  # noqa: BLE001 — 回复缓存失败只影响员工轮询看到结果，不影响运行本身
        log.exception("缓存运行回复失败 run_id=%s", run_id)


def load_reply(rt: AppRuntime, run_id: str) -> dict | None:
    raw = rt.kv.current.get(_reply_key(run_id))
    return json.loads(raw) if raw else None


def employee_session(rt: AppRuntime, run: Run) -> tuple[ChatSession | None, dict | None, str]:
    """重验身份：运行上下文存在、会话仍有效、且会话员工与运行员工一致。返回 (会话, 上下文)；不可用时原因。"""
    ctx = run_context(rt, run.run_id)
    if ctx is None:
        return None, None, (
            f"运行上下文已过期（超过 {setting(rt, 'chat', 'run_context_ttl_hours')} 小时"
            "或缓存已清空），无法恢复"
        )
    session = chat_launch.load_session_by_key(rt.kv.current, ctx.get("session_key"))
    if session is None:
        return None, ctx, "员工会话已过期，无法以员工身份继续执行"
    if session.oa != run.oa or ctx.get("oa") != run.oa:
        return None, ctx, "会话身份与运行不一致，拒绝恢复"
    return session, ctx, ""


def pin_session_thread(
    session: ChatSession,
    *,
    run_thread_id: str | None = None,
    ctx_thread_id: str | None = None,
    rec_thread_id: str | None = None,
) -> str:
    """把会话钉到本 run 的线程，避免员工切到其它会话后 live session.thread_id 污染 Checkpoint/历史。

    优先级：run 表 thread_id > 入队上下文 thread_id > recorder thread_id > 当前 session。
    """
    for candidate in (run_thread_id, ctx_thread_id, rec_thread_id, getattr(session, "thread_id", None)):
        tid = str(candidate or "").strip()
        if tid:
            session.thread_id = tid
            return tid
    return str(getattr(session, "thread_id", "") or "")


# ---- 对话入口 ----

def effective_message_max_chars(rt: AppRuntime) -> int:
    """员工入口可用字数：按当前默认模型输入预算换算，并与滥用兜底取小。"""
    from oa_agent.runtime.context_budget import entry_max_chars
    from oa_agent.runtime.llm import resolve_model

    try:
        with rt.session() as db:
            cfg = resolve_model(db, rt.vault, rt.tenant_id)
            return entry_max_chars(cfg.params if cfg else None)
    except Exception:  # noqa: BLE001 — 解析模型失败时仍允许对话，用兜底上限
        return entry_max_chars(None)


def guard_message(rt: AppRuntime, session: ChatSession, message: str, client_msg_id: str,
                  attachment_ids: list[str] | None = None) -> None:
    if not message.strip() and not attachment_ids:
        raise AppError(422, "VALIDATION_ERROR", "消息不能为空")
    # 仅滥用兜底 / 模型窗口换算上限；超长内容在调用模型前按预算压缩，不在此用固定 500/2000 拒绝
    max_chars = effective_message_max_chars(rt)
    if message.strip() and len(message) > max_chars:
        raise AppError(422, "VALIDATION_ERROR", f"消息不能超过 {max_chars} 字")
    try:
        with rt.session() as db:
            if threads.get_owned(db, thread_id=session.thread_id, oa=session.oa) is None:
                raise AppError(404, "THREAD_NOT_FOUND", "会话不存")
    except AppError:
        raise
    except Exception:  # noqa: BLE001 —"库不可用时不挡对话（"touch 降级一致）；库可用则已删必 404
        log.exception("校验会话线程失败（不阻断）：thread=%s", session.thread_id)
    limit = int(setting(rt, "runtime", "chat_rate_limit_per_min"))
    minute = datetime.now(UTC).strftime("%Y%m%d%H%M")
    if rt.kv.current.incr(f"chat:rl:{session.oa}:{minute}", 60) > limit:
        raise AppError(429, "RATE_LIMITED", "发送太频繁，请稍后再试")
    if not rt.kv.current.set_nx(f"chat:msg:{session.oa}:{client_msg_id}", "1",
                                int(setting(rt, "chat", "message_dedupe_seconds"))):
        raise AppError(409, "DUPLICATE_MESSAGE", "该消息已提交，请勿重复发")


def _bind_message_attachments(
    rt: AppRuntime, session: ChatSession, attachment_ids: list[str] | None,
) -> list[str]:
    """把本轮上传标记为已入消息；队列入队与同步发送共用，避免漏绑。"""
    ids = [fid for fid in (attachment_ids or []) if fid]
    if not ids:
        return []
    from oa_agent.chat.attachment_files import bind_uploads

    with rt.session() as db:
        bind_uploads(
            db,
            tenant_id=rt.tenant_id,
            oa=session.oa,
            thread_id=session.thread_id,
            file_ids=ids,
        )
    return ids


def handle_message(rt: AppRuntime, session: ChatSession, message: str, correlation_id: str,
                   session_key: str = "", on_delta: Callable[[str], None] | None = None,
                   on_progress: Callable[[dict], None] | None = None,
                   attachment_ids: list[str] | None = None,
                   on_subagent_delta: Callable[[dict], None] | None = None) -> dict:
    """on_delta：回复正文增量；on_progress：RunProgress；on_subagent_delta：子 Agent 思考增量。"""
    ids = _bind_message_attachments(rt, session, attachment_ids)
    _supersede_waiting(rt, session)
    return start_run(
        rt,
        session,
        message,
        correlation_id,
        session_key=session_key,
        on_delta=on_delta,
        on_progress=on_progress,
        attachment_ids=ids,
        on_subagent_delta=on_subagent_delta,
    )


def attach_progress(rt: AppRuntime, rec: RunRecorder, on_progress: Callable[[dict], None] | None = None) -> None:
    """把员工进度挂到记录器。已有快照会灌入；进行中的投影不重置。"""
    if rec.progress is not None:
        return
    ttl = int(setting(rt, "chat", "run_context_ttl_hours")) * 3600
    bind_progress(rec, rt.kv.current, ttl, on_progress)


def _supersede_waiting(rt: AppRuntime, session: ChatSession) -> None:
    """同一会话线程发新消息时，仍在等待人工的旧运行作废（其 Checkpoint 将被新运行覆盖，无法再恢复）"""
    engine = rt.engine
    try:
        with rt.session() as db:
            waiting = db.scalars(sa.select(Run).where(Run.tenant_id == rt.tenant_id,
                                                      Run.thread_id == session.thread_id,
                                                      Run.run_status == WAITING_HUMAN)).all()
        for run in waiting:
            with rt.session() as db, db.begin():
                engine.runs.transition(run.run_id, WAITING_HUMAN, CANCELLED, db=db, ended_at=utcnow(),
                                       error_code="RUN_SUPERSEDED", error_summary="员工发起了新的请")
                InterventionService.cancel_open_for_run(db, run.run_id, f"employee:{session.oa}", "员工发起了新的请")
            rec = engine.recorder_for_run(run)
            attach_progress(rt, rec)
            rec.event("run_superseded", status=CANCELLED, operator_id=f"employee:{session.oa}")
            rec.event("run_end", status=CANCELLED, error_code="RUN_SUPERSEDED")
    except (SQLAlchemyError, StaleState):
        log.exception("作废等待中的旧运行失败：thread=%s", session.thread_id)


def _queue_enabled(rt: AppRuntime) -> bool:
    """多实例角色或已挂 RunWorker 时走入队；裸单测（无 bus）保持同步执行。"""
    if getattr(rt, "run_queue", None) is None or getattr(rt, "run_stream", None) is None:
        return False
    from oa_agent.runtime.roles import AgentRole, current_role

    role = current_role()
    if role in (AgentRole.API, AgentRole.WORKER, AgentRole.WECOM):
        return True
    return getattr(rt, "run_worker", None) is not None


def enqueue_run(rt: AppRuntime, session: ChatSession, message: str, correlation_id: str, *, session_key: str,
                run_id: str | None = None, parent_run_id: str | None = None, operator: str | None = None,
                attachment_ids: list[str] | None = None) -> dict:
    """创建 queued run 并入 Redis/Memory 队列；不在此进程执行 graph。"""
    from oa_agent.runtime.run_queue import enqueue, queue_position
    from oa_agent.runtime.run_stream import publish

    # Web SSE / 企微队列路径会直接入队，必须在此绑定；与 handle_message 重复调用时幂等
    ids = _bind_message_attachments(rt, session, attachment_ids)
    engine = rt.engine
    release = current_release(rt)
    domains = multi_agent.domains_from_config(release.config)
    domain = multi_agent.pick_domain(message, domains)
    rec = RunRecorder(run_id=run_id or new_run_id(), thread_id=session.thread_id, oa=session.oa,
                      correlation_id=correlation_id, sink=engine.sink)
    attach_progress(rt, rec, None)
    tracked = engine.runs.start(
        rec, channel=session.channel, agent_id=travel_query.AGENT_ID,
        workflow_id=travel_query.WORKFLOW_ID, workflow_version=travel_query.WORKFLOW_VERSION,
        business_type=travel_query.BUSINESS_TYPE, config_release_id=release.release_id,
        parent_run_id=parent_run_id, message=message, promote_running=False,
    )
    rec.event("route_decision", status=QUEUED, metadata={
        "domain": domain.name,
        "rule": "keyword" if domain.name != multi_agent.GENERAL_DOMAIN else "default_general",
        "clarify": False,
    })
    attachment_data = _attachment_message_data(rt, ids)
    if ids:
        _stamp_upload_run_ids(rt, file_ids=ids, run_id=rec.run_id, oa=session.oa,
                              thread_id=session.thread_id)
    conversation.record_user(
        rt.session, rec, session.channel, message,
        data={"attachments": attachment_data} if attachment_data else None,
    )
    try:
        with rt.session() as db, db.begin():
            threads.touch_on_user_message(
                db, thread_id=session.thread_id, oa=session.oa,
                channel=session.channel or "", user_text=message,
            )
    except AppError:
        raise
    except Exception:  # noqa: BLE001
        log.exception("更新线程元数据失败：thread=%s", session.thread_id)
    if operator:
        rec.event("operator_retry", status=QUEUED, operator_id=operator, metadata={"parent_run_id": parent_run_id})
    if session_key:
        try:
            remember_run(
                rt, rec.run_id, session_key=session_key, oa=session.oa, thread_id=session.thread_id,
                channel=session.channel, message=message, attachment_ids=ids,
                correlation_id=correlation_id, parent_run_id=parent_run_id, operator=operator,
            )
        except Exception:  # noqa: BLE001
            log.exception("保存运行上下文失败：%s", rec.run_id)
    queue = rt.run_queue
    stream = rt.run_stream
    enqueue(queue, rec.run_id, {"channel": session.channel or "web"})
    pos = queue_position(queue, rec.run_id) or 1
    publish(stream, rec.run_id, "progress", {
        "phase": "queued", "progress": 5, "current_label": "任务排队中…",
        "queue_position": pos,
    })
    return {"run_id": rec.run_id, "tracked": tracked, "queue_position": pos}


def execute_run(rt: AppRuntime, run_id: str, _meta: dict | None = None) -> dict:
    """Worker：从上下文恢复会话并执行 graph；delta / progress / subagent_delta 写入 run_stream。"""
    from oa_agent.runtime.run_stream import publish
    engine = rt.engine
    stream = rt.run_stream
    with rt.session() as db:
        run = db.scalar(sa.select(Run).where(Run.run_id == run_id, Run.tenant_id == rt.tenant_id))
    if run is None:
        raise AppError(404, "RUN_NOT_FOUND", "运行不存在")
    session, ctx, reason = employee_session(rt, run)
    if session is None or ctx is None:
        publish(stream, run_id, "error", {"code": "SESSION_EXPIRED", "message": reason or "会话不可用"})
        raise AppError(401, "SESSION_EXPIRED", reason or "会话不可用")
    # 关键：KV 里的 live session.thread_id 可能已切到其它会话；Checkpoint 必须用本 run 的线程
    thread_id = pin_session_thread(
        session,
        run_thread_id=run.thread_id,
        ctx_thread_id=str(ctx.get("thread_id") or ""),
    )
    message = str(ctx.get("message") or "")
    attachment_ids = list(ctx.get("attachment_ids") or [])
    correlation_id = str(ctx.get("correlation_id") or run_id)
    release = current_release(rt)
    domains = multi_agent.domains_from_config(release.config)
    domain = multi_agent.pick_domain(message, domains)
    rec = RunRecorder(
        run_id=run_id, thread_id=thread_id, oa=run.oa,
        correlation_id=correlation_id, sink=engine.sink,
    )
    rec.started_at = run.started_at
    rec.snapshot = {"run_status": run.run_status}

    def on_delta(piece: str) -> None:
        publish(stream, run_id, "delta", {"text": piece})

    def on_progress(snap: dict) -> None:
        publish(stream, run_id, "progress", snap)

    def on_subagent_delta(payload: dict) -> None:
        publish(stream, run_id, "subagent_delta", payload)

    attach_progress(rt, rec, on_progress)
    try:
        if run.run_status == QUEUED:
            engine.runs.transition(run_id, QUEUED, RUNNING)
    except StaleState:
        log.warning("run %s 状态已非 queued，继续尝试执行", run_id)
    tracked = True
    return _drive(
        rt, rec, session, release.config, tracked,
        lambda c: engine.invoke(c, message, thread_id, attachment_ids=attachment_ids),
        check=True, on_delta=on_delta, domain=domain, message=message,
        on_subagent_delta=on_subagent_delta,
    )


def _wait_run_result(rt: AppRuntime, run_id: str, *, timeout_sec: float = 600.0) -> dict:
    from oa_agent.runtime.run_stream import subscribe

    deadline = time.time() + timeout_sec
    for event, data in subscribe(rt.run_stream, run_id, heartbeat_sec=15):
        if time.time() > deadline:
            break
        if event == "done" and isinstance(data, dict):
            return data
        if event == "error" and isinstance(data, dict):
            return {
                "run_id": run_id, "status": "failed",
                "reply": {"type": "error", "content": data.get("message") or "处理失败",
                          "data": None, "error_code": data.get("code") or "INTERNAL_ERROR"},
                "observability": "degraded",
            }
    cached = load_reply(rt, run_id)
    if cached is not None:
        return {"run_id": run_id, "status": "succeeded", "reply": cached, "observability": "ok"}
    raise AppError(504, "RUN_TIMEOUT", "等待运行结果超时")


def start_run(rt: AppRuntime, session: ChatSession, message: str, correlation_id: str, *, session_key: str,
              run_id: str | None = None, parent_run_id: str | None = None, operator: str | None = None,
              on_delta: Callable[[str], None] | None = None,
              on_progress: Callable[[dict], None] | None = None,
              attachment_ids: list[str] | None = None,
              on_subagent_delta: Callable[[dict], None] | None = None) -> dict:
    if _queue_enabled(rt):
        info = enqueue_run(
            rt, session, message, correlation_id, session_key=session_key, run_id=run_id,
            parent_run_id=parent_run_id, operator=operator, attachment_ids=attachment_ids,
        )
        return _wait_run_result(rt, info["run_id"])

    # 同步路径（含管理员 retry）也要绑定；与 handle_message 重复调用时幂等
    ids = _bind_message_attachments(rt, session, attachment_ids)
    engine = rt.engine
    release = current_release(rt)
    domains = multi_agent.domains_from_config(release.config)
    domain = multi_agent.pick_domain(message, domains)
    rec = RunRecorder(run_id=run_id or new_run_id(), thread_id=session.thread_id, oa=session.oa,
                      correlation_id=correlation_id, sink=engine.sink)
    # 员工进度：KV 持久化 + 可选 SSE 回调（投影失败不挡主流程）
    attach_progress(rt, rec, on_progress)
    tracked = engine.runs.start(rec, channel=session.channel, agent_id=travel_query.AGENT_ID,
                                workflow_id=travel_query.WORKFLOW_ID, workflow_version=travel_query.WORKFLOW_VERSION,
                                business_type=travel_query.BUSINESS_TYPE, config_release_id=release.release_id,
                                parent_run_id=parent_run_id, message=message)
    rec.event("route_decision", status=RUNNING, metadata={
        "domain": domain.name,
        "rule": "keyword" if domain.name != multi_agent.GENERAL_DOMAIN else "default_general",
        "clarify": False,
    })
    attachment_data = _attachment_message_data(rt, ids)
    if ids:
        _stamp_upload_run_ids(rt, file_ids=ids, run_id=rec.run_id, oa=session.oa,
                              thread_id=session.thread_id)
    conversation.record_user(
        rt.session,
        rec,
        session.channel,
        message,
        data={"attachments": attachment_data} if attachment_data else None,
    )
    try:
        with rt.session() as db, db.begin():
            threads.touch_on_user_message(
                db,
                thread_id=session.thread_id,
                oa=session.oa,
                channel=session.channel or "",
                user_text=message,
            )
    except AppError:
        raise  # "THREAD_NOT_FOUND（已"非本人）；勿"DB 故障混吞
    except Exception:  # noqa: BLE001 —"线程元数据失败不挡对"
        log.exception("更新线程元数据失败：thread=%s", session.thread_id)
    if operator:
        rec.event("operator_retry", status=RUNNING, operator_id=operator, metadata={"parent_run_id": parent_run_id})
    if session_key:
        try:
            remember_run(rt, rec.run_id, session_key=session_key, oa=session.oa, thread_id=session.thread_id,
                         channel=session.channel, message=message, attachment_ids=ids,
                         correlation_id=correlation_id, parent_run_id=parent_run_id, operator=operator)
        except Exception:  # noqa: BLE001 —"只影响之后能否恢"重试，不影响本次对话
            log.exception("保存运行上下文失败：%s", rec.run_id)
    # 同步路径也钉死入队时的 thread，防止后台线程执行期间 session 被其它请求改写
    thread_id = pin_session_thread(session, run_thread_id=rec.thread_id)
    return _drive(rt, rec, session, release.config, tracked,
                  lambda ctx: engine.invoke(ctx, message, thread_id, attachment_ids=ids), check=True, on_delta=on_delta,
                  domain=domain, message=message, on_subagent_delta=on_subagent_delta)


def _attachment_message_data(rt: AppRuntime, file_ids: list[str]) -> list[dict]:
    ids = [fid for fid in file_ids if fid]
    if not ids:
        return []
    try:
        with rt.session() as db:
            rows = db.scalars(
                sa.select(ExportFile).where(
                    ExportFile.tenant_id == rt.tenant_id,
                    ExportFile.file_id.in_(ids),
                )
            ).all()
    except SQLAlchemyError:
        log.exception("读取附件元数据失败")
        return []
    by_id = {row.file_id: row for row in rows}
    out: list[dict] = []
    for fid in ids:
        row = by_id.get(fid)
        if row is None:
            continue
        out.append({
            "file_id": row.file_id,
            "filename": row.filename,
            "size_bytes": row.size_bytes,
            "media_kind": row.media_kind,
        })
    return out


def _stamp_upload_run_ids(
    rt: AppRuntime,
    *,
    file_ids: list[str],
    run_id: str,
    oa: str,
    thread_id: str,
) -> None:
    ids = [fid for fid in file_ids if fid]
    if not ids:
        return
    try:
        with rt.session() as db, db.begin():
            rows = db.scalars(
                sa.select(ExportFile).where(
                    ExportFile.tenant_id == rt.tenant_id,
                    ExportFile.file_id.in_(ids),
                    ExportFile.oa == oa,
                    ExportFile.thread_id == thread_id,
                    ExportFile.origin == "upload",
                )
            ).all()
            for row in rows:
                row.run_id = run_id
    except SQLAlchemyError:
        log.exception("回写附件 run_id 失败：run=%s", run_id)


def _load_long_term_memory(rt: AppRuntime, oa: str) -> str:
    from oa_agent.chat import memory_store as ms

    try:
        with rt.session() as db:
            rows, _ = ms.list_active(db, tenant_id=rt.tenant_id, oa=oa, limit=ms.ACTIVE_MAX, offset=0)
            return ms.format_injection(rows)
    except SQLAlchemyError:
        log.exception("加载员工长期记忆失败：oa=%s", oa)
        return ""


def _session_principal_id(session: ChatSession) -> str:
    """会话主体 id；缺省与 oa 相同（兼容测试桩等无 principal_id 的对象）。"""
    return getattr(session, "principal_id", None) or session.oa


def _authorization_for_tool(session: ChatSession, connector_id: str | None = None) -> str:
    """按 Tool upstream/connector 取会话凭证；非 office 缺票不回落 office_token。"""
    cid = (connector_id or DEFAULT_UPSTREAM).strip() or DEFAULT_UPSTREAM
    getter = getattr(session, "get_authorization", None)
    if callable(getter):
        auth = getter(cid)
        if auth:
            return auth
    elif cid == DEFAULT_UPSTREAM:
        auth = getattr(session, "office_token", None) or ""
        if auth:
            return auth
    raise AppError(401, "CONNECTOR_CREDENTIAL_MISSING", f"会话缺少连接器凭证：{cid}")


def _identity_from_session(session: ChatSession, connector_id: str | None = None) -> Identity:
    """从会话构造 Identity；默认 connector=office，credentials 一并带入供按 Tool 选票。"""
    cid = (connector_id or DEFAULT_UPSTREAM).strip() or DEFAULT_UPSTREAM
    creds = dict(getattr(session, "credentials", None) or {})
    return Identity(
        oa=session.oa,
        authorization=_authorization_for_tool(session, cid),
        principal_id=_session_principal_id(session),
        credentials=creds,
    )


def _identity_for_run(session: ChatSession, rec: RunRecorder) -> Identity:
    """跑图时写入当前 thread/run，供导出登记追溯；缺则保持 None。"""
    # 优先 recorder（入队时钉死），避免 session 已被切到其它会话
    thread_id = getattr(rec, "thread_id", None) or getattr(session, "thread_id", None) or None
    return replace(
        _identity_from_session(session),
        thread_id=thread_id,
        run_id=getattr(rec, "run_id", None) or None,
    )


def _build_write_context(rt: AppRuntime, rec: RunRecorder, session: ChatSession) -> travel_reimburse_submit.WriteRunContext:
    return travel_reimburse_submit.WriteRunContext(
        recorder=rec,
        identity=_identity_for_run(session, rec),
        read_executor=ToolExecutor(
            rt.engine.live_registry, tool_clients(rt),
            int(setting(rt, "oa", "tool_remark_max_chars")),
            mcp_client=get_mcp_client(rt),
            builtin_runtime=build_builtin_runtime(rt),
            hub=tool_connectors(rt),
            gateway_secret=load_settings(rt, "oa").get("gateway_secret"),
            assertion_hmac_secret=load_settings(rt, "oa").get("assertion_hmac_secret"),
        ),
        write_executor=WriteToolExecutor(tool_clients(rt)),
        runs=rt.engine.runs,
        tenant_id=rt.tenant_id,
        session_factory=rt.session,
    )


def _runtime_routing_defaults(rt: AppRuntime) -> dict:
    from oa_agent.executor.tool_routing import ROUTING_KEYS

    raw = load_settings(rt, "runtime")
    return {k: raw[k] for k in ROUTING_KEYS if k in raw and raw[k] is not None}


def _recent_tool_names(rt: AppRuntime, thread_id: str | None, limit: int = 8) -> list[str]:
    """本线程最近成功调用过的 Tool 名（供 retrieve_must_include_recent）。"""
    if not thread_id:
        return []
    from oa_agent.db.models import RunEvent

    try:
        with rt.session() as db:
            run_ids = list(db.scalars(
                sa.select(Run.run_id).where(Run.tenant_id == rt.tenant_id, Run.thread_id == thread_id)
                .order_by(Run.started_at.desc()).limit(20)
            ).all())
            if not run_ids:
                return []
            rows = db.execute(
                sa.select(RunEvent.tool_name).where(
                    RunEvent.run_id.in_(run_ids),
                    RunEvent.event_type == "tool_call_end",
                    RunEvent.status == "ok",
                    RunEvent.tool_name.is_not(None),
                ).order_by(RunEvent.id.desc()).limit(limit * 3)
            ).all()
        out: list[str] = []
        for (name,) in rows:
            if name and name not in out:
                out.append(name)
            if len(out) >= limit:
                break
        return out
    except SQLAlchemyError:
        log.exception("读取线程最近 Tool 失败：thread=%s", thread_id)
        return []


def _load_skill_packs(rt: AppRuntime, oa: str):
    """启用包元数据（L1）；不预读 SKILL.md 全文（DSH：正文由 builtin.skill 按需加载）。"""
    from oa_agent.skills import service as skill_packs

    try:
        with rt.session() as db:
            return skill_packs.enabled_packs_for(db, tenant_id=rt.tenant_id, oa=oa)
    except Exception:  # noqa: BLE001
        log.exception("加载 Agent Skill 包失败 oa=%s", oa)
        return []


_SLASH_SKILL_RE = re.compile(r"(?<!\S)/([a-z0-9]+(?:-[a-z0-9]+)*)(?!\S)")


def resolve_slash_skill_injection(rt: AppRuntime, oa: str, message: str) -> str:
    """DSH user-explicit：消息中的 /name 直注 user-invocable 包正文。"""
    from oa_agent.skills import service as skill_packs

    packs = _load_skill_packs(rt, oa)
    if not packs or not _SLASH_SKILL_RE.search(message or ""):
        return ""
    try:
        with rt.session() as db, db.begin():
            return skill_packs.resolve_slash_skills(
                db,
                data_dir=rt.settings.data_dir,
                packs=packs,
                message=message or "",
            )
    except Exception:  # noqa: BLE001
        log.exception("slash 加载 Skill 失败 oa=%s", oa)
        return ""


def skill_pack_menu(rt: AppRuntime, *, oa: str) -> list[dict]:
    packs = _load_skill_packs(rt, oa)
    return [{
        "name": p.name,
        "display_name": p.display_name,
        "description": p.description,
        "kind": p.kind,
        "origin": p.origin,
        "invoke_count": p.invoke_count,
    } for p in packs]


def _build_context(rt: AppRuntime, rec: RunRecorder, session: ChatSession, config: dict,
                   on_delta: Callable[[str], None] | None = None,
                   domain: DomainSpec | None = None,
                   *,
                   message: str = "",
                   on_subagent_delta: Callable[[dict], None] | None = None) -> travel_query.RunContext:
    runtime_routing = _runtime_routing_defaults(rt)
    # 对话路径禁止 skills=None：None 会让 RunContext.tools() 暴露全注册表。空列表表示没有可见 Skill。
    skills = visible_skills_for(rt, session.oa, office_token=session.office_token)
    if skills is None:
        skills = []
    skill_packs = _load_skill_packs(rt, session.oa)
    forced_skill = resolve_slash_skill_injection(rt, session.oa, message) if message else ""
    cfg = dict(config)
    domain_name = None
    if domain is not None:
        domain_name = domain.name
        skills = multi_agent.filter_skills(skills, domain)
        if skills is None:
            skills = []
        if domain.system_extra:
            extra = (cfg.get("chat_instructions") or "").strip()
            cfg["chat_instructions"] = (extra + "\n" + domain.system_extra).strip() if extra else domain.system_extra
    model = _model(rt, cfg)
    router_pairs = _router_model_pairs(rt, cfg, runtime_routing)
    page_l1_pairs = _page_l1_model_pairs(rt, cfg, runtime_routing)
    # 构图/历史/导出一律跟 run 线程，不跟员工当前点开的会话
    thread_id = pin_session_thread(
        session,
        run_thread_id=getattr(rec, "thread_id", None),
        rec_thread_id=getattr(rec, "thread_id", None),
    )
    return travel_query.RunContext(
        on_delta=on_delta,
        on_subagent_delta=on_subagent_delta,
        recorder=rec,
        identity=_identity_for_run(session, rec),
        executor=ToolExecutor(
            rt.engine.live_registry, tool_clients(rt),
            int(setting(rt, "oa", "tool_remark_max_chars")),
            mcp_client=get_mcp_client(rt),
            builtin_runtime=build_builtin_runtime(rt),
            hub=tool_connectors(rt),
            gateway_secret=load_settings(rt, "oa").get("gateway_secret"),
            assertion_hmac_secret=load_settings(rt, "oa").get("assertion_hmac_secret"),
        ),
        today=datetime.now(CHINA_TZ).date(),
        model=model,
        model_pairs=_pairs_for(model, _model_pairs(rt, cfg)),
        router_model=router_pairs[0] if router_pairs else None,
        router_model_pairs=router_pairs,
        page_l1_model_pairs=page_l1_pairs,
        config=cfg,
        skills=skills,
        skill_packs=skill_packs,
        forced_skill_content=forced_skill,
        long_term_memory=_load_long_term_memory(rt, session.oa),
        tenant_id=rt.tenant_id,
        thread_id=thread_id,
        data_dir=rt.settings.data_dir,
        session_factory=rt.session,
        domain=domain_name,
        runtime_routing=runtime_routing,
        recent_tool_names=_recent_tool_names(rt, thread_id),
        rule_tool_map=dict(FALLBACK_RULE_TOOLS),
        subagents=SubAgentRegistry(str(getattr(rec, "run_id", "") or "run")),
    )


def _drive(rt: AppRuntime, rec: RunRecorder, session: ChatSession, config: dict, tracked: bool,
           call: Callable[[travel_query.RunContext], dict], check: bool = False,
           on_delta: Callable[[str], None] | None = None,
           domain: DomainSpec | None = None,
           *,
           message: str = "",
           on_subagent_delta: Callable[[dict], None] | None = None) -> dict:
    engine = rt.engine
    try:
        try:
            ctx = _build_context(
                rt, rec, session, config, on_delta, domain=domain, message=message,
                on_subagent_delta=on_subagent_delta,
            )
            if check and (ctx.model is None or not chat_enabled(config)):
                check_skills(rt)  # 能聊天时没有可用 Skill 也照常对话，只是不能查询
            state = call(ctx)
        finally:
            conversation.flush_model_calls(rt.session, rec)
    except RunCancelled:
        final = engine.runs.finish(rec, CANCELLED, error_code="RUN_CANCELLED", error_summary="管理员取消了运行")
        return _error_reply(rt, rec, "RUN_CANCELLED", "", tracked, final)
    except (ToolError, AppError) as exc:
        code = getattr(exc, "code", "RUN_FAILED")
        # 可回灌的工具错误应在图内转 observation；若仍冒泡到此，对员工用业务友好文案
        final = engine.runs.finish(rec, FAILED, error_code=code, error_summary=exc.message)
        return _error_reply(
            rt, rec, code, exc.message, tracked, final,
            getattr(exc, "user_message", ""),
            getattr(exc, "http_status", None),
        )
    except Exception as exc:  # noqa: BLE001
        from oa_agent.runtime.llm import DecisionRepairExhausted, ModelCallError

        # 协议/模型输出问题：审计记内部原因，员工只看友好说明（非 type:error 红条）
        if isinstance(exc, (DecisionRepairExhausted, ModelCallError)):
            log.warning("运行 %s 模型决策失败（已对员工脱敏）：%s", rec.run_id, exc)
            final = engine.runs.finish(
                rec, SUCCEEDED, error_code=None, error_summary=f"{type(exc).__name__}: {exc}",
            )
            reply = {
                "type": "markdown",
                "content": "暂时没理解清楚你的需求，请换个说法再试一次。",
                "data": None,
            }
            store_reply(rt, rec.run_id, reply)
            return _result(rec, final, reply, tracked)
        log.exception("运行 %s 失败", rec.run_id)
        final = engine.runs.finish(rec, FAILED, error_code="RUN_FAILED", error_summary=f"{type(exc).__name__}: {exc}")
        return _error_reply(rt, rec, "RUN_FAILED", str(exc), tracked, final)

    interrupts = state.get("__interrupt__")
    if interrupts:
        value = interrupts[0].value or {}
        if value.get("kind") == "user_confirm":
            return _await_confirmation(rt, rec, value, tracked)
        return _handoff(rt, rec, value, tracked)

    reply = state.get("reply") or {"type": "text", "content": "", "data": None}
    # 个人 Skill 确认卡：进入 waiting_confirmation，不落终态
    if reply.get("type") == "confirmation_pending":
        data = reply.get("data") or {}
        if data.get("confirm_kind") == "skill_pack" or data.get("task_id"):
            return _await_skill_confirmation(rt, rec, reply, tracked)
    spec = engine.registry.get(state.get("tool") or "")
    detail_id = (state.get("params") or {}).get("id") if spec is not None and spec.result_kind == "object" else None
    terminal = WAITING_INPUT if state.get("intent") == travel_query.ASK else SUCCEEDED
    final = engine.runs.finish(rec, terminal, business_record_id=str(detail_id) if detail_id else None)
    if final not in (SUCCEEDED, WAITING_INPUT):
        reply = {"type": "error", "content": text(rt, "run_cancelled") if final == CANCELLED
                 else text(rt, "upstream_unavailable"), "data": None, "error_code": final.upper()}
    store_reply(rt, rec.run_id, reply)
    return _result(rec, final, reply, tracked)


def start_travel_reimburse_submit(rt: AppRuntime, session: ChatSession, expense_id: int, correlation_id: str,
                                  *, session_key: str = "") -> dict:
    """固定写 Workflow 入口（O2）；write_workflows_enabled 关时拒绝。"""
    if not write_workflows_enabled(rt):
        raise AppError(503, "WRITE_WORKFLOWS_DISABLED", "写操作 Workflow 未启用，请联系管理员。")
    if not isinstance(expense_id, int) or expense_id < 1:
        raise AppError(422, "VALIDATION_ERROR", "请提供有效的行程报销单号")
    engine = rt.engine
    release = current_release(rt)
    rec = RunRecorder(run_id=new_run_id(), thread_id=session.thread_id, oa=session.oa,
                      correlation_id=correlation_id, sink=engine.sink)
    tracked = engine.runs.start(
        rec, channel=session.channel, agent_id=travel_query.AGENT_ID,
        workflow_id=travel_reimburse_submit.WORKFLOW_ID,
        workflow_version=travel_reimburse_submit.WORKFLOW_VERSION,
        business_type=travel_reimburse_submit.BUSINESS_TYPE, config_release_id=release.release_id,
        message=f"submit_travel_expense:{expense_id}",
    )
    if session_key:
        try:
            remember_run(rt, rec.run_id, session_key=session_key, oa=session.oa, thread_id=session.thread_id,
                         channel=session.channel, message=f"submit:{expense_id}")
        except Exception:  # noqa: BLE001
            log.exception("保存运行上下文失败：%s", rec.run_id)
    return _drive_write(rt, rec, session, expense_id, tracked)


def _drive_write(rt: AppRuntime, rec: RunRecorder, session: ChatSession, expense_id: int, tracked: bool) -> dict:
    engine = rt.engine
    try:
        ctx = _build_write_context(rt, rec, session)
        state = engine.invoke_write(ctx, expense_id, session.thread_id)
    except (ToolError, AppError) as exc:
        code = getattr(exc, "code", "RUN_FAILED")
        final = engine.runs.finish(rec, FAILED, error_code=code, error_summary=exc.message)
        return _error_reply(
            rt, rec, code, exc.message, tracked, final,
            getattr(exc, "user_message", ""),
            getattr(exc, "http_status", None),
        )
    except Exception as exc:  # noqa: BLE001
        log.exception("写 Workflow 运行 %s 失败", rec.run_id)
        final = engine.runs.finish(rec, FAILED, error_code="RUN_FAILED", error_summary=f"{type(exc).__name__}: {exc}")
        return _error_reply(rt, rec, "RUN_FAILED", "", tracked, final)

    interrupts = state.get("__interrupt__")
    if interrupts:
        value = interrupts[0].value or {}
        if value.get("kind") == "user_confirm":
            return _await_confirmation(rt, rec, value, tracked)
    reply = state.get("reply") or {"type": "text", "content": "", "data": None}
    final = engine.runs.finish(rec, SUCCEEDED)
    store_reply(rt, rec.run_id, reply)
    return _result(rec, final, reply, tracked)


def confirm_write(
    rt: AppRuntime,
    session: ChatSession,
    task_id: str,
    token: str,
    correlation_id: str,
    *,
    decision: str = "confirm",
) -> dict:
    """员工凭令牌确认写操作。

    - 行程报销等：verify 后 resume 固定 Workflow 图
    - 个人 Skill：verify 后 create/update 落盘（无 interrupt）
    """
    engine = rt.engine
    with rt.session() as db:
        task = db.scalar(sa.select(InterventionTask).where(
            InterventionTask.tenant_id == rt.tenant_id, InterventionTask.task_id == task_id))
        if task is None or task.kind != USER_CONFIRM:
            raise AppError(404, "CONFIRMATION_NOT_FOUND", "确认请求不存在")
        run = db.scalar(sa.select(Run).where(Run.run_id == task.run_id))
        bound_payload = confirmation.payload_from_binding(task)
    if run is None or run.oa != session.oa:
        raise AppError(404, "NOT_FOUND", "记录不存在")
    if run.run_status != WAITING_CONFIRMATION:
        raise AppError(409, "CONFIRMATION_NOT_PENDING", "该确认已处理或运行状态不可确认")

    # Skill 确认：payload 在 binding 内，不依赖 LangGraph interrupt
    if isinstance(bound_payload, dict) and bound_payload.get("kind") == "skill_pack":
        return _confirm_skill_pack(
            rt, session, run, task_id, token, bound_payload, correlation_id, decision=decision,
        )

    interrupt_value = engine.pending_interrupt(run.thread_id, run.run_id)
    if interrupt_value is None or interrupt_value.get("task_id") != task_id:
        raise AppError(409, "CONFIRMATION_NOT_RESUMABLE", "无法恢复确认流程，请重新发起")
    payload = interrupt_value.get("payload") or {}
    is_agent_plan = (
        interrupt_value.get("confirm_kind") == "agent_plan"
        or (isinstance(payload, dict) and payload.get("kind") == "agent_plan")
    )
    # 确认恢复必须回到原 run 线程，不能用员工当前点开的会话
    pin_session_thread(session, run_thread_id=run.thread_id)
    if decision == "reject":
        try:
            with rt.session() as db, db.begin():
                confirmation.verify_and_consume(
                    db, task_id=task_id, token=token, oa=session.oa, payload=payload, result="rejected",
                )
                engine.runs.transition(run.run_id, WAITING_CONFIRMATION, RUNNING, db=db)
        except ConfirmationError as exc:
            raise AppError(400, exc.code, exc.message) from exc
        rec = engine.recorder_for_run(run, correlation_id)
        attach_progress(rt, rec)
        reply = {
            "type": "markdown",
            "content": "已取消本次计划确认，未执行工具。" if is_agent_plan else "已取消本次确认，未提交。",
            "data": None,
        }
        final = engine.runs.finish(rec, SUCCEEDED)
        store_reply(rt, rec.run_id, reply)
        return _result(rec, final, reply, True)
    try:
        with rt.session() as db, db.begin():
            confirmation.verify_and_consume(db, task_id=task_id, token=token, oa=session.oa, payload=payload)
            engine.runs.transition(run.run_id, WAITING_CONFIRMATION, RUNNING, db=db)
    except ConfirmationError as exc:
        raise AppError(400, exc.code, exc.message) from exc
    rec = engine.recorder_for_run(run, correlation_id)
    attach_progress(rt, rec)
    rec.event("employee_confirm", status=RUNNING, operator_id=f"employee:{session.oa}",
              metadata={"task_id": task_id, "confirm_kind": "agent_plan" if is_agent_plan else "write"})
    try:
        if is_agent_plan:
            release = release_for_run(rt, run)
            ctx = _build_context(
                rt, rec, session, release.config,
                message=str(payload.get("message_preview") or ""),
            )
            state = engine.resume(ctx, run.thread_id, {"confirmed": True})
        else:
            ctx = _build_write_context(rt, rec, session)
            state = engine.resume_write(ctx, run.thread_id, {"confirmed": True})
    except (ToolError, AppError) as exc:
        code = getattr(exc, "code", "RUN_FAILED")
        final = engine.runs.finish(rec, FAILED, error_code=code, error_summary=exc.message)
        return _error_reply(
            rt, rec, code, exc.message, True, final,
            getattr(exc, "user_message", ""),
            getattr(exc, "http_status", None),
        )
    except Exception as exc:  # noqa: BLE001
        log.exception("确认恢复失败 run=%s plan=%s", run.run_id, is_agent_plan)
        final = engine.runs.finish(rec, FAILED, error_code="RUN_FAILED", error_summary=f"{type(exc).__name__}: {exc}")
        return _error_reply(rt, rec, "RUN_FAILED", "", True, final)
    # 主图 resume 后仍可能再次 interrupt（嵌套确认极少见）
    interrupts = state.get("__interrupt__") if isinstance(state, dict) else None
    if interrupts:
        value = interrupts[0].value or {}
        if value.get("kind") == "user_confirm":
            return _await_confirmation(rt, rec, value, True)
    reply = state.get("reply") or {"type": "text", "content": "", "data": None}
    final = engine.runs.finish(rec, SUCCEEDED)
    store_reply(rt, rec.run_id, reply)
    return _result(rec, final, reply, True)


def _await_skill_confirmation(rt: AppRuntime, rec: RunRecorder, reply: dict, tracked: bool) -> dict:
    """个人 Skill 确认卡：运行转入 waiting_confirmation，等待员工点确认。"""
    engine = rt.engine
    try:
        with rt.session() as db, db.begin():
            engine.runs.transition(rec.run_id, RUNNING, WAITING_CONFIRMATION, db=db)
    except Exception:  # noqa: BLE001
        log.exception("转入 Skill 确认态失败 run_id=%s", rec.run_id)
        raise
    store_reply(rt, rec.run_id, reply)
    return _result(rec, WAITING_CONFIRMATION, reply, tracked)


def _confirm_skill_pack(
    rt: AppRuntime,
    session: ChatSession,
    run: Run,
    task_id: str,
    token: str,
    payload: dict,
    correlation_id: str,
    *,
    decision: str = "confirm",
) -> dict:
    """确认或取消个人 Skill 落盘。"""
    from oa_agent.skills import service as skill_packs

    engine = rt.engine
    outcome = "confirmed" if decision != "reject" else "rejected"
    try:
        with rt.session() as db, db.begin():
            confirmation.verify_and_consume(
                db, task_id=task_id, token=token, oa=session.oa, payload=payload, result=outcome,
            )
            engine.runs.transition(run.run_id, WAITING_CONFIRMATION, RUNNING, db=db)
            applied = None
            if outcome == "confirmed":
                applied = skill_packs.apply_skill_pack_payload(
                    db,
                    tenant_id=rt.tenant_id,
                    oa=session.oa,
                    data_dir=rt.settings.data_dir,
                    payload=payload,
                )
    except ConfirmationError as exc:
        raise AppError(400, exc.code, exc.message) from exc
    except AppError:
        raise
    rec = engine.recorder_for_run(run, correlation_id)
    attach_progress(rt, rec)
    rec.event(
        "employee_confirm",
        status=RUNNING,
        operator_id=f"employee:{session.oa}",
        metadata={"task_id": task_id, "kind": "skill_pack", "decision": decision},
    )
    if outcome == "rejected":
        reply = {
            "type": "markdown",
            "content": "已取消，个人 Skill 未写入。",
            "data": {"confirm_kind": "skill_pack", "decision": "reject"},
        }
    else:
        action = (applied or {}).get("action") or payload.get("action")
        verb = "创建" if action == "create" else "更新"
        display = (applied or {}).get("display_name") or payload.get("name") or ""
        name = (applied or {}).get("name") or payload.get("name") or ""
        reply = {
            "type": "markdown",
            "content": f"已{verb}个人 Skill「{display}」（{name}），可在工作空间「我的 Skill」中查看与启停。",
            "data": {
                "confirm_kind": "skill_pack",
                "decision": "confirm",
                "skill": applied,
            },
        }
    final = engine.runs.finish(rec, SUCCEEDED)
    store_reply(rt, rec.run_id, reply)
    return _result(rec, final, reply, True)


def _await_confirmation(rt: AppRuntime, rec: RunRecorder, value: dict, tracked: bool) -> dict:
    engine = rt.engine
    try:
        with rt.session() as db, db.begin():
            engine.runs.transition(rec.run_id, RUNNING, WAITING_CONFIRMATION, db=db)
    except Exception:  # noqa: BLE001
        log.exception("转入确认态失败 run_id=%s", rec.run_id)
    preview = value.get("payload") or {}
    if isinstance(preview, dict) and preview.get("kind") == "agent_plan":
        content = str(preview.get("plan_text") or "请确认是否按计划执行。")
        confirm_kind = "agent_plan"
    else:
        lines = ["请确认是否提交以下行程报销："]
        if preview.get("expense_id") is not None:
            lines.append(f"原单号：{preview['expense_id']}")
        if preview.get("draft_id") is not None:
            lines.append(f"草稿号：{preview['draft_id']}")
        if preview.get("total_amount") is not None:
            lines.append(f"金额：{preview['total_amount']}")
        content = "\n".join(lines)
        confirm_kind = "write"
    reply = {
        "type": "confirmation_pending",
        "content": content,
        "data": {
            "task_id": value.get("task_id"),
            "token": value.get("token"),
            "expire_at": value.get("expire_at"),
            "preview": preview,
            "confirm_kind": confirm_kind,
            "plan_text": preview.get("plan_text") if isinstance(preview, dict) else None,
        },
    }
    conversation.record_reply(rt.session, rec.run_id, reply)
    return _result(rec, WAITING_CONFIRMATION, reply, tracked)


def _handoff(rt: AppRuntime, rec: RunRecorder, value: dict, tracked: bool) -> dict:
    engine = rt.engine
    code = value.get("error_code") or "UPSTREAM_UNAVAILABLE"
    summary = value.get("error_summary") or ""
    expire = int(setting(rt, "runtime", "intervention_expire_minutes") or DEFAULT_EXPIRE_MINUTES)
    try:
        task_id = engine.interventions.handoff(rec, node_name="human_handoff", error_code=code,
                                               error_summary=summary, expire_minutes=expire)
    except SQLAlchemyError:
        log.exception("创建介入任务失败（监控库不可用？），运行 %s 直接失败", rec.run_id)
        task_id = None
    if task_id is None:
        rec.failed_node = "call_tool"
        status = engine.runs.finish(rec, CANCELLED if _status(rt, rec.run_id) == CANCEL_REQUESTED else FAILED,
                                    error_code=code, error_summary=summary)
        return _error_reply(rt, rec, code, summary, tracked, status)
    reply = {"type": "pending", "content": text(rt, "handoff"), "data": None}
    conversation.record_reply(rt.session, rec.run_id, reply)
    return _result(rec, WAITING_HUMAN, reply, tracked)


def _status(rt: AppRuntime, run_id: str) -> str | None:
    try:
        with rt.session() as db:
            return db.scalar(sa.select(Run.run_status).where(Run.run_id == run_id))
    except SQLAlchemyError:
        return None


def _result(rec: RunRecorder, status: str, reply: dict, tracked: bool) -> dict:
    return {"run_id": rec.run_id, "thread_id": rec.thread_id, "run_status": status, "reply": reply,
            "tool_calls": rec.tool_call_count, "observability": "ok" if tracked else "degraded"}


_INTERNAL_ERROR_MARKERS = (
    "合法 JSON",
    "MODEL_OUTPUT",
    "DecisionRepair",
    "Traceback",
    "模型输出不是",
)


def _scrub_internal_error_text(content: str, fallback: str) -> str:
    """员工可见文案不得出现协议/堆栈类内部话术。"""
    text_out = content or ""
    if any(marker in text_out for marker in _INTERNAL_ERROR_MARKERS):
        return fallback
    return text_out


def user_reply_for(
    rt: AppRuntime,
    code: str,
    message: str = "",
    hint: str = "",
    http_status: int | None = None,
) -> dict:
    """hint：office-api 返回给员工的提示语（业务校验失败等），有则原样展示，比通用错误更有用"""
    soft = text(rt, "generic_failure").replace("{message}", "")
    mapped = employee_facing_error(code, hint=hint, http_status=http_status)
    if mapped:
        return {
            "type": "error",
            "content": _scrub_internal_error_text(mapped, soft),
            "data": None,
            "error_code": code,
        }
    if code == "ATTACHMENT_CORRUPT":
        return {
            "type": "error",
            "content": _scrub_internal_error_text(hint or message, soft),
            "data": None,
            "error_code": code,
        }
    # token 过期 / 上游「请登录」：统一文案与 error_code，企微可据此自动续期
    from oa_agent.integrations.open_oa import looks_like_login_hint

    login_hint = looks_like_login_hint(hint) or looks_like_login_hint(message)
    if code == "OFFICE_TOKEN_EXPIRED" or login_hint or http_status == 401:
        content = text(rt, "office_token_expired").replace("{message}", message)
        return {"type": "error", "content": content, "data": None, "error_code": "OFFICE_TOKEN_EXPIRED"}
    if hint:
        return {
            "type": "error",
            "content": _scrub_internal_error_text(f"业务系统提示：{hint}", soft),
            "data": None,
            "error_code": code,
        }
    # 模型协议类失败：对员工表现为可重试的友好说明，不暴露 JSON 协议细节
    if code in ("MODEL_OUTPUT_INVALID", "MODEL_CALL_FAILED", "RUN_FAILED") and any(
        marker in (message or "") for marker in _INTERNAL_ERROR_MARKERS
    ):
        return {
            "type": "markdown",
            "content": "暂时没处理完成，请换个说法再试一次。",
            "data": None,
            "error_code": None,
        }
    key = USER_MESSAGE_KEYS.get(code) or ("upstream_unavailable" if code.startswith("UPSTREAM") else "generic_failure")
    content = text(rt, key).replace("{message}", message)
    return {
        "type": "error",
        "content": _scrub_internal_error_text(content, soft),
        "data": None,
        "error_code": code,
    }


def _error_reply(rt: AppRuntime, rec: RunRecorder, code: str, message: str, tracked: bool,
                 status: str = FAILED, hint: str = "", http_status: int | None = None) -> dict:
    reply = user_reply_for(rt, code, message, hint, http_status)
    store_reply(rt, rec.run_id, reply)
    return _result(rec, status, reply, tracked)


# ---- 管理操作（权限、CSRF、幂等、审计由 API 层负责；这里只做状态与执行"----

def resume_run(rt: AppRuntime, run: Run, session: ChatSession, operator: str, correlation_id: str,
               decision: dict) -> dict:
    """waiting_human "running，从 Checkpoint 中断点继续（human_handoff 节点收到决定后回"call_tool）"""
    engine = rt.engine
    engine.runs.transition(run.run_id, WAITING_HUMAN, RUNNING, error_code=None, error_summary=None,
                           failed_node=None)
    rec = engine.recorder_for_run(run, correlation_id)
    attach_progress(rt, rec)
    rec.event("operator_resume", status=RUNNING, operator_id=operator, metadata=decision)
    release = release_for_run(rt, run)
    pin_session_thread(session, run_thread_id=run.thread_id, rec_thread_id=rec.thread_id)
    return _drive(rt, rec, session, release.config, True,
                  lambda ctx: engine.resume(ctx, run.thread_id, decision),
                  message="")


def terminate_run(rt: AppRuntime, run: Run, operator: str, reason: str, db) -> None:
    """waiting_human "failed(HUMAN_TERMINATED)，在调用方事务内执行（与审计同提交）"""
    rt.engine.runs.transition(run.run_id, WAITING_HUMAN, FAILED, db=db, ended_at=utcnow(),
                              error_code="HUMAN_TERMINATED", error_summary=f"管理员终止：{reason}")


def after_terminate(rt: AppRuntime, run: Run, operator: str, reason: str) -> None:
    rec = rt.engine.recorder_for_run(run)
    attach_progress(rt, rec)
    rec.event("operator_terminate", status=FAILED, operator_id=operator, metadata={"reason": reason})
    rec.event("run_end", status=FAILED, error_code="HUMAN_TERMINATED", error_summary=f"管理员终止：{reason}")
    store_reply(rt, run.run_id, user_reply_for(rt, "HUMAN_TERMINATED"))


def cancel_run(rt: AppRuntime, run: Run, db) -> str:
    """在调用方事务内改状态，返回目标状态；终态或已在取消中抛 409"""
    runs = rt.engine.runs
    now = utcnow()
    if run.run_status == RUNNING:
        runs.transition(run.run_id, RUNNING, CANCEL_REQUESTED, db=db)
        return CANCEL_REQUESTED
    if run.run_status == WAITING_HUMAN:
        runs.transition(run.run_id, WAITING_HUMAN, CANCELLED, db=db, ended_at=now, error_code="RUN_CANCELLED",
                        error_summary="管理员取消了运行")
        return CANCELLED
    if run.run_status == WAITING_CONFIRMATION:
        runs.transition(run.run_id, WAITING_CONFIRMATION, CANCEL_REQUESTED, db=db)
        runs.transition(run.run_id, CANCEL_REQUESTED, CANCELLED, db=db, ended_at=now, error_code="RUN_CANCELLED",
                        error_summary="管理员取消了运行")
        return CANCELLED
    if run.run_status in TERMINAL:
        raise AppError(409, "RUN_ALREADY_ENDED", f"运行已结束（{run.run_status}），无法取消")
    raise AppError(409, "RUN_CANCEL_PENDING", "运行已在取消")


def after_cancel(rt: AppRuntime, run: Run, status: str, operator: str, reason: str) -> None:
    engine = rt.engine
    if status == CANCEL_REQUESTED:
        engine.request_cancel(run.run_id)
    rec = engine.recorder_for_run(run)
    attach_progress(rt, rec)
    rec.event("operator_cancel", status=status, operator_id=operator, metadata={"reason": reason})
    if status == CANCELLED:
        rec.event("run_end", status=CANCELLED, error_code="RUN_CANCELLED", error_summary="管理员取消了运行")
        store_reply(rt, run.run_id, user_reply_for(rt, "RUN_CANCELLED"))


def retry_run(rt: AppRuntime, run: Run, session: ChatSession, ctx: dict, operator: str, correlation_id: str,
              new_run_id_: str) -> dict:
    """以原员工会话重新执行原消息，新运行记 parent_run_id。结果不推送到员工页面（员工侧需重新提问）"""
    # 保留原轮附件 id，避免重试时模型侧再次丢文件
    attachment_ids = list(ctx.get("attachment_ids") or [])
    return start_run(
        rt, session, ctx["message"], correlation_id, session_key=ctx["session_key"],
        run_id=new_run_id_, parent_run_id=run.run_id, operator=operator,
        attachment_ids=attachment_ids or None,
    )
