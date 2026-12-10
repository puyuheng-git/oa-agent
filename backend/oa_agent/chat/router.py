"""/v1/chat/*：员工对话（设计 §6.1、§12）。"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import queue
import threading
import time
from typing import Annotated, Literal
from urllib.parse import quote

import sqlalchemy as sa
from fastapi import APIRouter, Depends, File, Query, Request, UploadFile
from fastapi.encoders import jsonable_encoder
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field

from oa_agent.auth import chat_launch
from oa_agent.auth.chat_launch import ChatSession
from oa_agent.identity.employee_profile import upsert_employee_profile
from oa_agent.auth.rbac import request_meta
from oa_agent.chat.service import (
    chat_available, confirm_write, guard_message, handle_message, launch_policy, load_reply, load_settings,
    office_client, setting, skill_menu, start_workflow, user_reply_for, workflow_menu,
)
from oa_agent.chat import memory_store
from oa_agent.chat.document_filters import normalize_document_q, parse_document_created_from
from oa_agent.chat.threads import (
    create_thread,
    ensure_thread,
    get_owned,
    list_threads,
    patch_thread,
    pick_entry_thread,
    soft_delete,
    thread_view,
)
from oa_agent.db.models import ConversationMessage, ExportFile, Run
from oa_agent.errors import AppError
from oa_agent.observability.progress_store import load_progress
from oa_agent.runtime.run_service import TERMINAL
from oa_agent.runtime_state import get_runtime

log = logging.getLogger(__name__)
router = APIRouter(prefix="/v1/chat", tags=["chat"])


class LaunchIn(BaseModel):
    assertion: str = Field(min_length=10, max_length=4096)


class SessionIn(BaseModel):
    launch_code: str = Field(min_length=10, max_length=128)
    thread_id: str | None = Field(default=None, min_length=8, max_length=40)


class DevSessionIn(BaseModel):
    oa: str = Field(min_length=1, max_length=64)
    passphrase: str = Field(min_length=1, max_length=128)


class MessageIn(BaseModel):
    # 入口不再用固定 2000 字硬顶；滥用上限与 context_budget.FALLBACK_MAX_MESSAGE_CHARS 对齐
    message: str = Field(max_length=100_000)
    client_msg_id: str = Field(min_length=8, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    attachment_ids: list[Annotated[str, Field(max_length=40)]] = Field(default_factory=list, max_length=5)


class ThreadPatchIn(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    status: Literal["active", "archived"] | None = None


class SwitchIn(BaseModel):
    thread_id: str = Field(min_length=8, max_length=40)


class MemoryClearIn(BaseModel):
    confirm: Literal[True]


class ConfirmationIn(BaseModel):
    token: str = Field(min_length=10, max_length=128)
    # confirm=落盘/继续；reject=取消（Skill 确认与写 Workflow 共用）
    decision: Literal["confirm", "reject"] = "confirm"


class WorkflowStartIn(BaseModel):
    client_msg_id: str = Field(min_length=8, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    expense_id: int | None = Field(default=None, ge=1)


class ChatAuth:
    def __init__(self, ticket: str, session: ChatSession):
        self.ticket = ticket
        self.session = session


def chat_auth(request: Request) -> ChatAuth:
    rt = get_runtime(request)
    ticket = chat_launch.bearer(request)
    session = chat_launch.load_session(rt.kv.current, ticket)
    if session is None:
        raise AppError(401, "UNAUTHENTICATED", "会话已过期，请重新打开 OA 助手页")
    return ChatAuth(ticket, session)


def _upsert_employee_profile(rt, oa: str, *, display_name: str | None = None, department: str | None = None) -> None:
    try:
        with rt.session() as db, db.begin():
            upsert_employee_profile(
                db, rt.tenant_id, oa, display_name=display_name, department=department,
            )
    except Exception:  # noqa: BLE001 —— 档案落库失败不阻断换票 / 对话
        pass


@router.post("/launch")
def launch(body: LaunchIn, request: Request):
    """OA 宿主页服务端调用：assertion → 一次性 launch_code。"""
    rt = get_runtime(request)
    oa_cfg = load_settings(rt, "oa")
    policy = launch_policy(rt)
    identity = chat_launch.verify_assertion(body.assertion, oa_cfg.get("assertion_hmac_secret"), rt.kv.current,
                                            policy=policy)
    code = chat_launch.create_launch(rt.kv.current, identity, office_client(rt), oa_cfg.get("gateway_secret"),
                                     policy)
    _upsert_employee_profile(
        rt,
        identity["oa"],
        display_name=identity.get("display_name"),
        department=identity.get("department"),
    )
    meta = request_meta(request)
    try:
        with rt.session() as db, db.begin():
            rt.audit.record(db, actor_type="employee", actor_id=identity["oa"], action="chat.launch",
                            resource_type="chat_session", meta=meta)
    except Exception:  # noqa: BLE001 —— 员工登录审计失败不阻断对话（与管理操作不同）
        pass
    return {"launch_code": code, "expires_in": policy.launch_ttl}


def _dev_login_cfg(rt) -> tuple[bool, str]:
    """返回 (是否启用开关, 已配置口令)；口令仅供服务端校验。"""
    chat = load_settings(rt, "chat")
    enabled = bool(chat.get("dev_login_enabled"))
    passphrase = str(chat.get("dev_login_passphrase") or "")
    return enabled, passphrase


def _dev_login_usable(rt) -> bool:
    enabled, passphrase = _dev_login_cfg(rt)
    return enabled and bool(passphrase.strip())


def _passphrase_matches(provided: str, expected: str) -> bool:
    if not expected:
        return False
    left = hashlib.sha256(provided.encode("utf-8")).digest()
    right = hashlib.sha256(expected.encode("utf-8")).digest()
    return hmac.compare_digest(left, right)


def _bind_entry_thread(rt, ticket: str, session: ChatSession, policy, thread_id: str | None = None) -> ChatSession:
    """开票后绑定 entry thread（续聊指定或 pick 空白/最近）。"""
    if thread_id:
        with rt.session() as db, db.begin():
            if get_owned(db, thread_id=thread_id, oa=session.oa) is None:
                raise AppError(404, "THREAD_NOT_FOUND", "会话不存在")
        session.thread_id = thread_id
    else:
        channel = session.channel or "oa_web"
        with rt.session() as db, db.begin():
            # 复用空白/最近会话，避免每次进入都新建一条空会话
            row = pick_entry_thread(db, oa=session.oa, channel=channel, tenant_id=rt.tenant_id)
            session.thread_id = row.thread_id
    chat_launch.store_session(rt.kv.current, ticket, session, policy)
    return session


def _session_open_body(rt, ticket: str, session: ChatSession, policy) -> dict:
    expires_in = min(policy.ticket_ttl, session.token_expires_at - int(time.time()))
    return {
        "ticket": ticket,
        "expires_in": expires_in,
        "display_name": session.display_name,
        "thread_id": session.thread_id,
        "oa": session.oa,
        **_session_extras(rt, oa=session.oa, office_token=session.office_token),
    }


def _audit_dev_login(rt, request: Request, *, oa: str, result: str, reason: str = "") -> None:
    meta = request_meta(request)
    try:
        with rt.session() as db, db.begin():
            rt.audit.record(
                db,
                actor_type="employee",
                actor_id=oa or "-",
                action="chat.dev_login",
                resource_type="chat_session",
                resource_id=oa or "",
                result=result,
                reason=reason,
                meta=meta,
            )
    except Exception:  # noqa: BLE001 —— 开发登录审计失败不阻断
        pass


@router.get("/dev/status")
def dev_login_status(request: Request):
    """开发登录是否可用（不泄露口令）。"""
    return {"enabled": _dev_login_usable(get_runtime(request))}


@router.post("/dev/session")
def create_dev_session(body: DevSessionIn, request: Request):
    """开发登录：校验后台开关与共享口令后 mint 并签发 ticket（channel=dev_login）。"""
    rt = get_runtime(request)
    oa = body.oa.strip()
    enabled, expected = _dev_login_cfg(rt)
    if not enabled or not str(expected or "").strip():
        _audit_dev_login(rt, request, oa=oa, result="failure", reason="DEV_LOGIN_DISABLED")
        raise AppError(403, "DEV_LOGIN_DISABLED", "开发登录未启用")
    if not _passphrase_matches(body.passphrase, expected):
        _audit_dev_login(rt, request, oa=oa, result="failure", reason="DEV_LOGIN_INVALID")
        raise AppError(401, "DEV_LOGIN_INVALID", "开发口令错误")
    policy = launch_policy(rt)
    oa_cfg = load_settings(rt, "oa")
    try:
        ticket, session = chat_launch.create_session_from_oa(
            rt.kv.current,
            oa,
            office_client(rt),
            oa_cfg.get("gateway_secret"),
            policy,
            channel="dev_login",
        )
    except AppError as exc:
        _audit_dev_login(rt, request, oa=oa, result="failure", reason=exc.code)
        raise
    session = _bind_entry_thread(rt, ticket, session, policy)
    _upsert_employee_profile(
        rt, session.oa, display_name=session.display_name, department=session.department or None,
    )
    _audit_dev_login(rt, request, oa=session.oa, result="success")
    return _session_open_body(rt, ticket, session, policy)


@router.post("/session")
def create_session(body: SessionIn, request: Request):
    rt = get_runtime(request)
    policy = launch_policy(rt)
    ticket, session = chat_launch.redeem_launch(rt.kv.current, body.launch_code, policy)
    session = _bind_entry_thread(rt, ticket, session, policy, body.thread_id)
    _upsert_employee_profile(
        rt, session.oa, display_name=session.display_name, department=session.department or None,
    )
    return _session_open_body(rt, ticket, session, policy)


@router.get("/session")
def get_session(request: Request, auth: ChatAuth = Depends(chat_auth)):
    rt = get_runtime(request)
    return {"display_name": auth.session.display_name, "thread_id": auth.session.thread_id,
            "oa": auth.session.oa,
            **_session_extras(rt, oa=auth.session.oa, office_token=auth.session.office_token)}


def _iso_utc(value) -> str | None:
    if value is None:
        return None
    if getattr(value, "tzinfo", None) is None:
        return value.isoformat() + "Z"
    return value.isoformat()


def _attachments_from_data(data) -> list[dict] | None:
    if not isinstance(data, dict):
        return None
    raw = data.get("attachments")
    if not isinstance(raw, list) or not raw:
        return None
    out: list[dict] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        file_id = str(item.get("file_id") or "").strip()
        if not file_id:
            continue
        out.append({
            "file_id": file_id,
            "filename": str(item.get("filename") or ""),
            "size_bytes": int(item.get("size_bytes") or 0),
            "media_kind": str(item.get("media_kind") or "") or None,
        })
    return out or None


def _normalize_reply_type(reply_type, data) -> str | None:
    """兼容 MySQL 曾把 confirmation_pending 截成 16 字的历史行。"""
    raw = str(reply_type or "").strip()
    if raw == "confirmation_pending":
        return raw
    if raw.startswith("confirmation_"):
        return "confirmation_pending"
    if isinstance(data, dict) and data.get("task_id") and (
        data.get("confirm_kind") in ("agent_plan", "skill_pack", "write") or data.get("token")
    ):
        return "confirmation_pending"
    return reply_type


def _message_item(m: ConversationMessage) -> dict:
    attachments = _attachments_from_data(m.data_json)
    return {
        "message_id": m.message_id,
        "role": m.role,
        "content": m.content,
        "reply_type": _normalize_reply_type(m.reply_type, m.data_json),
        "data": m.data_json,
        "attachments": attachments,
        "error_code": m.error_code,
        "created_at": _iso_utc(m.created_at),
        "run_id": m.run_id,
    }


def _referenced_upload_ids(items: list[dict]) -> set[str]:
    ids: set[str] = set()
    for item in items:
        for att in item.get("attachments") or []:
            fid = str(att.get("file_id") or "").strip()
            if fid:
                ids.add(fid)
    return ids


def _orphan_upload_messages(
    db,
    *,
    tenant_id: str,
    thread_id: str,
    oa: str,
    referenced: set[str],
) -> list[dict]:
    rows = db.scalars(
        sa.select(ExportFile).where(
            ExportFile.tenant_id == tenant_id,
            ExportFile.thread_id == thread_id,
            ExportFile.oa == oa,
            ExportFile.origin == "upload",
            ExportFile.in_message.is_(True),
        ).order_by(ExportFile.created_at.asc(), ExportFile.id.asc())
    ).all()
    out: list[dict] = []
    for row in rows:
        if row.file_id in referenced:
            continue
        att = {
            "file_id": row.file_id,
            "filename": row.filename,
            "size_bytes": row.size_bytes,
            "media_kind": row.media_kind,
        }
        out.append({
            "message_id": f"att_{row.file_id}",
            "role": "user",
            "content": "",
            "reply_type": None,
            "data": {"attachments": [att]},
            "attachments": [att],
            "error_code": None,
            "created_at": _iso_utc(row.created_at),
            "run_id": row.run_id,
        })
    return out


def _merge_messages_by_time(messages: list[dict], orphans: list[dict]) -> list[dict]:
    if not orphans:
        return messages

    def key(item: dict):
        return (item.get("created_at") or "", item.get("message_id") or "")

    return sorted([*messages, *orphans], key=key)


def _document_item(row: ExportFile) -> dict:
    return {
        "file_id": row.file_id,
        "filename": row.filename,
        "size_bytes": row.size_bytes,
        "origin": row.origin,
        "media_kind": row.media_kind,
        "thread_id": row.thread_id,
        "created_at": _iso_utc(row.created_at),
        "ticket": row.ticket if row.origin == "export" else None,
        "index_status": getattr(row, "index_status", None),
        "row_count": getattr(row, "row_count", None),
        "index_error": getattr(row, "index_error", None),
    }


def _session_extras(rt, *, oa: str, office_token: str = "") -> dict:
    """员工页面需要的能力与参数：可用功能、能否聊天、消息长度上限、转人工结果轮询参数。"""
    from oa_agent.chat.service import effective_message_max_chars, skill_pack_menu

    return {"skills": skill_menu(rt, oa=oa, office_token=office_token),
            "skill_packs": skill_pack_menu(rt, oa=oa),
            "workflows": workflow_menu(rt),
            "chat": chat_available(rt),
            "message_max_chars": effective_message_max_chars(rt),
            "poll_interval_seconds": int(setting(rt, "chat", "result_poll_seconds")),
            "poll_max_minutes": int(setting(rt, "runtime", "intervention_expire_minutes")) + 5}


@router.get("/workflows")
def list_chat_workflows(request: Request, auth: ChatAuth = Depends(chat_auth)):
    """固定 Workflow 目录（写类未开 flag 时 available=false）。"""
    return {"items": workflow_menu(get_runtime(request))}


@router.post("/workflows/{workflow_id}/start")
def start_chat_workflow(workflow_id: str, body: WorkflowStartIn, request: Request,
                        auth: ChatAuth = Depends(chat_auth)):
    """员工显式启动写类固定 Workflow（按钮入口）；对话类请走 /messages。"""
    rt = get_runtime(request)
    params = {}
    if body.expense_id is not None:
        params["expense_id"] = body.expense_id
    return start_workflow(
        rt, auth.session, workflow_id, params, getattr(request.state, "request_id", "") or body.client_msg_id,
        session_key=chat_launch.session_key(auth.ticket),
    )


@router.get("/threads")
def list_chat_threads(
    request: Request,
    auth: ChatAuth = Depends(chat_auth),
    status: Literal["active", "archived"] = Query("active"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    rt = get_runtime(request)
    offset = (page - 1) * page_size
    with rt.session() as db:
        rows, total = list_threads(
            db,
            oa=auth.session.oa,
            status=status,
            tenant_id=rt.tenant_id,
            limit=page_size,
            offset=offset,
        )
    return {
        "items": [thread_view(t) for t in rows],
        "page": page,
        "page_size": page_size,
        "total": total,
    }


@router.post("/threads")
def create_chat_thread(request: Request, auth: ChatAuth = Depends(chat_auth)):
    rt = get_runtime(request)
    policy = launch_policy(rt)
    channel = auth.session.channel or "oa_web"
    with rt.session() as db, db.begin():
        row = create_thread(db, oa=auth.session.oa, channel=channel, tenant_id=rt.tenant_id)
        view = thread_view(row)
    auth.session.thread_id = row.thread_id
    chat_launch.store_session(rt.kv.current, auth.ticket, auth.session, policy)
    return view


@router.get("/threads/{thread_id}/messages")
def list_thread_messages(
    thread_id: str,
    request: Request,
    auth: ChatAuth = Depends(chat_auth),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    rt = get_runtime(request)
    offset = (page - 1) * page_size
    with rt.session() as db:
        if get_owned(db, thread_id=thread_id, oa=auth.session.oa, tenant_id=rt.tenant_id) is None:
            raise AppError(404, "THREAD_NOT_FOUND", "会话不存在")
        rows = db.scalars(
            sa.select(ConversationMessage).where(
                ConversationMessage.tenant_id == rt.tenant_id,
                ConversationMessage.thread_id == thread_id,
                ConversationMessage.oa == auth.session.oa,
            ).order_by(ConversationMessage.id.asc())
        ).all()
        items = [_message_item(m) for m in rows]
        orphans = _orphan_upload_messages(
            db,
            tenant_id=rt.tenant_id,
            thread_id=thread_id,
            oa=auth.session.oa,
            referenced=_referenced_upload_ids(items),
        )
        merged = _merge_messages_by_time(items, orphans)
        total = len(merged)
        page_items = merged[offset: offset + page_size]
    return {
        "items": page_items,
        "page": page,
        "page_size": page_size,
        "total": int(total),
    }


@router.patch("/threads/{thread_id}")
def patch_chat_thread(
    thread_id: str,
    body: ThreadPatchIn,
    request: Request,
    auth: ChatAuth = Depends(chat_auth),
):
    rt = get_runtime(request)
    with rt.session() as db, db.begin():
        row = get_owned(db, thread_id=thread_id, oa=auth.session.oa, tenant_id=rt.tenant_id)
        if row is None:
            raise AppError(404, "THREAD_NOT_FOUND", "会话不存在")
        patch_thread(db, row, title=body.title, status=body.status)
        return thread_view(row)


@router.delete("/threads/{thread_id}")
def delete_chat_thread(
    thread_id: str,
    request: Request,
    auth: ChatAuth = Depends(chat_auth),
):
    rt = get_runtime(request)
    with rt.session() as db, db.begin():
        row = get_owned(db, thread_id=thread_id, oa=auth.session.oa, tenant_id=rt.tenant_id)
        if row is None:
            raise AppError(404, "THREAD_NOT_FOUND", "会话不存在")
        soft_delete(db, row)
    return {"ok": True}


@router.post("/session/switch")
def switch_session(
    body: SwitchIn,
    request: Request,
    auth: ChatAuth = Depends(chat_auth),
):
    rt = get_runtime(request)
    policy = launch_policy(rt)
    with rt.session() as db:
        if get_owned(db, thread_id=body.thread_id, oa=auth.session.oa, tenant_id=rt.tenant_id) is None:
            raise AppError(404, "THREAD_NOT_FOUND", "会话不存在")
    auth.session.thread_id = body.thread_id
    chat_launch.store_session(rt.kv.current, auth.ticket, auth.session, policy)
    # 只改当前线程。能力菜单和轮询参数在打开会话时已经下发，这里重算会让每次切换都再查库。
    return {"thread_id": body.thread_id}


@router.post("/session/refresh")
def refresh(request: Request, auth: ChatAuth = Depends(chat_auth)):
    rt = get_runtime(request)
    ttl = chat_launch.refresh_session(rt.kv.current, auth.ticket, auth.session, lambda: office_client(rt),
                                      load_settings(rt, "oa").get("gateway_secret"), launch_policy(rt))
    return {"expires_in": ttl}


@router.get("/exports/{ticket}")
def download_export(ticket: str, request: Request):
    """匿名下载导出文件；ticket 即能力密钥。不存在则 404。"""
    from oa_agent.executor.builtin_runtime import build_builtin_runtime

    taken = build_builtin_runtime(get_runtime(request)).get_export_by_ticket(ticket)
    if taken is None:
        raise AppError(404, "NOT_FOUND", "文件不存在")
    data, filename = taken
    media = "application/octet-stream"
    lower = filename.lower()
    if lower.endswith(".xlsx"):
        media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    elif lower.endswith(".docx"):
        media = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    elif lower.endswith(".pdf"):
        media = "application/pdf"
    # inline：便于可选的 Office Online / 浏览器内嵌；下载仍可由前端 Blob 另存
    return Response(
        content=data,
        media_type=media,
        headers={
            "Content-Disposition": f"inline; filename*=UTF-8''{quote(filename)}",
            "Cache-Control": "no-store",
        },
    )


def _upload_thread_id(rt, auth: ChatAuth) -> str:
    thread_id = (auth.session.thread_id or "").strip()
    if thread_id:
        return thread_id
    channel = auth.session.channel or "oa_web"
    with rt.session() as db, db.begin():
        row = create_thread(db, oa=auth.session.oa, channel=channel, tenant_id=rt.tenant_id)
        thread_id = row.thread_id
    auth.session.thread_id = thread_id
    chat_launch.store_session(rt.kv.current, auth.ticket, auth.session, launch_policy(rt))
    return thread_id


@router.post("/attachments")
def upload_attachments(
    request: Request,
    auth: ChatAuth = Depends(chat_auth),
    files: list[UploadFile] = File(...),
):
    from oa_agent.chat.attachment_files import save_uploads
    from oa_agent.executor.builtin_runtime import build_export_store

    rt = get_runtime(request)
    thread_id = _upload_thread_id(rt, auth)
    payload = [(item.filename or "", item.file.read()) for item in files]
    store = build_export_store(rt)
    with rt.session() as db:
        saved = save_uploads(
            db,
            store,
            tenant_id=rt.tenant_id,
            oa=auth.session.oa,
            thread_id=thread_id,
            files=payload,
        )
    return {"files": saved}


@router.get("/files/{file_id}")
def download_owned_file(file_id: str, request: Request, auth: ChatAuth = Depends(chat_auth)):
    from oa_agent.chat.attachment_files import read_owned
    from oa_agent.executor.builtin_runtime import build_export_store

    rt = get_runtime(request)
    store = build_export_store(rt)
    with rt.session() as db:
        row, data = read_owned(
            db,
            store,
            tenant_id=rt.tenant_id,
            oa=auth.session.oa,
            file_id=file_id,
        )
        filename = row.filename or "file"
        media = row.content_type or "application/octet-stream"
    return Response(
        content=data,
        media_type=media,
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"},
    )


@router.get("/documents")
def list_documents(
    request: Request,
    auth: ChatAuth = Depends(chat_auth),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    origin: Literal["upload", "export"] | None = None,
    q: str | None = Query(None),
    created_from: str | None = Query(None),
):
    """员工文档中心：本人已发送上传 + 导出文件。"""
    rt = get_runtime(request)
    F = ExportFile
    cond = [
        F.tenant_id == rt.tenant_id,
        F.oa == auth.session.oa,
    ]
    if origin == "upload":
        cond.append(F.origin == "upload")
        cond.append(F.in_message.is_(True))
    elif origin == "export":
        cond.append(F.origin == "export")
    else:
        cond.append(
            sa.or_(
                F.origin == "export",
                sa.and_(F.origin == "upload", F.in_message.is_(True)),
            )
        )
    # 可选文件名模糊、创建时间下界
    q_norm = normalize_document_q(q)
    if q_norm:
        like_pat = f"%{q_norm}%"
        cond.append(F.filename.like(like_pat))
    since = parse_document_created_from(created_from)
    if since is not None:
        cond.append(F.created_at >= since)
    offset = (page - 1) * page_size
    with rt.session() as db:
        total = db.scalar(sa.select(sa.func.count()).select_from(F).where(*cond)) or 0
        rows = db.scalars(
            sa.select(F).where(*cond).order_by(F.created_at.desc(), F.id.desc()).offset(offset).limit(page_size)
        ).all()
    return {
        "items": [_document_item(r) for r in rows],
        "page": page,
        "page_size": page_size,
        "total": int(total),
    }


@router.get("/documents/{file_id}/download")
def download_document(file_id: str, request: Request, auth: ChatAuth = Depends(chat_auth)):
    """下载本人文档（上传或导出），非一次性消费。"""
    from oa_agent.chat.attachment_files import read_owned
    from oa_agent.executor.builtin_runtime import build_export_store
    from oa_agent.executor.executor import ToolError

    rt = get_runtime(request)
    with rt.session() as db:
        row = db.scalar(
            sa.select(ExportFile).where(
                ExportFile.tenant_id == rt.tenant_id,
                ExportFile.file_id == file_id,
                ExportFile.oa == auth.session.oa,
            )
        )
        if row is None:
            raise AppError(404, "NOT_FOUND", "文件不存在")
        if row.origin == "upload":
            # 与 /files 一致：本人上传即可读（含刚上传尚未 bind 的）
            try:
                _, data = read_owned(
                    db,
                    build_export_store(rt),
                    tenant_id=rt.tenant_id,
                    oa=auth.session.oa,
                    file_id=file_id,
                )
            except AppError:
                raise
            filename = row.filename or "附件"
            media = row.content_type or "application/octet-stream"
        elif row.origin == "export":
            store = build_export_store(rt)
            try:
                data = store.get(row.storage, row.object_key)
            except ToolError:
                raise AppError(404, "NOT_FOUND", "文件不存在") from None
            filename = row.filename or "导出.xlsx"
            media = row.content_type or "application/octet-stream"
        else:
            raise AppError(404, "NOT_FOUND", "文件不存在")
    return Response(
        content=data,
        media_type=media,
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"},
    )


def _ensure_fresh_office_token(rt, auth: ChatAuth, *, force: bool = False) -> None:
    """发消息前按 remint_before 续签 office token；force 时强制 remint（对齐企微失败重试）。"""
    try:
        chat_launch.refresh_session(
            rt.kv.current,
            auth.ticket,
            auth.session,
            lambda: office_client(rt),
            load_settings(rt, "oa").get("gateway_secret"),
            launch_policy(rt),
            force_remint=force,
        )
    except Exception:  # noqa: BLE001 —— 续签失败不阻断本轮；工具层仍可报 OFFICE_TOKEN_EXPIRED
        log.warning("message-time office token refresh failed", exc_info=True)


def _needs_office_remint(reply: object) -> bool:
    """与企微渠道一致：error_code 或文案像登录失效时触发强制 remint。"""
    if not isinstance(reply, dict):
        return False
    if reply.get("error_code") == "OFFICE_TOKEN_EXPIRED":
        return True
    from oa_agent.integrations.open_oa import looks_like_login_hint

    return looks_like_login_hint(str(reply.get("content") or ""))


def _handle_message_with_token_retry(
    rt,
    auth: ChatAuth,
    message: str,
    correlation_id: str,
    *,
    attachment_ids: list | None = None,
    on_delta=None,
    on_progress=None,
    on_subagent_delta=None,
) -> dict:
    """先正常跑一轮；若 office 票被上游拒绝，强制 remint 后再试一次。"""
    key = chat_launch.session_key(auth.ticket)
    reply = handle_message(
        rt, auth.session, message, correlation_id,
        session_key=key, attachment_ids=attachment_ids,
        on_delta=on_delta, on_progress=on_progress,
        on_subagent_delta=on_subagent_delta,
    )
    if not _needs_office_remint(reply):
        return reply
    _ensure_fresh_office_token(rt, auth, force=True)
    return handle_message(
        rt, auth.session, message, f"{correlation_id}:retry",
        session_key=key, attachment_ids=attachment_ids,
        on_delta=on_delta, on_progress=on_progress,
        on_subagent_delta=on_subagent_delta,
    )


@router.post("/messages")
def post_message(body: MessageIn, request: Request, auth: ChatAuth = Depends(chat_auth)):
    rt = get_runtime(request)
    guard_message(rt, auth.session, body.message, body.client_msg_id, body.attachment_ids)
    _ensure_fresh_office_token(rt, auth)
    return _handle_message_with_token_retry(
        rt, auth, body.message.strip(), request.state.request_id,
        attachment_ids=body.attachment_ids,
    )


SSE_HEARTBEAT = 15  # 秒：无输出时发注释行，防止代理/负载均衡因空闲断开


def _sse_terminal(event: str) -> bool:
    """SSE 流仅在 done/error 时结束；delta、progress、subagent_delta 继续推送。"""
    return event in ("done", "error")


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(jsonable_encoder(data), ensure_ascii=False)}\n\n"


@router.post("/messages/stream")
def post_message_stream(body: MessageIn, request: Request, auth: ChatAuth = Depends(chat_auth)):
    """与 /messages 相同，但以 SSE 返回：delta 事件为回复正文的新增片段，done 事件为完整结果（与 /messages 响应同形）。
    校验失败（限流、重复、过长）仍以普通 JSON 错误返回。员工中途断开不影响运行，结果可按 run_id 查询。"""
    from oa_agent.chat import service as chat_service
    from oa_agent.runtime.run_stream import subscribe

    rt = get_runtime(request)
    guard_message(rt, auth.session, body.message, body.client_msg_id, body.attachment_ids)
    _ensure_fresh_office_token(rt, auth)
    session, correlation_id = auth.session, request.state.request_id
    key = chat_launch.session_key(auth.ticket)

    # 队列模式：入队后订阅跨进程事件流（不再在 API 线程内跑 graph）
    if chat_service._queue_enabled(rt):
        try:
            info = chat_service.enqueue_run(
                rt, session, body.message.strip(), correlation_id, session_key=key,
                attachment_ids=body.attachment_ids,
            )
        except AppError as exc:
            raise
        run_id = info["run_id"]

        def stream_queued():
            for event, data in subscribe(rt.run_stream, run_id, heartbeat_sec=SSE_HEARTBEAT):
                if event == "":
                    yield ": ping\n\n"
                    continue
                yield _sse(event, data if data is not None else {})
                if _sse_terminal(event):
                    return

        return StreamingResponse(stream_queued(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    events: queue.Queue = queue.Queue()

    def work() -> None:
        try:
            # 与同步入口一致：票失效时强制 remint 再跑一轮（delta 可能已推过首轮片段）
            result = _handle_message_with_token_retry(
                rt, auth, body.message.strip(), correlation_id,
                attachment_ids=body.attachment_ids,
                on_delta=lambda piece: events.put(("delta", {"text": piece})),
                on_progress=lambda snap: events.put(("progress", snap)),
                on_subagent_delta=lambda payload: events.put(("subagent_delta", payload)),
            )
            events.put(("done", result))
        except AppError as exc:
            events.put(("error", {"code": exc.code, "message": exc.message}))
        except Exception:  # noqa: BLE001
            log.exception("流式对话失败")
            events.put(("error", {"code": "INTERNAL_ERROR", "message": "处理失败，请稍后重试"}))

    threading.Thread(target=work, name="chat-stream", daemon=True).start()

    def stream():
        while True:
            try:
                event, data = events.get(timeout=SSE_HEARTBEAT)
            except queue.Empty:
                yield ": ping\n\n"
                continue
            yield _sse(event, data)
            if _sse_terminal(event):
                return

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


def _memory_item(row) -> dict:
    return {
        "memory_id": row.memory_id,
        "kind": row.kind,
        "text": row.text,
        "created_at": _iso_utc(row.created_at),
        "updated_at": _iso_utc(row.updated_at),
    }


@router.get("/memory")
def list_memory(
    request: Request,
    auth: ChatAuth = Depends(chat_auth),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    rt = get_runtime(request)
    offset = (page - 1) * page_size
    with rt.session() as db:
        rows, total = memory_store.list_active(
            db,
            tenant_id=rt.tenant_id,
            oa=auth.session.oa,
            limit=page_size,
            offset=offset,
        )
    return {
        "items": [_memory_item(r) for r in rows],
        "page": page,
        "page_size": page_size,
        "total": int(total),
    }


@router.delete("/memory")
def clear_memory(
    body: MemoryClearIn,
    request: Request,
    auth: ChatAuth = Depends(chat_auth),
):
    rt = get_runtime(request)
    with rt.session() as db, db.begin():
        deleted = memory_store.clear_all(
            db, tenant_id=rt.tenant_id, oa=auth.session.oa
        )
    return {"ok": True, "deleted": deleted}


@router.delete("/memory/{memory_id}")
def delete_memory(
    memory_id: str,
    request: Request,
    auth: ChatAuth = Depends(chat_auth),
):
    rt = get_runtime(request)
    with rt.session() as db, db.begin():
        ok = memory_store.soft_delete(
            db,
            tenant_id=rt.tenant_id,
            oa=auth.session.oa,
            memory_id=memory_id,
        )
    if not ok:
        raise AppError(404, "MEMORY_NOT_FOUND", "记忆不存在")
    return {"ok": True}


@router.post("/confirmations/{task_id}")
def confirm_workflow(task_id: str, body: ConfirmationIn, request: Request, auth: ChatAuth = Depends(chat_auth)):
    """员工确认写操作：校验令牌后恢复固定 Workflow 或落盘个人 Skill（管理员不能代确认）。"""
    rt = get_runtime(request)
    return confirm_write(
        rt, auth.session, task_id, body.token.strip(), request.state.request_id, decision=body.decision,
    )


@router.get("/runs/{run_id}")
def get_run(run_id: str, request: Request, auth: ChatAuth = Depends(chat_auth)):
    """员工查询本人运行的状态与结果（转人工后轮询）。只返回本人的运行。"""
    rt = get_runtime(request)
    with rt.session() as db:
        run = db.scalar(sa.select(Run).where(Run.tenant_id == rt.tenant_id, Run.run_id == run_id))
    if run is None or run.oa != auth.session.oa:
        raise AppError(404, "NOT_FOUND", "记录不存在")
    done = run.run_status in TERMINAL
    reply = load_reply(rt, run_id) if done else None
    if done and reply is None:
        reply = user_reply_for(rt, run.error_code) if run.error_code else {
            "type": "text", "content": "结果已过期，请重新提问。", "data": None}
    return {"run_id": run_id, "run_status": run.run_status, "done": done, "reply": reply}


@router.get("/runs/{run_id}/progress")
def get_run_progress(
    run_id: str,
    request: Request,
    auth: ChatAuth = Depends(chat_auth),
    after_seq: int | None = Query(None, ge=0),
):
    """员工轮询本人运行的进度快照（与 SSE progress 同源 KV）。"""
    rt = get_runtime(request)
    with rt.session() as db:
        run = db.scalar(sa.select(Run).where(Run.tenant_id == rt.tenant_id, Run.run_id == run_id))
    if run is None or run.oa != auth.session.oa:
        raise AppError(404, "NOT_FOUND", "记录不存在")
    snap = load_progress(rt.kv.current, run_id)
    if snap is None:
        raise AppError(404, "PROGRESS_NOT_FOUND", "进度暂不可用")
    seq = int(snap.get("seq") or 0)
    if after_seq is not None and seq <= after_seq:
        return Response(status_code=204)
    return snap


# ---- Agent Skill 包（个人库 / 市场）----

class SkillPackCreateIn(BaseModel):
    skill_md: str = Field(min_length=10, max_length=200_000)


class SkillPackUpdateIn(BaseModel):
    skill_md: str | None = Field(default=None, max_length=200_000)


class SkillPackEnableIn(BaseModel):
    enabled: bool


@router.get("/skill-packs")
def list_my_skill_packs(request: Request, auth: ChatAuth = Depends(chat_auth)):
    from oa_agent.skills import service as skill_packs

    rt = get_runtime(request)
    with rt.session() as db:
        return {"items": skill_packs.list_user_library(db, tenant_id=rt.tenant_id, oa=auth.session.oa)}


@router.post("/skill-packs")
def create_my_skill_pack(body: SkillPackCreateIn, request: Request, auth: ChatAuth = Depends(chat_auth)):
    from oa_agent.skills import service as skill_packs

    rt = get_runtime(request)
    with rt.session() as db, db.begin():
        pack = skill_packs.create_user_pack(
            db, tenant_id=rt.tenant_id, oa=auth.session.oa,
            data_dir=rt.settings.data_dir, skill_md=body.skill_md,
        )
        pack_id = pack.id
    with rt.session() as db:
        items = skill_packs.list_user_library(db, tenant_id=rt.tenant_id, oa=auth.session.oa)
    return next(i for i in items if i["id"] == pack_id)


@router.put("/skill-packs/{pack_id}")
def update_my_skill_pack(pack_id: int, body: SkillPackUpdateIn, request: Request,
                         auth: ChatAuth = Depends(chat_auth)):
    from oa_agent.skills import service as skill_packs

    rt = get_runtime(request)
    with rt.session() as db, db.begin():
        skill_packs.update_user_pack(
            db, tenant_id=rt.tenant_id, oa=auth.session.oa, pack_id=pack_id,
            data_dir=rt.settings.data_dir, skill_md=body.skill_md,
        )
    with rt.session() as db:
        items = skill_packs.list_user_library(db, tenant_id=rt.tenant_id, oa=auth.session.oa)
    item = next((i for i in items if i["id"] == pack_id), None)
    if item is None:
        raise AppError(404, "NOT_FOUND", "Skill 包不存在")
    return item


@router.patch("/skill-packs/{pack_id}/enabled")
def enable_my_skill_pack(pack_id: int, body: SkillPackEnableIn, request: Request,
                         auth: ChatAuth = Depends(chat_auth)):
    from oa_agent.skills import service as skill_packs

    rt = get_runtime(request)
    with rt.session() as db, db.begin():
        skill_packs.set_pack_enabled(
            db, tenant_id=rt.tenant_id, oa=auth.session.oa, pack_id=pack_id, enabled=body.enabled,
        )
    return {"id": pack_id, "enabled": body.enabled}


@router.delete("/skill-packs/{pack_id}")
def delete_my_skill_pack(pack_id: int, request: Request, auth: ChatAuth = Depends(chat_auth)):
    from oa_agent.skills import service as skill_packs

    rt = get_runtime(request)
    with rt.session() as db, db.begin():
        skill_packs.delete_user_pack(
            db, tenant_id=rt.tenant_id, oa=auth.session.oa, pack_id=pack_id,
            data_dir=rt.settings.data_dir,
        )
    return {"ok": True}


@router.get("/skill-packs/{pack_id}/content")
def get_my_skill_pack_content(pack_id: int, request: Request, auth: ChatAuth = Depends(chat_auth)):
    from oa_agent.skills import service as skill_packs

    rt = get_runtime(request)
    with rt.session() as db:
        items = skill_packs.list_user_library(db, tenant_id=rt.tenant_id, oa=auth.session.oa)
        if not any(i["id"] == pack_id for i in items):
            raise AppError(404, "NOT_FOUND", "Skill 包不在你的库中")
        body = skill_packs.load_skill_body(db, rt.settings.data_dir, pack_id)
    return {"id": pack_id, "skill_md": body}


class SkillPackPublishIn(BaseModel):
    description: str = Field(default="", max_length=1024)


@router.post("/skill-packs/{pack_id}/publish")
def publish_my_skill_pack(pack_id: int, body: SkillPackPublishIn, request: Request,
                          auth: ChatAuth = Depends(chat_auth)):
    """推送到市场：模型审查 → 后台待审；通过后才出现在 Skill 市场。"""
    from oa_agent.db.models import SkillPack
    from oa_agent.skills import service as skill_packs

    rt = get_runtime(request)
    with rt.session() as db, db.begin():
        listing = skill_packs.publish_to_market(
            db, tenant_id=rt.tenant_id, oa=auth.session.oa, pack_id=pack_id,
            description=body.description,
        )
        pack = db.get(SkillPack, pack_id)
        skill_md = skill_packs.load_skill_body(db, rt.settings.data_dir, pack_id)
        review = skill_packs.run_model_skill_review(
            vault=rt.vault,
            tenant_id=rt.tenant_id,
            db=db,
            pack=pack,
            skill_md=skill_md,
            market_desc=listing.description or "",
        )
        skill_packs.apply_model_review(
            listing,
            status=review["status"],
            summary=review["summary"],
            recommend=review["recommend"],
        )
        return {
            "pack_id": listing.pack_id,
            "status": listing.status,
            "description": listing.description or "",
            "model_review_status": listing.model_review_status,
            "model_review_summary": listing.model_review_summary,
            "model_review_recommend": listing.model_review_recommend,
        }


@router.post("/skill-packs/{pack_id}/withdraw")
def withdraw_my_skill_pack(pack_id: int, request: Request, auth: ChatAuth = Depends(chat_auth)):
    from oa_agent.skills import service as skill_packs

    rt = get_runtime(request)
    with rt.session() as db, db.begin():
        skill_packs.withdraw_from_market(
            db, tenant_id=rt.tenant_id, oa=auth.session.oa, pack_id=pack_id,
        )
    return {"ok": True}


@router.get("/skill-market")
def list_skill_market(request: Request, auth: ChatAuth = Depends(chat_auth),
                      q: str = Query("", max_length=64)):
    from oa_agent.skills import service as skill_packs

    rt = get_runtime(request)
    with rt.session() as db:
        return {"items": skill_packs.list_market(db, tenant_id=rt.tenant_id, oa=auth.session.oa, q=q)}


@router.post("/skill-market/{pack_id}/install")
def install_skill_market(pack_id: int, request: Request, auth: ChatAuth = Depends(chat_auth)):
    from oa_agent.skills import service as skill_packs

    rt = get_runtime(request)
    with rt.session() as db, db.begin():
        row = skill_packs.install_from_market(
            db, tenant_id=rt.tenant_id, oa=auth.session.oa, pack_id=pack_id,
        )
        return {"pack_id": row.pack_id, "enabled": row.enabled, "origin": row.origin}
