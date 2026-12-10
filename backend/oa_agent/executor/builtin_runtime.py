"""内置 Tool 运行时（规格 §5.1）：低风险能力 sys.time / sys.calc / sys.export / sys.memory。

- 低风险：time/calc/export/memory。高风险（规格 §5.2–5.3）：http / web_search / fs_read / fs_write / cron，
  必须有 `sandbox_policy`，否则 `ToolError("SANDBOX_REQUIRED")`；cron 只登记「已发布 workflow 名 + cron 表达式」，不执行任何命令。
- 身份（oa）只取自服务端 `Identity`；模型传入的 oa/tenant 一律忽略。
- `call` 返回结构化 dict；Executor 负责转成文本并 `wrap_untrusted(source="builtin")` 后回图。
"""

from __future__ import annotations

import ast
import json
import logging
import operator
import re
import secrets
import shlex
import shutil
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

import httpx
import sqlalchemy as sa

from oa_agent.db.models import ExportFile
from oa_agent.errors import AppError
from oa_agent.executor.executor import MSG_NOT_AVAILABLE, Identity, ToolError
from oa_agent.executor.export_store import ExportStore, OssConfig
from oa_agent.executor.registry import ToolSpec
from oa_agent.ids import new_export_file_id
from oa_agent.security.prompt_guard import normalize_text, scan_flags, scrub_html_with_flags

log = logging.getLogger(__name__)

CHINA_TZ = timezone(timedelta(hours=8))
DEFAULT_TIMEZONE = "Asia/Shanghai"

CALC_MAX_CHARS = 200
CALC_MAX_POW_EXPONENT = 64
CALC_MAX_ABS = 10 ** 100

EXPORT_MAX_BYTES = 20 * 1024 * 1024  # 配合大表导出；灌模型仍走 observation 预算
EXPORT_FILENAME_MAX = 80
XLSX_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
MEMORY_LIST_LIMIT = 50

HTTP_DEFAULT_MAX_BYTES = 65536
HTTP_HARD_MAX_BYTES = 1024 * 1024
HTTP_ALLOWED_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"})
FS_DEFAULT_MAX_READ = 65536
FS_DEFAULT_MAX_WRITE = 262144
SEARCH_SECRET_NAME = "builtin.web_search.api_key"
SEARCH_DEFAULT_RESULTS = 5
SEARCH_HARD_MAX_RESULTS = 10
CRON_DEFAULT_MAX_JOBS = 20
CRON_KV_TTL = 365 * 86400
CRON_ARGS = frozenset({"action", "workflow", "cron", "job_id"})
_CRON_FIELDS = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))
_CRON_PART = re.compile(r"^(\*|\d{1,2}(?:-\d{1,2})?)(?:/(\d{1,2}))?$")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_WORKFLOW_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")
SKILL_EXEC_DEFAULT_TIMEOUT = 60
SKILL_EXEC_HARD_TIMEOUT = 180
SKILL_EXEC_DEFAULT_OUTPUT = 262144
SKILL_EXEC_SCRIPT_RE = re.compile(r"^[A-Za-z0-9_./\-]+$")
SKILL_EXEC_INTERPRETERS = {
    ".py": "python",
    ".js": "node",
    ".mjs": "node",
    ".cjs": "node",
}
SCRIPT_DEFAULT_TIMEOUT = 60
SCRIPT_HARD_TIMEOUT = 180
SCRIPT_DEFAULT_OUTPUT = 262144
SCRIPT_DEFAULT_MAX_CODE = 65536
SCRIPT_HARD_MAX_CODE = 262144
SCRIPT_LANG_ALIASES = {
    "python": "python",
    "py": "python",
    "node": "node",
    "js": "node",
    "javascript": "node",
}
SCRIPT_ENTRY_FILES = {"python": "main.py", "node": "main.js"}

_BIN_OPS: dict[type, Callable[[Any, Any], Any]] = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod, ast.Pow: operator.pow,
}
_UNARY_OPS: dict[type, Callable[[Any], Any]] = {ast.UAdd: operator.pos, ast.USub: operator.neg}
_UNSAFE_NAME = re.compile(r"[^0-9A-Za-z_.\-\u4e00-\u9fff]+")
_TICKET_RE = re.compile(r"^[A-Za-z0-9_\-]{16,64}$")


def _invalid(message: str) -> ToolError:
    return ToolError("INVALID_ARGUMENT", message)


def _sandbox_required(why: str) -> ToolError:
    return ToolError("SANDBOX_REQUIRED", f"高风险内置工具缺少沙箱策略：{why}", user_message=MSG_NOT_AVAILABLE)


def _not_available() -> ToolError:
    return ToolError("TOOL_NOT_AVAILABLE", "内置工具不可用", user_message=MSG_NOT_AVAILABLE)


# ---------------------------------------------------------------- sys.calc
def _eval_node(node: ast.AST) -> int | float:
    if isinstance(node, ast.Expression):
        return _eval_node(node.body)
    if isinstance(node, ast.Constant):
        if type(node.value) not in (int, float):  # 排除 bool / str / None / complex
            raise _invalid("表达式只允许数字")
        return node.value
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPS:
        return _check(_UNARY_OPS[type(node.op)](_eval_node(node.operand)))
    if isinstance(node, ast.BinOp) and type(node.op) in _BIN_OPS:
        left, right = _eval_node(node.left), _eval_node(node.right)
        if isinstance(node.op, ast.Pow) and abs(right) > CALC_MAX_POW_EXPONENT:
            raise _invalid("指数过大")
        try:
            return _check(_BIN_OPS[type(node.op)](left, right))
        except ZeroDivisionError:
            raise _invalid("除数不能为 0") from None
        except OverflowError:
            raise _invalid("计算结果过大") from None
    raise _invalid("表达式只允许数字与 + - * / // % ** 和括号")


def _check(value: int | float) -> int | float:
    if isinstance(value, complex):  # (-8) ** 0.5 等
        raise _invalid("计算结果不是实数")
    if abs(value) > CALC_MAX_ABS:
        raise _invalid("计算结果过大")
    return value


def safe_calc(expression: object) -> int | float:
    text = str(expression or "").strip()
    if not text:
        raise _invalid("缺少参数 expression")
    if len(text) > CALC_MAX_CHARS:
        raise _invalid(f"表达式不能超过 {CALC_MAX_CHARS} 个字符")
    try:
        tree = ast.parse(text, mode="eval")
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        raise _invalid("表达式无法解析") from None
    try:
        return _eval_node(tree)
    except RecursionError:
        raise _invalid("表达式嵌套过深") from None


# ---------------------------------------------------------------- runtime
class BuiltinRuntime:
    """tenant_id/session_factory/data_dir 缺失时对应能力（memory / export / fs_*）不可用，time/calc 始终可用。

    高风险能力额外依赖：kv（cron 登记；可传 KVManager 或 KV）、vault（web_search 供应商 key）、
    global_setting（http 全局白名单默认）。
    """

    HIGH_RISK = frozenset({
        "sys.http", "sys.web_search", "sys.fs_read", "sys.fs_write", "sys.cron",
        "sys.skill_exec", "sys.script",
    })
    BATCH_PAGE_MSG = "batch 不支持 page 类型，请使用 subagent_spawn 或材料编排"
    BATCH_FORBIDDEN_TYPES = frozenset({"page"})

    def __init__(self, *, tenant_id: str = "dscpa", session_factory: Callable[[], Any] | None = None,
                 data_dir: Path | str | None = None, kv: Any | None = None, vault: Any | None = None,
                 global_setting: Callable[[str, str], Any] | None = None,
                 export_store: Callable[[], ExportStore] | None = None,
                 resolve_run_context: Callable[[str], Any] | None = None):
        self.tenant_id = tenant_id
        self.session_factory = session_factory
        self.data_dir = Path(data_dir) if data_dir is not None else None
        self.kv = kv
        self.vault = vault
        self.global_setting = global_setting
        self._export_store_factory = export_store
        self._resolve_run_context = resolve_run_context
        self._handlers: dict[str, Callable[[ToolSpec, dict, Identity], dict]] = {
            "sys.time": self._time, "sys.calc": self._calc, "sys.export": self._export,
            "sys.export_bundle": self._export_bundle, "sys.memory": self._memory,
            "sys.http": self._http, "sys.web_search": self._web_search, "sys.fs_read": self._fs_read,
            "sys.fs_write": self._fs_write, "sys.cron": self._cron,
            "sys.sheet_profile": self._sheet_profile, "sys.sheet_query": self._sheet_query,
            "sys.skill": self._skill,
            "sys.skill_read": self._skill_read,
            "sys.skill_exec": self._skill_exec,
            "sys.script": self._script,
            "sys.skill_create": self._skill_create,
            "sys.skill_update": self._skill_update,
            "sys.subagent_spawn": self._subagent_spawn,
            "sys.subagent_message": self._subagent_message,
            "sys.subagent_destroy": self._subagent_destroy,
            "sys.subagent_spawn_batch": self._subagent_spawn_batch,
            "sys.subagent_await": self._subagent_await,
        }

    def call(self, spec: ToolSpec, args: dict, *, identity: Identity) -> dict:
        handler = self._handlers.get(spec.builtin_id or "")
        if handler is None:  # 未实现的内置能力
            raise _not_available()
        if spec.builtin_id in self.HIGH_RISK and not (isinstance(spec.sandbox_policy, dict) and spec.sandbox_policy):
            raise _sandbox_required("sandbox_policy 为空")  # 高风险默认关闭：无策略一律拒绝
        return handler(spec, dict(args or {}), identity)

    # ---- sys.time
    def _time(self, spec: ToolSpec, args: dict, identity: Identity) -> dict:
        name = str(args.get("timezone") or DEFAULT_TIMEZONE).strip()
        tz = _resolve_tz(name)
        now = datetime.now(tz)
        return {"iso": now.isoformat(timespec="seconds"), "date": now.date().isoformat(),
                "time": now.strftime("%H:%M:%S"), "weekday": now.isoweekday(), "timezone": name,
                "utc_offset": now.strftime("%z")}

    # ---- sys.calc
    def _calc(self, spec: ToolSpec, args: dict, identity: Identity) -> dict:
        expression = str(args.get("expression") or "").strip()
        return {"expression": expression, "result": safe_calc(expression)}

    # ---- sys.export
    def _export_store(self) -> ExportStore | None:
        if self._export_store_factory is not None:
            return self._export_store_factory()
        if self.data_dir is None:
            return None
        return ExportStore(data_dir=self.data_dir, tenant_id=self.tenant_id)

    def _export(self, spec: ToolSpec, args: dict, identity: Identity) -> dict:
        from oa_agent.executor.export_formats import (
            CONTENT_TYPES, encode_export, normalize_format, safe_filename, sanitize_export_content,
        )

        content = args.get("content")
        # 与对话路径一致：只剥思考包裹；业务正文来源由 expand 层优先用观测保证
        if isinstance(content, str):
            content = sanitize_export_content(content)

        def _as_list(value):
            if isinstance(value, list):
                return value
            if isinstance(value, str) and value.strip():
                try:
                    import json as _json
                    parsed = _json.loads(value)
                except Exception:
                    return None
                return parsed if isinstance(parsed, list) else None
            return None

        headers = _as_list(args.get("headers"))
        rows = _as_list(args.get("rows"))
        has_table = headers is not None or rows is not None
        if not has_table and (not isinstance(content, str) or not content):
            raise _invalid("缺少参数 content（或提供 headers+rows）")
        raw_fn = args.get("filename")
        fmt = normalize_format(args.get("format"), str(raw_fn or ""))
        if raw_fn is None or (isinstance(raw_fn, str) and not str(raw_fn).strip()):
            from oa_agent.executor.xlsx_export import suggest_export_filename
            stem = suggest_export_filename(content if isinstance(content, str) else "导出")
            filename = safe_filename(stem, ext=fmt)
        else:
            filename = safe_filename(raw_fn, ext=fmt)
        data = encode_export(
            fmt=fmt,
            content=content if isinstance(content, str) else None,
            headers=headers,
            rows=rows,
        )
        return self._register_export_bytes(data, filename, CONTENT_TYPES.get(fmt, "application/octet-stream"), identity)

    def _export_bundle(self, spec: ToolSpec, args: dict, identity: Identity) -> dict:
        from oa_agent.executor.export_formats import CONTENT_TYPES, encode_zip, safe_filename

        files = args.get("files")
        if not isinstance(files, list) or not files:
            raise _invalid("缺少参数 files（文件列表）")
        if len(files) > 20:
            raise _invalid("一次最多打包 20 个文件；请拆分后重试")
        data = encode_zip(files)
        filename = safe_filename(args.get("filename") or "导出包", ext="zip")
        return self._register_export_bytes(data, filename, CONTENT_TYPES["zip"], identity)

    def _register_export_bytes(self, data: bytes, filename: str, content_type: str, identity: Identity) -> dict:
        if len(data) > EXPORT_MAX_BYTES:
            raise _invalid(
                f"导出内容不能超过 {EXPORT_MAX_BYTES // (1024 * 1024)} MB；"
                "请缩小内容、筛选后再导出，或拆成多个文件 / 使用 export_bundle"
            )
        store = self._export_store()
        if store is None or self.session_factory is None:
            raise _not_available()
        ticket = secrets.token_urlsafe(18)
        file_id = new_export_file_id()
        storage, object_key = store.put(ticket, data)
        try:
            with self.session_factory() as db:
                with db.begin():
                    db.add(ExportFile(
                        file_id=file_id,
                        tenant_id=self.tenant_id,
                        ticket=ticket,
                        oa=identity.oa,
                        thread_id=_optional_text(getattr(identity, "thread_id", None)),
                        run_id=_optional_text(getattr(identity, "run_id", None)),
                        filename=filename,
                        size_bytes=len(data),
                        content_type=content_type or _export_content_type(filename),
                        storage=storage,
                        object_key=object_key,
                        origin="export",
                    ))
        except Exception as exc:
            log.warning("export register failed: %s", type(exc).__name__)
            store.delete(storage, object_key)
            raise
        return {"ticket": ticket, "filename": filename, "size_bytes": len(data), "file_id": file_id}

    def _owned_upload(self, file_id: str, identity: Identity) -> ExportFile:
        if self.session_factory is None:
            raise _not_available()
        fid = str(file_id or "").strip()
        if not fid:
            raise _invalid("缺少参数 file_id")
        with self.session_factory() as db:
            row = db.execute(
                sa.select(ExportFile).where(
                    ExportFile.tenant_id == self.tenant_id,
                    ExportFile.file_id == fid,
                    ExportFile.oa == identity.oa,
                    ExportFile.origin == "upload",
                )
            ).scalar_one_or_none()
        if row is None:
            raise ToolError("NOT_FOUND", "文件不存在", user_message="文件不存在")
        return row

    def _sheet_profile(self, spec: ToolSpec, args: dict, identity: Identity) -> dict:
        from oa_agent.chat.sheet_index import STATUS_READY, load_profile

        if self.data_dir is None:
            raise _not_available()
        row = self._owned_upload(str(args.get("file_id") or ""), identity)
        if (row.index_status or "") != STATUS_READY:
            return {
                "file_id": row.file_id,
                "index_status": row.index_status or "pending",
                "index_error": row.index_error,
                "note": "索引未就绪：可稍后再查，或先用已有摘要/请员工说明筛选条件；不要只说处理不了。",
            }
        profile = load_profile(self.data_dir, self.tenant_id, row.file_id) or {}
        return {
            "file_id": row.file_id,
            "filename": row.filename,
            "index_status": STATUS_READY,
            "row_count": row.row_count or profile.get("row_count"),
            "sheets": profile.get("sheets") or [],
            "note": "请用 sys.sheet_query 对 s_<sheet> 视图做只读 SQL；除高敏字段外数据原样可见。",
        }

    def _sheet_query(self, spec: ToolSpec, args: dict, identity: Identity) -> dict:
        from oa_agent.chat.sheet_index import STATUS_READY
        from oa_agent.chat.sheet_query import run_query

        if self.data_dir is None:
            raise _not_available()
        row = self._owned_upload(str(args.get("file_id") or ""), identity)
        if (row.index_status or "") != STATUS_READY:
            raise ToolError(
                "SHEET_NOT_READY",
                f"索引状态={row.index_status or 'pending'}",
                user_message="表格仍在解析，请稍后再问或换条件继续",
            )
        return run_query(
            data_dir=self.data_dir,
            tenant_id=self.tenant_id,
            file_id=row.file_id,
            sql=str(args.get("sql") or ""),
        )

    def get_export_by_ticket(self, ticket: str) -> tuple[bytes, str] | None:
        """仅凭 ticket 读取导出对象（匿名预览/下载）。不删行。"""
        if not _TICKET_RE.match(ticket or ""):
            return None
        store = self._export_store()
        if store is None or self.session_factory is None:
            return None
        try:
            with self.session_factory() as db:
                row = db.execute(
                    sa.select(ExportFile).where(
                        ExportFile.tenant_id == self.tenant_id,
                        ExportFile.ticket == ticket,
                    )
                ).scalar_one_or_none()
                if row is None or row.origin != "export":
                    return None
                storage, object_key, filename = row.storage, row.object_key, row.filename
            data = store.get(storage, object_key)
        except Exception as exc:
            log.warning("export read failed: %s", type(exc).__name__)
            return None
        return data, filename or "导出.txt"

    def take_export(self, ticket: str, oa: str) -> tuple[bytes, str] | None:
        """按表登记校验本人后读取对象。不删除行、不删除对象；他人或不存在返回 None。"""
        if not _TICKET_RE.match(ticket or ""):
            return None
        store = self._export_store()
        if store is None or self.session_factory is None:
            return None
        try:
            with self.session_factory() as db:
                row = db.execute(
                    sa.select(ExportFile).where(
                        ExportFile.tenant_id == self.tenant_id,
                        ExportFile.ticket == ticket,
                    )
                ).scalar_one_or_none()
                if row is None or row.oa != oa or row.origin != "export":
                    return None
                storage, object_key, filename = row.storage, row.object_key, row.filename
            data = store.get(storage, object_key)
        except Exception as exc:
            log.warning("export read failed: %s", type(exc).__name__)
            return None
        return data, filename or "导出.txt"

    # ---- sys.memory
    def _memory(self, spec: ToolSpec, args: dict, identity: Identity) -> dict:
        from oa_agent.chat import memory_store as ms
        from oa_agent.chat.memory_guard import filter_injection_rows, is_blocked_memory_text

        if self.session_factory is None:
            raise _not_available()
        action = str(args.get("action") or "list").strip()
        if action not in ("add", "list", "forget"):
            raise _invalid("action 取值无效")
        scope = {"tenant_id": self.tenant_id, "oa": identity.oa}
        try:
            with self.session_factory() as db:
                if action == "list":
                    rows, _ = ms.list_active(db, limit=MEMORY_LIST_LIMIT, offset=0, **scope)
                    rows = filter_injection_rows(rows)
                    return {"items": [{"memory_id": r.memory_id, "kind": r.kind, "text": r.text} for r in rows]}
                text = str(args.get("text") or "").strip()
                if not text:
                    raise _invalid("缺少参数 text")
                if action == "add":
                    if is_blocked_memory_text(text):
                        raise ToolError("MEMORY_REJECTED", "记忆内容含越权/注入短语",
                                        user_message="这类内容不能记入长期记忆")
                    with db.begin():
                        row = ms.add_memory(db, kind=str(args.get("kind") or "note"), text=text, **scope)
                        return {"added": True, "memory_id": row.memory_id}
                with db.begin():
                    target = ms.forget_by_match(db, match_text=text, **scope)
                    return {"forgotten": target is not None, "memory_id": target.memory_id if target else None}
        except AppError as exc:
            raise ToolError("MEMORY_REJECTED", exc.message, user_message=exc.message) from exc

    # ---- sys.http
    def _global(self, group: str, key: str) -> Any:
        if self.global_setting is None:
            return None
        try:
            return self.global_setting(group, key)
        except Exception:  # noqa: BLE001 —— 全局配置读取失败按「未配置」处理（更严格）
            return None

    def _http(self, spec: ToolSpec, args: dict, identity: Identity) -> dict:
        policy = spec.sandbox_policy
        hosts = _str_list(policy.get("http_allow_hosts")) or _str_list(self._global("runtime", "http_allow_hosts"))
        if not hosts:
            raise _sandbox_required("http_allow_hosts 为空")
        methods = {m.upper() for m in _str_list(policy.get("http_methods"))} or {"GET"}
        method = str(args.get("method") or "GET").strip().upper()
        if method not in HTTP_ALLOWED_METHODS or method not in methods:
            raise ToolError("METHOD_NOT_ALLOWED", f"方法不在允许列表：{method}", user_message="该请求方式未被允许")
        url = _check_url(str(args.get("url") or ""), hosts)
        limit = _bounded_int(policy.get("http_max_response_bytes"), HTTP_DEFAULT_MAX_BYTES, 1, HTTP_HARD_MAX_BYTES)
        body = args.get("body")
        kwargs: dict[str, Any] = {}
        if body is not None:
            if method == "GET" or method == "HEAD":
                raise _invalid("GET/HEAD 不能带 body")
            kwargs["json"] = body
        # 不带员工 Authorization / oa；不跟随重定向（避免经 302 越过白名单）
        status, raw, truncated, ctype = _fetch(method, url, timeout=spec.timeout_seconds, limit=limit, **kwargs)
        body, flags = _clean_body(raw, ctype)
        return {"status": status, "content_type": ctype, "body": body, "truncated": truncated,
                "size_bytes": len(raw), "guard_flags": sorted(flags)}

    # ---- sys.web_search
    def _web_search(self, spec: ToolSpec, args: dict, identity: Identity) -> dict:
        policy = spec.sandbox_policy
        endpoint = str(policy.get("search_endpoint") or "").strip()
        if not endpoint.lower().startswith("https://"):
            raise _sandbox_required("search_endpoint 未配置或非 https")
        query = str(args.get("query") or "").strip()
        if not query:
            raise _invalid("缺少参数 query")
        if len(query) > 300:
            raise _invalid("query 不能超过 300 字")
        key = self._search_key()
        if not key:
            raise _not_available()  # 无供应商 key：不可用
        count = _bounded_int(policy.get("search_max_results"), SEARCH_DEFAULT_RESULTS, 1, SEARCH_HARD_MAX_RESULTS)
        header = str(policy.get("search_key_header") or "Authorization").strip()
        value = f"Bearer {key}" if header.lower() == "authorization" else key
        status, raw, _, ctype = _fetch("GET", endpoint, timeout=spec.timeout_seconds, limit=HTTP_HARD_MAX_BYTES // 4,
                                       params={"q": query, "count": count}, headers={header: value})
        if status >= 400:
            raise ToolError("UPSTREAM_HTTP_ERROR", f"搜索供应商返回 HTTP {status}", http_status=status,
                            user_message="搜索服务暂时不可用")
        try:
            data = json.loads(raw.decode("utf-8", errors="replace"))
        except ValueError:
            raise ToolError("UPSTREAM_BAD_RESPONSE", "搜索供应商返回非 JSON", user_message="搜索服务暂时不可用") from None
        items = data.get("results") if isinstance(data, dict) else None
        if items is None and isinstance(data, dict) and isinstance(data.get("web"), dict):
            items = data["web"].get("results")
        results = []
        flags: set[str] = set()
        for it in (items or [])[:count]:
            if not isinstance(it, dict):
                continue
            row = {}
            for field, val, cap in (("title", it.get("title"), 200), ("url", it.get("url"), 500),
                                    ("snippet", it.get("snippet") or it.get("description"), 500)):
                clean, f = scrub_html_with_flags(str(val or ""))
                row[field] = clean[:cap]
                flags |= f
            results.append(row)
        return {"query": query, "results": results, "guard_flags": sorted(flags)}

    def _search_key(self) -> str | None:
        if self.vault is None or self.session_factory is None:
            return None
        with self.session_factory() as db:
            return self.vault.reveal(db, SEARCH_SECRET_NAME) or None

    # ---- sys.fs_read / sys.fs_write
    def _sandbox_root(self) -> Path:
        if self.data_dir is None:
            raise _not_available()
        return self.data_dir / "sandbox" / _safe_segment(self.tenant_id)

    def _resolve_in_sandbox(self, raw: object) -> tuple[Path, str]:
        root = self._sandbox_root()
        rel = raw if isinstance(raw, str) else ""
        if not rel.strip():
            raise _invalid("缺少参数 path")
        if "\x00" in rel or len(rel) > 255:
            raise _invalid("path 无效")
        norm = rel.replace("\\", "/")
        if norm.startswith("/") or _DRIVE_RE.match(norm) or ".." in norm.split("/"):
            raise ToolError("PATH_NOT_ALLOWED", "路径越出沙箱", user_message="该路径不被允许")
        root_res = root.resolve()
        target = (root_res / norm).resolve()  # 解析符号链接后再校验
        if target != root_res and root_res not in target.parents:
            raise ToolError("PATH_NOT_ALLOWED", "路径越出沙箱", user_message="该路径不被允许")
        if target == root_res:
            raise _invalid("path 必须指向文件")
        return target, norm

    def _fs_read(self, spec: ToolSpec, args: dict, identity: Identity) -> dict:
        target, norm = self._resolve_in_sandbox(args.get("path"))
        limit = _bounded_int(spec.sandbox_policy.get("fs_max_read_bytes"), FS_DEFAULT_MAX_READ, 1, HTTP_HARD_MAX_BYTES)
        if not target.is_file():
            raise ToolError("NOT_FOUND", "文件不存在", user_message="文件不存在")
        with target.open("rb") as fh:
            data = fh.read(limit + 1)
        truncated = len(data) > limit
        text, flags = _clean_body(data[:limit], "text/html" if norm.lower().endswith((".html", ".htm")) else "")
        return {"path": norm, "content": text, "truncated": truncated, "guard_flags": sorted(flags)}

    def _fs_write(self, spec: ToolSpec, args: dict, identity: Identity) -> dict:
        target, norm = self._resolve_in_sandbox(args.get("path"))
        content = args.get("content")
        if not isinstance(content, str):
            raise _invalid("缺少参数 content")
        data = content.encode("utf-8")
        limit = _bounded_int(spec.sandbox_policy.get("fs_max_write_bytes"), FS_DEFAULT_MAX_WRITE, 1,
                             HTTP_HARD_MAX_BYTES)
        if len(data) > limit:
            raise _invalid(f"写入内容不能超过 {limit} 字节")
        if target.is_dir():
            raise _invalid("path 指向目录")
        target.parent.mkdir(parents=True, exist_ok=True)
        root_res = self._sandbox_root().resolve()
        if root_res not in target.parent.resolve().parents and target.parent.resolve() != root_res:
            raise ToolError("PATH_NOT_ALLOWED", "路径越出沙箱", user_message="该路径不被允许")
        target.write_bytes(data)
        return {"path": norm, "written": True, "size_bytes": len(data)}

    # ---- sys.skill_create / sys.skill_update（确认后才落盘）
    SKILL_MD_MAX_CHARS = 100_000
    SKILL_CONFIRM_TTL_SEC = 1800
    SKILL_CONFIRM_WORKFLOW = "skill_pack_confirm@1"

    def _skill_create(self, spec: ToolSpec, args: dict, identity: Identity) -> dict:
        return self._skill_pack_propose(action="create", args=args, identity=identity)

    def _skill_update(self, spec: ToolSpec, args: dict, identity: Identity) -> dict:
        return self._skill_pack_propose(action="update", args=args, identity=identity)

    def _require_run_context(self, identity: Identity):
        run_id = _optional_text(getattr(identity, "run_id", None))
        if not run_id:
            raise _invalid("缺少运行上下文，无法操作子 Agent")
        resolve = self._resolve_run_context
        if resolve is None:
            raise _not_available()
        ctx = resolve(run_id)
        if ctx is None:
            raise _invalid("当前运行上下文不可用（子 Agent 仅在对话 run 内可用）")
        return ctx

    def _subagent_spawn(self, spec: ToolSpec, args: dict, identity: Identity) -> dict:
        from oa_agent.runtime.subagents.api import spawn_and_run

        ctx = self._require_run_context(identity)
        type_name = str(args.get("type") or "general").strip().lower()
        goal = str(args.get("goal") or "").strip()
        if not goal:
            raise _invalid("缺少参数 goal")
        material = str(args.get("input") or "")
        label = str(args.get("label") or "").strip()
        try:
            out = spawn_and_run(
                ctx,
                type_name=type_name,
                goal=goal,
                input_material=material,
                label=label,
            )
        except (ValueError, RuntimeError) as exc:
            raise _invalid(str(exc)) from exc
        return out

    def _subagent_message(self, spec: ToolSpec, args: dict, identity: Identity) -> dict:
        from oa_agent.runtime.subagents.api import message_and_run

        ctx = self._require_run_context(identity)
        sid = str(args.get("subagent_id") or "").strip()
        message = str(args.get("message") or "").strip()
        if not sid:
            raise _invalid("缺少参数 subagent_id")
        if not message:
            raise _invalid("缺少参数 message")
        try:
            return message_and_run(ctx, subagent_id=sid, message=message)
        except (KeyError, RuntimeError, ValueError) as exc:
            raise _invalid(str(exc)) from exc

    def _subagent_destroy(self, spec: ToolSpec, args: dict, identity: Identity) -> dict:
        from oa_agent.runtime.subagents.api import destroy_subagent

        ctx = self._require_run_context(identity)
        sid = str(args.get("subagent_id") or "").strip()
        if not sid:
            raise _invalid("缺少参数 subagent_id")
        try:
            return destroy_subagent(ctx, subagent_id=sid)
        except KeyError as exc:
            raise _invalid(str(exc)) from exc

    @staticmethod
    def _scheduler_enabled(ctx: Any) -> bool:
        cfg = getattr(ctx, "config", None) or {}
        return cfg.get("scheduler_enabled") is True

    def _run_fanout_task(self, ctx: Any, task: Any) -> dict:
        """单路子 Agent 任务：供 FanoutScheduler 与串行降级共用。"""
        from oa_agent.runtime.subagents.api import spawn_and_run

        ev = getattr(task, "cancel_event", None)
        if ev is not None and ev.is_set():
            return {"task_key": task.task_key, "status": "cancelled"}
        cancel = getattr(ctx, "should_cancel", None)
        if callable(cancel) and cancel():
            return {"task_key": task.task_key, "status": "cancelled"}
        try:
            out = spawn_and_run(
                ctx,
                type_name=task.type,
                goal=task.goal,
                input_material=task.input,
                label=task.label,
            )
        except (ValueError, RuntimeError) as exc:
            return {
                "task_key": task.task_key,
                "status": "failed",
                "error": str(exc),
            }
        merged = dict(out)
        merged["task_key"] = task.task_key
        merged.setdefault("status", str(out.get("status") or "done"))
        return merged

    @staticmethod
    def _emit_scheduler_progress(
        ctx: Any,
        *,
        batch_id: str,
        status: str,
        task_key: str | None = None,
    ) -> None:
        rec = getattr(ctx, "recorder", None)
        if rec is None:
            return
        meta: dict[str, str] = {
            "kind": "scheduler",
            "batch_id": batch_id,
            "status": status,
        }
        if task_key:
            meta["task_key"] = task_key
        try:
            rec.event(
                "scheduler_progress",
                node_name="subagent",
                status=status,
                metadata=meta,
            )
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _emit_scheduler_degraded(ctx: Any, *, batch_id: str, reason: str) -> None:
        rec = getattr(ctx, "recorder", None)
        if rec is None:
            return
        try:
            rec.event(
                "scheduler_degraded",
                node_name="subagent",
                status="degraded",
                metadata={
                    "kind": "scheduler",
                    "batch_id": batch_id,
                    "status": "degraded",
                    "reason": reason[:500],
                },
            )
        except Exception:  # noqa: BLE001
            pass

    def _record_batch_scheduler_progress(
        self,
        ctx: Any,
        batch_id: str,
        raw_results: list[dict] | None,
        *,
        phase: str,
    ) -> None:
        """批次调度可观测：提交/完成阶段 + 各 task 终态。"""
        self._emit_scheduler_progress(ctx, batch_id=batch_id, status=phase)
        if not raw_results:
            return
        for row in raw_results:
            key = str(row.get("task_key") or "").strip()
            if not key:
                continue
            st = str(row.get("status") or "unknown")
            self._emit_scheduler_progress(
                ctx, batch_id=batch_id, status=st, task_key=key,
            )

    def _run_batch_serial(self, ctx: Any, specs: list) -> tuple[str, list[dict]]:
        """并行调度不可用时按 depends_on 顺序串行 spawn_and_run。"""
        import uuid

        batch_id = f"batch_{uuid.uuid4().hex[:12]}"
        completed: set[str] = set()
        failed: set[str] = set()
        results: dict[str, dict] = {}
        order = [s.task_key for s in specs]
        changed = True
        while changed:
            changed = False
            for spec in specs:
                key = spec.task_key
                if key in results:
                    continue
                deps = spec.depends_on or []
                if not all(d in completed for d in deps):
                    if any(d in failed for d in deps):
                        row = {"task_key": key, "status": "skipped", "error": "dependency_failed"}
                        results[key] = row
                        failed.add(key)
                        changed = True
                    continue
                row = self._run_fanout_task(ctx, spec)
                results[key] = row
                status = str(row.get("status") or "failed")
                if status in ("timeout", "failed", "cancelled", "need_parent"):
                    failed.add(key)
                else:
                    completed.add(key)
                changed = True
        raw_list = [results[k] for k in order if k in results]
        return batch_id, raw_list

    def _ensure_fanout_scheduler(self, ctx: Any):
        from oa_agent.runtime.subagents.registry import MAX_PARALLEL
        from oa_agent.runtime.subagents.scheduler import (
            FanoutScheduler,
            get_global_slot,
            global_slot_limit_from_config,
        )

        existing = getattr(ctx, "fanout_scheduler", None)
        if existing is not None:
            return existing
        cfg = getattr(ctx, "config", None) or {}
        max_parallel = cfg.get("task_max_parallel")
        if not isinstance(max_parallel, int) or isinstance(max_parallel, bool):
            max_parallel = MAX_PARALLEL
        default_timeout_ms = cfg.get("subagent_task_timeout_ms")
        if not isinstance(default_timeout_ms, int) or isinstance(default_timeout_ms, bool):
            default_timeout_ms = 120_000

        runtime = self

        def run_task(task: Any) -> dict:
            return runtime._run_fanout_task(ctx, task)

        slot_lim = global_slot_limit_from_config(cfg)
        sched = FanoutScheduler(
            max_parallel=max_parallel,
            default_timeout_ms=default_timeout_ms,
            run_task=run_task,
            global_slot=get_global_slot(slot_lim),
        )
        ctx.fanout_scheduler = sched
        return sched

    def _parse_batch_task_specs(self, raw_tasks: list) -> list:
        from oa_agent.runtime.subagents.scheduler import TaskSpec
        from oa_agent.runtime.subagents.types import ALLOWED_TYPES

        specs: list[TaskSpec] = []
        used_keys: set[str] = set()
        for idx, item in enumerate(raw_tasks):
            if not isinstance(item, dict):
                raise _invalid(f"tasks[{idx}] 必须是对象")
            type_name = str(item.get("type") or "general").strip().lower()
            if type_name in self.BATCH_FORBIDDEN_TYPES:
                raise _invalid(self.BATCH_PAGE_MSG)
            if type_name not in ALLOWED_TYPES:
                raise _invalid(f"不支持的子 Agent 类型：{type_name}")
            goal = str(item.get("goal") or "").strip()
            if not goal:
                raise _invalid(f"tasks[{idx}] 缺少 goal")
            task_key = str(item.get("task_key") or "").strip()
            if not task_key:
                task_key = f"t{idx + 1}"
            if task_key in used_keys:
                raise _invalid(f"重复 task_key：{task_key}")
            used_keys.add(task_key)
            depends_raw = item.get("depends_on")
            depends_on: list[str] = []
            if depends_raw is not None:
                if not isinstance(depends_raw, list):
                    raise _invalid(f"tasks[{idx}].depends_on 必须是数组")
                depends_on = [str(d).strip() for d in depends_raw if str(d).strip()]
            timeout_ms = item.get("timeout_ms")
            parsed_timeout: int | None = None
            if timeout_ms is not None:
                try:
                    parsed_timeout = int(timeout_ms)
                except (TypeError, ValueError) as exc:
                    raise _invalid(f"tasks[{idx}].timeout_ms 无效") from exc
            specs.append(
                TaskSpec(
                    task_key=task_key,
                    type=type_name,
                    goal=goal,
                    input=str(item.get("input") or ""),
                    label=str(item.get("label") or "").strip(),
                    depends_on=depends_on,
                    timeout_ms=parsed_timeout,
                )
            )
        if not specs:
            raise _invalid("tasks 不能为空")
        return specs

    @staticmethod
    def _format_batch_text(batch_id: str, task_rows: list[dict], *, degraded: bool = False) -> str:
        head_line = f"【子 Agent 批次】batch_id={batch_id}，共 {len(task_rows)} 项"
        if degraded:
            head_line = f"{head_line}（调度已降级串行）"
        lines = [head_line]
        for row in task_rows:
            key = str(row.get("task_key") or "?")
            status = str(row.get("status") or "unknown")
            head = f"- {key} status={status}"
            verdict = str(row.get("verdict") or "").strip()
            if verdict:
                head = f"{head} verdict={verdict}"
            body = str(
                row.get("result") or row.get("digest") or row.get("error") or ""
            ).strip()
            if len(body) > 600:
                body = body[:600] + "…"
            lines.append(f"{head}\n  {body}" if body else head)
        return "\n".join(lines)

    @staticmethod
    def _truthy_wait(value: object) -> bool:
        if value is True:
            return True
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes")
        return False

    def _subagent_spawn_batch(self, spec: ToolSpec, args: dict, identity: Identity) -> dict:
        from oa_agent.runtime.subagents.batch_observation import build_batch_observation

        ctx = self._require_run_context(identity)
        if not self._scheduler_enabled(ctx):
            raise _invalid("调度器未启用")
        raw_tasks = args.get("tasks")
        if not isinstance(raw_tasks, list):
            raise _invalid("缺少参数 tasks（数组）")
        specs = self._parse_batch_task_specs(raw_tasks)
        planned = [
            {"task_key": s.task_key, "type": s.type, "goal": s.goal, "label": s.label or s.type}
            for s in specs
        ]
        cancel = getattr(ctx, "should_cancel", None)
        should_cancel = cancel if callable(cancel) else None
        wait_now = self._truthy_wait(args.get("wait"))
        degraded = False
        batch_id = ""
        raw_results: list[dict] | None = None
        if wait_now:
            try:
                sched = self._ensure_fanout_scheduler(ctx)
                batch_id = sched.submit(specs)
                self._emit_scheduler_progress(ctx, batch_id=batch_id, status="submitted")
                raw_results = sched.await_batch(batch_id, should_cancel=should_cancel)
                self._record_batch_scheduler_progress(
                    ctx, batch_id, raw_results, phase="batch_done",
                )
            except ValueError as exc:
                raise _invalid(str(exc)) from exc
            except Exception as exc:  # noqa: BLE001
                degraded = True
                log.warning("fanout batch wait failed (%s), serial degrade", type(exc).__name__)
                batch_id, raw_results = self._run_batch_serial(ctx, specs)
                self._emit_scheduler_degraded(ctx, batch_id=batch_id, reason=str(exc))
                self._record_batch_scheduler_progress(
                    ctx, batch_id, raw_results, phase="batch_done",
                )
            obs = build_batch_observation(batch_id, raw_results or [], degraded=degraded)
            obs["text"] = self._format_batch_text(
                batch_id, obs["tasks"], degraded=degraded,
            )
            return obs
        try:
            sched = self._ensure_fanout_scheduler(ctx)
            batch_id = sched.submit(specs)
            self._emit_scheduler_progress(ctx, batch_id=batch_id, status="submitted")
        except ValueError as exc:
            raise _invalid(str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            degraded = True
            log.warning("fanout submit failed (%s), serial degrade", type(exc).__name__)
            batch_id, raw_results = self._run_batch_serial(ctx, specs)
            self._emit_scheduler_degraded(ctx, batch_id=batch_id, reason=str(exc))
            self._record_batch_scheduler_progress(
                ctx, batch_id, raw_results, phase="batch_done",
            )
            obs = build_batch_observation(batch_id, raw_results or [], degraded=degraded)
            obs["text"] = self._format_batch_text(
                batch_id, obs["tasks"], degraded=degraded,
            )
            return obs
        out: dict[str, Any] = {"batch_id": batch_id, "tasks": planned}
        out["text"] = (
            f"已提交子 Agent 批次 {batch_id}（{len(specs)} 个任务）。"
            "可调用 subagent_await 等待结果。"
        )
        return out

    def _subagent_await(self, spec: ToolSpec, args: dict, identity: Identity) -> dict:
        from oa_agent.runtime.subagents.batch_observation import build_batch_observation

        ctx = self._require_run_context(identity)
        if not self._scheduler_enabled(ctx):
            raise _invalid("调度器未启用")
        batch_id = str(args.get("batch_id") or "").strip()
        if not batch_id:
            raise _invalid("缺少参数 batch_id")
        sched = getattr(ctx, "fanout_scheduler", None)
        if sched is None:
            raise _invalid(f"当前 run 未找到批次调度器，无法 await：{batch_id}")
        cancel = getattr(ctx, "should_cancel", None)
        should_cancel = cancel if callable(cancel) else None
        try:
            self._emit_scheduler_progress(ctx, batch_id=batch_id, status="awaiting")
            raw_results = sched.await_batch(batch_id, should_cancel=should_cancel)
            self._record_batch_scheduler_progress(
                ctx, batch_id, raw_results, phase="batch_done",
            )
        except KeyError as exc:
            raise _invalid(str(exc)) from exc
        filter_keys = args.get("task_keys")
        if filter_keys is None:
            filter_keys = args.get("task_ids")
        if isinstance(filter_keys, list) and filter_keys:
            want = {str(k).strip() for k in filter_keys if str(k).strip()}
            raw_results = [r for r in raw_results if str(r.get("task_key") or "") in want]
        obs = build_batch_observation(batch_id, raw_results, degraded=False)
        obs["text"] = self._format_batch_text(batch_id, obs["tasks"], degraded=False)
        return obs

    def _skill_pack_propose(self, *, action: str, args: dict, identity: Identity) -> dict:
        """校验草稿并签发确认卡；确认前不写入个人 Skill 库。"""
        if self.data_dir is None or self.session_factory is None:
            raise _not_available()
        run_id = _optional_text(getattr(identity, "run_id", None))
        if not run_id:
            raise _invalid("缺少运行上下文，无法发起 Skill 确认")
        skill_md = args.get("skill_md")
        if not isinstance(skill_md, str) or len(skill_md.strip()) < 10:
            raise _invalid("缺少参数 skill_md（完整 SKILL.md 文本）")
        if len(skill_md) > self.SKILL_MD_MAX_CHARS:
            raise _invalid(f"skill_md 不能超过 {self.SKILL_MD_MAX_CHARS} 字符")
        from oa_agent.runtime import confirmation
        from oa_agent.skills import service as skill_packs
        from oa_agent.skills.parse import SkillMdError, parse_skill_md

        try:
            parsed = parse_skill_md(skill_md)
        except SkillMdError as exc:
            raise _invalid(exc.message) from exc
        name = parsed["name"]
        description = parsed.get("description") or ""
        pack_id: int | None = None
        try:
            with self.session_factory() as db, db.begin():
                if action == "create":
                    existing = skill_packs.get_pack_by_name(db, tenant_id=self.tenant_id, name=name)
                    if existing is not None:
                        raise AppError(409, "ALREADY_EXISTS", f"Skill 名 {name} 已被占用")
                    reason = f"确认创建个人 Skill「{name}」"
                elif action == "update":
                    want = str(args.get("name") or "").strip().lower()
                    if not want:
                        raise _invalid("缺少参数 name")
                    if want != name:
                        raise _invalid("参数 name 须与 SKILL.md frontmatter 的 name 一致")
                    pack = skill_packs.get_pack_by_name(db, tenant_id=self.tenant_id, name=want)
                    if pack is None:
                        raise AppError(404, "NOT_FOUND", f"Skill「{want}」不存在")
                    if pack.kind != "user" or pack.owner_oa != identity.oa:
                        raise AppError(403, "FORBIDDEN", "只能更新本人创建的个人 Skill")
                    pack_id = pack.id
                    reason = f"确认更新个人 Skill「{name}」"
                else:
                    raise _invalid(f"未知动作：{action}")
                payload = {
                    "kind": "skill_pack",
                    "action": action,
                    "skill_md": skill_md,
                    "name": name,
                    "description": description,
                    "pack_id": pack_id,
                }
                issued = confirmation.issue(
                    db,
                    self.tenant_id,
                    run_id=run_id,
                    oa=identity.oa,
                    workflow_version=self.SKILL_CONFIRM_WORKFLOW,
                    payload=payload,
                    reason=reason,
                    ttl_seconds=self.SKILL_CONFIRM_TTL_SEC,
                )
        except AppError as exc:
            raise ToolError(exc.code, exc.message, user_message=exc.message) from exc
        preview = {
            "kind": "skill_pack",
            "action": action,
            "name": name,
            "description": description,
            "skill_md": skill_md,
            "pack_id": pack_id,
        }
        verb = "创建" if action == "create" else "更新"
        return {
            "pending_confirmation": True,
            "confirm_kind": "skill_pack",
            "task_id": issued.task_id,
            "token": issued.token,
            "expire_at": issued.expire_at.isoformat(),
            "preview": preview,
            "text": (
                f"已起草个人 Skill「{name}」的{verb}内容，请员工在确认卡中确认后才会写入「我的 Skill」。"
                "在确认前不要声称已保存成功。"
            ),
        }

    # ---- sys.skill（DSH：按 name 重读 SKILL.md）
    def _skill(self, spec: ToolSpec, args: dict, identity: Identity) -> dict:
        if self.data_dir is None or self.session_factory is None:
            raise _not_available()
        name = str(args.get("name") or "").strip().lower()
        if not name:
            raise _invalid("缺少参数 name")
        from oa_agent.skills.service import (
            bump_invoke,
            enabled_packs_for,
            find_enabled_pack,
            load_skill_body,
            render_skill_content,
            resource_hint_for_pack,
        )

        with self.session_factory() as db:
            packs = enabled_packs_for(db, tenant_id=self.tenant_id, oa=identity.oa)
            pack = find_enabled_pack(packs, name)
            if pack is None:
                raise ToolError("NOT_FOUND", f"Skill 未启用：{name}", user_message=f"Skill 不可用：{name}")
            if pack.disable_model_invocation:
                raise ToolError(
                    "FORBIDDEN",
                    f"Skill 禁止模型调用：{name}",
                    user_message=f"该 Skill 仅可通过用户 /{name} 调用",
                )
            body = load_skill_body(db, self.data_dir, pack.id)
            hint = resource_hint_for_pack(pack)
            text = render_skill_content(name=pack.name, instructions=body, resource_hint=hint)
            pack_id = pack.id
        try:
            with self.session_factory() as db, db.begin():
                bump_invoke(db, pack_id)
        except Exception:  # noqa: BLE001
            log.exception("skill 调用计数失败 pack_id=%s", pack_id)
        return {"name": name, "text": text}

    # ---- sys.skill_read（包内 references/assets/根文档）
    def _skill_read(self, spec: ToolSpec, args: dict, identity: Identity) -> dict:
        if self.data_dir is None or self.session_factory is None:
            raise _not_available()
        skill_name = str(args.get("skill") or "").strip().lower()
        rel = str(args.get("path") or "").strip()
        if not skill_name or not rel:
            raise _invalid("缺少参数 skill 或 path")
        from oa_agent.db.models import SkillPack, SkillPackVersion
        from oa_agent.errors import AppError
        from oa_agent.skills.service import (
            enabled_packs_for,
            find_enabled_pack,
            pack_bundle_dir,
            read_skill_resource,
        )

        with self.session_factory() as db:
            packs = enabled_packs_for(db, tenant_id=self.tenant_id, oa=identity.oa)
            pack_state = find_enabled_pack(packs, skill_name)
            if pack_state is None:
                raise ToolError("NOT_FOUND", f"Skill 未启用：{skill_name}", user_message=f"Skill 不可用：{skill_name}")
            pack = db.get(SkillPack, pack_state.id)
            if pack is None or not pack.current_version_id:
                raise ToolError("NOT_FOUND", "Skill 包不存在", user_message="Skill 不可用")
            version = db.get(SkillPackVersion, pack.current_version_id)
            if version is None or not version.storage_path:
                raise ToolError("NOT_FOUND", "Skill 包无版本", user_message="Skill 不可用")
            bundle = pack_bundle_dir(self.data_dir, version.storage_path)
        try:
            out = read_skill_resource(bundle, rel)
        except AppError as exc:
            raise ToolError(exc.code, exc.message, user_message=exc.message) from exc
        return {
            "skill": skill_name,
            "path": out["path"],
            "content": out["content"],
            "truncated": out["truncated"],
            "text": f'<skill_resource skill="{skill_name}" path="{out["path"]}">\n{out["content"]}\n</skill_resource>',
        }

    # ---- sys.skill_exec / sys.script（共用沙箱解释器执行）
    def _skill_exec(self, spec: ToolSpec, args: dict, identity: Identity) -> dict:
        if self.data_dir is None or self.session_factory is None:
            raise _not_available()
        skill_name = str(args.get("skill") or "").strip().lower()
        script = str(args.get("script") or "").strip().replace("\\", "/")
        if not skill_name or not script:
            raise _invalid("缺少参数 skill 或 script")
        if ".." in script.split("/") or not SKILL_EXEC_SCRIPT_RE.fullmatch(script):
            raise _invalid("script 路径无效")
        suffix = Path(script).suffix.lower()
        interpreter = SKILL_EXEC_INTERPRETERS.get(suffix)
        allowed = spec.sandbox_policy.get("skill_exec_interpreters") or ["python", "node"]
        if interpreter is None or interpreter not in allowed:
            raise _invalid(f"不支持的脚本类型：{suffix or '(无扩展名)'}")
        from oa_agent.db.models import SkillPack, SkillPackVersion
        from oa_agent.skills.service import bump_invoke, pack_bundle_dir

        with self.session_factory() as db:
            pack = db.scalar(
                sa.select(SkillPack).where(
                    SkillPack.tenant_id == self.tenant_id, SkillPack.name == skill_name,
                )
            )
            if pack is None or not pack.current_version_id:
                raise ToolError("NOT_FOUND", "Skill 包不存在", user_message="Skill 不可用")
            version = db.get(SkillPackVersion, pack.current_version_id)
            if version is None or not version.storage_path:
                raise ToolError("NOT_FOUND", "Skill 包无版本", user_message="Skill 不可用")
            bundle = pack_bundle_dir(self.data_dir, version.storage_path)
            pack_id = pack.id

        script_src = (bundle / script).resolve()
        if not str(script_src).startswith(str(bundle.resolve())) or not script_src.is_file():
            # 列出包内真实脚本，避免模型编造路径后只看到「脚本不存在」
            available = sorted(
                p.relative_to(bundle).as_posix()
                for p in bundle.rglob("*")
                if p.is_file() and p.suffix.lower() in {".py", ".js"}
                and "scripts/" in p.relative_to(bundle).as_posix()
            )[:20]
            hint = "、".join(available) if available else "（无）"
            raise ToolError(
                "NOT_FOUND",
                f"脚本不存在：{script}",
                user_message=f"Skill 脚本不存在：{script}。可用脚本：{hint}。"
                "若只需提取上传文件正文，请直接根据附件内容回答，无需调用脚本。",
            )

        run_id, work = self._new_run_dir(identity)
        skill_copy = work / "skill"
        if skill_copy.exists():
            shutil.rmtree(skill_copy)
        shutil.copytree(bundle, skill_copy)
        script_in_run = (skill_copy / script).resolve()
        if not str(script_in_run).startswith(str(skill_copy.resolve())):
            raise ToolError("PATH_NOT_ALLOWED", "脚本路径越界", user_message="该路径不被允许")

        timeout = _bounded_int(
            spec.sandbox_policy.get("skill_exec_timeout_seconds"),
            SKILL_EXEC_DEFAULT_TIMEOUT, 1, SKILL_EXEC_HARD_TIMEOUT,
        )
        out_limit = _bounded_int(
            spec.sandbox_policy.get("skill_exec_max_output_bytes"),
            SKILL_EXEC_DEFAULT_OUTPUT, 1024, HTTP_HARD_MAX_BYTES,
        )
        result = self._run_sandboxed(
            interpreter=interpreter,
            script_path=script_in_run,
            work=work,
            run_id=run_id,
            oa=identity.oa,
            argv=_parse_argv(args.get("argv")),
            stdin_text=args.get("stdin") if isinstance(args.get("stdin"), str) else None,
            timeout=timeout,
            out_limit=out_limit,
            extra_env={"SKILL_ROOT": str(skill_copy), "PYTHONPATH": str(skill_copy)},
            artifact_skip_prefixes=("skill/",),
            timeout_user_message="Skill 脚本执行超时",
            start_user_message="Skill 脚本无法执行",
        )
        try:
            with self.session_factory() as db, db.begin():
                bump_invoke(db, pack_id)
        except Exception:  # noqa: BLE001
            log.exception("skill_exec 调用计数失败 pack_id=%s", pack_id)
        return {"skill": skill_name, "script": script, **result}

    def _script(self, spec: ToolSpec, args: dict, identity: Identity) -> dict:
        """模型当场编写的 Python / Node 脚本，写入员工沙箱 run 目录后执行。"""
        if self.data_dir is None:
            raise _not_available()
        language = SCRIPT_LANG_ALIASES.get(str(args.get("language") or "").strip().lower())
        allowed = spec.sandbox_policy.get("script_interpreters") or ["python", "node"]
        if language is None or language not in allowed:
            raise _invalid("language 须为 python 或 node")
        code = args.get("code")
        if not isinstance(code, str) or not code.strip():
            raise _invalid("缺少参数 code")
        max_code = _bounded_int(
            spec.sandbox_policy.get("script_max_code_bytes"),
            SCRIPT_DEFAULT_MAX_CODE, 256, SCRIPT_HARD_MAX_CODE,
        )
        code_bytes = code.encode("utf-8")
        if len(code_bytes) > max_code:
            raise _invalid(f"源码不能超过 {max_code} 字节")

        run_id, work = self._new_run_dir(identity)
        entry = SCRIPT_ENTRY_FILES[language]
        script_path = (work / entry).resolve()
        if not str(script_path).startswith(str(work)):
            raise ToolError("PATH_NOT_ALLOWED", "脚本路径越界", user_message="该路径不被允许")
        script_path.write_bytes(code_bytes)

        timeout = _bounded_int(
            spec.sandbox_policy.get("script_timeout_seconds"),
            SCRIPT_DEFAULT_TIMEOUT, 1, SCRIPT_HARD_TIMEOUT,
        )
        out_limit = _bounded_int(
            spec.sandbox_policy.get("script_max_output_bytes"),
            SCRIPT_DEFAULT_OUTPUT, 1024, HTTP_HARD_MAX_BYTES,
        )
        result = self._run_sandboxed(
            interpreter=language,
            script_path=script_path,
            work=work,
            run_id=run_id,
            oa=identity.oa,
            argv=_parse_argv(args.get("argv")),
            stdin_text=args.get("stdin") if isinstance(args.get("stdin"), str) else None,
            timeout=timeout,
            out_limit=out_limit,
            extra_env={},
            artifact_skip_prefixes=(entry,),
            timeout_user_message="脚本执行超时",
            start_user_message="脚本无法执行",
        )
        return {"language": language, "entry": entry, **result}

    def _new_run_dir(self, identity: Identity) -> tuple[str, Path]:
        if self.data_dir is None:
            raise _not_available()
        run_id = secrets.token_hex(8)
        work = (
            self.data_dir / "sandbox" / _safe_segment(self.tenant_id) / _safe_segment(identity.oa)
            / "runs" / run_id
        ).resolve()
        work.mkdir(parents=True, exist_ok=True)
        return run_id, work

    def _run_sandboxed(
        self,
        *,
        interpreter: str,
        script_path: Path,
        work: Path,
        run_id: str,
        oa: str,
        argv: list[str],
        stdin_text: str | None,
        timeout: int,
        out_limit: int,
        extra_env: dict[str, str],
        artifact_skip_prefixes: tuple[str, ...],
        timeout_user_message: str,
        start_user_message: str,
    ) -> dict:
        from oa_agent.bootstrap.runtime_check import resolve_interpreter

        exe = resolve_interpreter(interpreter)
        if not exe:
            raise ToolError(
                "TOOL_NOT_AVAILABLE",
                f"未找到解释器 {interpreter}",
                user_message="执行环境未就绪（请安装 Python / Node.js 后重启服务）",
            )
        env = {
            "PATH": str(Path(exe).parent),
            "LANG": "C.UTF-8",
            "HOME": str(work),
            "TMPDIR": str(work),
            "WORKDIR": str(work),
            "PYTHONNOUSERSITE": "1",
            **extra_env,
        }
        if interpreter == "python" and "PYTHONPATH" not in env:
            env["PYTHONPATH"] = str(work)
        try:
            completed = subprocess.run(
                [exe, str(script_path), *argv],
                cwd=str(work),
                input=stdin_text,
                capture_output=True,
                text=True,
                timeout=timeout,
                env=env,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise ToolError("TIMEOUT", f"脚本超时（>{timeout}s）", user_message=timeout_user_message) from exc
        except OSError as exc:
            raise ToolError(
                "TOOL_NOT_AVAILABLE", f"无法启动脚本：{exc}", user_message=start_user_message,
            ) from exc

        def _clip(text: str) -> tuple[str, bool]:
            raw = (text or "").encode("utf-8", errors="replace")
            if len(raw) <= out_limit:
                return text or "", False
            return raw[:out_limit].decode("utf-8", errors="replace"), True

        stdout, out_trunc = _clip(completed.stdout or "")
        stderr, err_trunc = _clip(completed.stderr or "")
        artifacts: list[str] = []
        for path in work.rglob("*"):
            if not path.is_file():
                continue
            rel = path.relative_to(work).as_posix()
            if any(rel == p or rel.startswith(p if p.endswith("/") else p + "/") for p in artifact_skip_prefixes):
                continue
            artifacts.append(rel)
        return {
            "exit_code": completed.returncode,
            "stdout": stdout,
            "stderr": stderr,
            "stdout_truncated": out_trunc,
            "stderr_truncated": err_trunc,
            "workdir": f"sandbox/{_safe_segment(self.tenant_id)}/{_safe_segment(oa)}/runs/{run_id}",
            "artifacts": artifacts[:50],
            "ok": completed.returncode == 0,
        }

    # ---- sys.cron（只登记，不执行任何命令）
    def _cron_kv(self) -> Any:
        if self.kv is None:
            raise _not_available()
        return getattr(self.kv, "current", self.kv)

    def _cron(self, spec: ToolSpec, args: dict, identity: Identity) -> dict:
        extra = set(args) - CRON_ARGS
        if extra:
            raise _invalid("不支持的参数：" + ",".join(sorted(map(str, extra))))
        action = str(args.get("action") or "list").strip()
        if action not in ("add", "list", "remove"):
            raise _invalid("action 取值无效")
        kv = self._cron_kv()
        key = f"builtin:cron:{self.tenant_id}:{identity.oa}"
        try:
            jobs = json.loads(kv.get(key) or "[]")
        except ValueError:
            jobs = []
        if action == "list":
            return {"items": jobs}
        if action == "remove":
            job_id = str(args.get("job_id") or "").strip()
            kept = [j for j in jobs if j.get("job_id") != job_id]
            if len(kept) != len(jobs):
                kv.set(key, json.dumps(kept, ensure_ascii=False), CRON_KV_TTL)
            return {"removed": len(kept) != len(jobs), "job_id": job_id}
        workflow = str(args.get("workflow") or "").strip()
        if not _WORKFLOW_RE.match(workflow):
            raise _invalid("workflow 名称无效")
        expr = _validate_cron(args.get("cron"))
        if not self._is_published_workflow(workflow):
            raise _invalid("只能登记已发布的 workflow")
        max_jobs = _bounded_int(spec.sandbox_policy.get("cron_max_jobs"), CRON_DEFAULT_MAX_JOBS, 1, 200)
        if len(jobs) >= max_jobs:
            raise _invalid(f"定时任务不能超过 {max_jobs} 个")
        job = {"job_id": secrets.token_hex(6), "workflow": workflow, "cron": expr,
               "created_at": int(time.time())}
        jobs.append(job)
        kv.set(key, json.dumps(jobs, ensure_ascii=False), CRON_KV_TTL)
        # 登记即止：本运行时不含调度器，不执行 workflow 或任何命令
        return {"added": True, "job_id": job["job_id"], "workflow": workflow, "cron": expr, "executes": False}

    def _is_published_workflow(self, workflow: str) -> bool:
        from oa_agent.db.models import WorkflowVersion

        if self.session_factory is None:
            raise _not_available()
        with self.session_factory() as db:
            return db.scalar(sa.select(WorkflowVersion.id).where(
                WorkflowVersion.tenant_id == self.tenant_id, WorkflowVersion.workflow_id == workflow,
                WorkflowVersion.status == "published").limit(1)) is not None


def _parse_argv(value: object) -> list[str]:
    if isinstance(value, list):
        return [str(a) for a in value][:40]
    if isinstance(value, str) and value.strip():
        return shlex.split(value.strip())[:40]
    return []


def _str_list(value: object) -> list[str]:
    if isinstance(value, str):
        value = [value]
    return [str(v).strip().lower() for v in value if str(v).strip()] if isinstance(value, (list, tuple)) else []


def _bounded_int(value: object, default: int, lo: int, hi: int) -> int:
    try:
        n = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def _host_allowed(host: str, allow: list[str]) -> bool:
    for pat in allow:
        if pat.startswith("*."):
            if host.endswith(pat[1:]) and len(host) > len(pat) - 1:
                return True
        elif host == pat:
            return True
    return False


def _check_url(url: str, allow: list[str]) -> str:
    url = url.strip()
    if not url or len(url) > 2000 or any(ord(c) < 32 for c in url):
        raise _invalid("缺少或非法的 url")
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        _ = parts.port
    except ValueError:
        raise _invalid("url 无效") from None
    if parts.scheme not in ("http", "https") or not host:
        raise _invalid("url 只允许 http/https")
    if parts.username is not None or parts.password is not None:
        raise _invalid("url 不能含用户信息")
    if not _host_allowed(host, allow):
        raise ToolError("HOST_NOT_ALLOWED", f"主机不在白名单：{host}", user_message="该地址不在允许访问的范围内")
    return url


def _fetch(method: str, url: str, *, timeout: float, limit: int, params: dict | None = None,
           headers: dict | None = None, json: Any = None) -> tuple[int, bytes, bool, str]:
    """受控出站请求：不跟随重定向、不带员工身份、按字节上限流式读取。"""
    try:
        with httpx.Client(timeout=timeout or 10.0, follow_redirects=False, trust_env=False) as client:
            with client.stream(method, url, params=params, headers=headers, json=json) as resp:
                buf = bytearray()
                truncated = False
                for chunk in resp.iter_bytes():
                    buf.extend(chunk)
                    if len(buf) > limit:
                        truncated = True
                        del buf[limit:]
                        break
                return resp.status_code, bytes(buf), truncated, resp.headers.get("content-type", "")
    except httpx.TimeoutException:
        raise ToolError("UPSTREAM_TIMEOUT", "出站请求超时", user_message="请求超时") from None
    except httpx.HTTPError as exc:  # 只记异常类型，避免 URL / 头里的密钥进入错误信息
        raise ToolError("UPSTREAM_UNAVAILABLE", f"出站请求失败：{type(exc).__name__}",
                        user_message="请求失败") from None


def _clean_body(raw: bytes, content_type: str) -> tuple[str, set[str]]:
    """出站/沙箱文件正文清洗：HTML → scrub_html；其它 → NFKC；一并返回防注入标志（不含原文）。"""
    text = raw.decode("utf-8", errors="replace")
    if "html" in (content_type or "").lower() or text.lstrip().startswith("<"):
        return scrub_html_with_flags(text)
    clean = normalize_text(text)
    return clean, scan_flags(clean)


def _validate_cron(value: object) -> str:
    expr = " ".join(str(value or "").split())
    fields = expr.split(" ")
    if len(fields) != 5:
        raise _invalid("cron 必须是 5 段表达式")
    for field, (lo, hi) in zip(fields, _CRON_FIELDS):
        for part in field.split(","):
            m = _CRON_PART.match(part)
            if not m:
                raise _invalid("cron 表达式无效")
            rng, step = m.group(1), m.group(2)
            if rng != "*":
                nums = [int(x) for x in rng.split("-")]
                if any(n < lo or n > hi for n in nums) or (len(nums) == 2 and nums[0] > nums[1]):
                    raise _invalid("cron 表达式无效")
            if step is not None and int(step) < 1:
                raise _invalid("cron 表达式无效")
    return expr


def _resolve_tz(name: str):
    if name in ("Asia/Shanghai", "PRC"):
        return CHINA_TZ
    if name.upper() == "UTC":
        return timezone.utc
    try:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError, OSError):
            pass
    except ImportError:  # pragma: no cover
        pass
    raise _invalid("timezone 无效")


def _safe_segment(value: str) -> str:
    seg = _UNSAFE_NAME.sub("_", str(value or "")).strip("._")
    return seg or "default"


def _safe_filename(raw: object) -> str:
    base = str(raw or "").replace("\\", "/").split("/")[-1]
    name = _UNSAFE_NAME.sub("_", base).strip("._")
    if not name:
        raise _invalid("缺少参数 filename")
    if len(name) > EXPORT_FILENAME_MAX:
        stem, dot, ext = name.rpartition(".")
        name = (stem[:EXPORT_FILENAME_MAX - len(ext) - 1] + "." + ext) if dot and len(ext) < 10 \
            else name[:EXPORT_FILENAME_MAX]
    return name


def _optional_text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _export_content_type(filename: str) -> str:
    from oa_agent.executor.export_formats import CONTENT_TYPES, normalize_format

    fmt = normalize_format("", filename)
    if fmt in CONTENT_TYPES:
        return CONTENT_TYPES[fmt]
    lower = filename.lower()
    if lower.endswith(".zip"):
        return CONTENT_TYPES["zip"]
    if lower.endswith(".xlsx"):
        return XLSX_CONTENT_TYPE
    return "application/octet-stream"


def _oss_text(value: object) -> str:
    if value is None:
        return ""
    return str(value)


def _oss_values(rt: Any, db: Any | None = None) -> dict:
    """读 oss 组明文（含 vault secret）。库不可用时回落 rt.setting。"""
    svc = getattr(rt, "settings_svc", None)
    if svc is not None and db is not None:
        try:
            return dict(svc.effective(db, "oss") or {})
        except Exception as exc:
            log.warning("读取 oss 配置失败: %s", type(exc).__name__)
    session = getattr(rt, "session", None)
    if svc is not None and callable(session):
        try:
            with session() as opened:
                return dict(svc.effective(opened, "oss") or {})
        except Exception as exc:
            log.warning("读取 oss 配置失败: %s", type(exc).__name__)
    setting = getattr(rt, "setting", None)
    if callable(setting):
        try:
            return {
                key: setting("oss", key)
                for key in ("endpoint", "bucket", "prefix", "access_key_id", "access_key_secret")
            }
        except Exception as exc:
            log.warning("读取 oss 配置失败: %s", type(exc).__name__)
    return {}


def _oss_config_from_runtime(rt: Any, db: Any | None = None) -> OssConfig:
    values = _oss_values(rt, db)
    return OssConfig(
        endpoint=_oss_text(values.get("endpoint")),
        bucket=_oss_text(values.get("bucket")),
        prefix=_oss_text(values.get("prefix")),
        access_key_id=_oss_text(values.get("access_key_id")),
        access_key_secret=_oss_text(values.get("access_key_secret")),
    )


def build_export_store(rt: Any, db: Any | None = None) -> ExportStore:
    """与 BuiltinRuntime 相同的 ExportStore 构造（oss 组热读取）。"""
    return ExportStore(
        data_dir=rt.settings.data_dir,
        tenant_id=rt.tenant_id,
        oss=_oss_config_from_runtime(rt, db),
    )


def build_builtin_runtime(rt: Any) -> BuiltinRuntime:
    """从 AppRuntime 构造生产用 BuiltinRuntime。导出存储按 oss 组热读取（含 vault secret）。"""

    def export_store() -> ExportStore:
        return build_export_store(rt)

    def resolve_run_context(run_id: str) -> Any | None:
        engine = getattr(rt, "engine", None)
        if engine is None:
            return None
        contexts = getattr(engine, "_contexts", None)
        if not isinstance(contexts, dict):
            return None
        return contexts.get(run_id)

    return BuiltinRuntime(
        tenant_id=rt.tenant_id,
        session_factory=rt.session,
        data_dir=rt.settings.data_dir,
        kv=rt.kv,
        vault=rt.vault,
        global_setting=rt.setting,
        export_store=export_store,
        resolve_run_context=resolve_run_context,
    )

