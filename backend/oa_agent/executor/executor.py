"""Tool 执行器：参数校验 → 身份注入 → office-api（员工 token）→ 精简视图 → 事件。"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from datetime import date

from oa_agent.connectors.base import ConnectorError
from oa_agent.connectors.hub import ConnectorHub
from oa_agent.integrations.open_oa import (
    DEFAULT_UPSTREAM,
    GATEWAY_SECRET_HEADER,
    INVOKE_PATH,
    LEGACY_UPSTREAM,
    OA_WEB_CONFIRM_HEADER,
    OA_WEB_INVOKE_PATH,
    OA_WEB_TARGET_HEADER,
    OfficeApiClient,
    OfficeApiError,
    is_oa_web_upstream,
    resolve_oa_web_target,
    sign_confirm_assertion,
)
from oa_agent.executor.invoke_args import unwrap_bag_args
from oa_agent.executor.registry import ToolRegistry, ToolSpec
from oa_agent.observability.events import RunRecorder

REMARK_LIMIT = 100
MCP_DROPPED_ARGS = frozenset({"oa", "authorization", "token", "office_token"})  # 身份只由服务端持有，不外传
MSG_NOT_AVAILABLE = "该功能未对你开放。"
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class ToolError(Exception):
    def __init__(self, code: str, message: str, http_status: int | None = None, user_message: str = ""):
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status
        self.user_message = user_message   # office-api 给员工的提示语（已清洗）

    @property
    def retryable(self) -> bool:
        """上游暂时性故障（超时/不可达/5xx），人工确认后重试可能成功。"""
        if self.code in ("UPSTREAM_TIMEOUT", "UPSTREAM_UNAVAILABLE"):
            return True
        return self.code == "UPSTREAM_HTTP_ERROR" and (self.http_status or 0) >= 500


@dataclass
class Identity:
    """仅来自服务端会话；模型和客户端无法影响。"""

    oa: str
    authorization: str
    principal_id: str = ""
    credentials: dict = field(default_factory=dict)  # connector_id -> {authorization, expires_at}
    thread_id: str | None = None  # 导出登记用；无运行上下文时为空
    run_id: str | None = None

    def __post_init__(self) -> None:
        if not self.principal_id:
            self.principal_id = self.oa
        if self.credentials is None:
            self.credentials = {}


def authorization_for(
    identity: Identity,
    connector_id: str | None,
    *,
    allow_office_fallback: bool = False,
) -> str:
    """按 connector 取 Authorization。

    默认禁止跨 connector 默认同票。``allow_office_fallback=True`` 仅用于 OA
    upstreams 信任域（认同同一员工 token 的 peer），可回落 office 凭证。
    """
    cid = (connector_id or DEFAULT_UPSTREAM).strip() or DEFAULT_UPSTREAM
    entry = (identity.credentials or {}).get(cid)
    if isinstance(entry, dict) and entry.get("authorization"):
        return str(entry["authorization"])
    if cid == DEFAULT_UPSTREAM or cid == LEGACY_UPSTREAM or allow_office_fallback:
        if identity.authorization:
            return identity.authorization
        for key in (DEFAULT_UPSTREAM, LEGACY_UPSTREAM):
            office = (identity.credentials or {}).get(key)
            if isinstance(office, dict) and office.get("authorization"):
                return str(office["authorization"])
    raise ToolError("CONNECTOR_CREDENTIAL_MISSING", f"会话缺少连接器凭证：{cid}")


def _bound_param_names(spec: ToolSpec) -> set[str]:
    """身份绑定目标参数名：模型不得写入（含 identity_params 的写入键）。"""
    names = set(getattr(spec, "inject_identity_fields", None) or ())
    for binding in getattr(spec, "identity_bindings", None) or ():
        if isinstance(binding, dict) and binding.get("param"):
            names.add(str(binding["param"]))
    for param in (getattr(spec, "identity_params", None) or {}):
        key = str(param or "").strip()
        if key:
            names.add(key)
    return names


def _effective_identity_bindings(spec: ToolSpec) -> list[dict]:
    """显式 bindings 优先；否则由 inject_identity_fields 合成（现网 oa ← identity.oa）。"""
    bindings = getattr(spec, "identity_bindings", None)
    if bindings:
        return [dict(b) for b in bindings if isinstance(b, dict)]
    return [
        {"param": f, "from": f"identity.{f}" if f == "oa" else f}
        for f in (getattr(spec, "inject_identity_fields", None) or ())
    ]


def collect_open_oa_identity_args(spec: ToolSpec, identity: Identity) -> dict[str, str]:
    """按工具配置的写入参数名收集强制身份实参（不写死 oa/userId）。"""
    out: dict[str, str] = {}
    for binding in _effective_identity_bindings(spec):
        param = str(binding.get("param") or "").strip()
        if not param:
            continue
        val = resolve_identity_binding(identity, str(binding.get("from") or ""))
        if val != "":
            out[param] = val
    for param, source in (getattr(spec, "identity_params", None) or {}).items():
        key = str(param or "").strip()
        if not key:
            continue
        src = str(source or "").strip() or "oa"
        val = resolve_identity_binding(identity, f"identity.{src}" if src in ("oa",) else src)
        if val != "":
            out[key] = val
    return out


def resolve_identity_binding(identity: Identity, source: str) -> str:
    """从 Identity 解析 binding.from。M2：无 external_keys 时 oa 键回落 identity.oa。"""
    src = (source or "").strip()
    if src in ("identity.oa", "oa"):
        return identity.oa
    if src in ("principal_id", "identity.principal_id"):
        return identity.principal_id
    if src.startswith("principal.external_keys."):
        key = src[len("principal.external_keys."):]
        external = getattr(identity, "external_keys", None)
        if isinstance(external, dict) and key in external and external[key] is not None:
            return str(external[key])
        if key == "oa":  # M2：Identity 尚无 external_keys 时与现网 oa 对齐
            return identity.oa
        return ""
    if hasattr(identity, src):
        return str(getattr(identity, src) or "")
    return ""


def _resolve_invoke_call(spec: ToolSpec) -> str:
    """解析 open_oa invoke 的 call。含 page+limit 的列表必须用 page_list，
    否则 page/limit 会被吞进 PHP $params，上游永远走默认每页 10 条。
    缺省用 named_args：避免多形参 Export 被 one_by_params 只传入 1 个数组。"""
    call = (getattr(spec, "invoke_call", None) or "").strip()
    model_params = getattr(spec, "model_params", None) or {}
    if "page" in model_params and "limit" in model_params:
        return "page_list"
    if call in ("one_by_params", "page_list", "named_args"):
        return call
    return "named_args"


def _check_node(path: str, rule: dict, value: object) -> object:
    """递归粗检 object.properties / array.items；object 内未声明的键保留。"""
    ptype = rule.get("type") or "string"
    # None 一律视为缺失，避免被 str() 成 'None' 混过校验
    if value is None:
        raise ToolError("INVALID_ARGUMENT", f"缺少参数 {path}")
    if ptype == "object":
        if not isinstance(value, dict):
            raise ToolError("INVALID_ARGUMENT", f"{path} 必须是对象")
        out = dict(value)
        for pk, pr in (rule.get("properties") or {}).items():
            sub = value.get(pk)
            if sub is None or sub == "":
                # 缺失的子属性：必填则报错，否则跳过
                if pr.get("required"):
                    raise ToolError("INVALID_ARGUMENT", f"缺少参数 {path}.{pk}")
                out.pop(pk, None)
                continue
            out[pk] = _check_node(f"{path}.{pk}", pr, sub)
        return out
    if ptype == "array":
        if not isinstance(value, list):
            raise ToolError("INVALID_ARGUMENT", f"{path} 必须是数组")
        item_rule = rule.get("items") or {"type": "string"}
        return [_check_node(f"{path}[]", item_rule, v) for v in value]
    if ptype in ("integer", "number"):
        try:
            value = int(value) if ptype == "integer" else float(value)
        except (TypeError, ValueError):
            raise ToolError("INVALID_ARGUMENT", f"{path} 必须是{'整数' if ptype == 'integer' else '数字'}") from None
    elif ptype == "boolean":
        if not isinstance(value, bool):
            value = bool(value) if isinstance(value, (int, float)) else str(value).strip().lower() in ("1", "true", "yes", "y", "是")
    elif ptype == "file":
        value = str(value).strip()
        if not value:
            raise ToolError("INVALID_ARGUMENT", f"缺少参数 {path}")
    else:
        value = str(value).strip()
    if "enum" in rule and value not in rule["enum"]:
        raise ToolError("INVALID_ARGUMENT", f"{path} 取值无效")
    return value


def validate_args(spec: ToolSpec, args: dict) -> tuple[dict, list[str]]:
    """返回 (清洗后的参数, 被丢弃的字段)。身份字段与未声明字段一律丢弃。"""
    clean: dict = {}
    blocked = _bound_param_names(spec)
    dropped = [k for k in args if k not in spec.model_params or k in blocked]
    for key, rule in spec.model_params.items():
        if key in blocked:
            continue
        value = args.get(key)
        if value is None or value == "":
            if rule.get("required"):
                raise ToolError("INVALID_ARGUMENT", f"缺少参数 {key}")
            if "default" in rule:
                clean[key] = rule["default"]
            continue
        ptype = rule.get("type") or "string"
        if ptype == "integer":
            try:
                value = int(value)
            except (TypeError, ValueError):
                raise ToolError("INVALID_ARGUMENT", f"{key} 必须是整数") from None
            if "minimum" in rule and value < rule["minimum"]:
                raise ToolError("INVALID_ARGUMENT", f"{key} 不能小于 {rule['minimum']}")
            if "maximum" in rule and value > rule["maximum"]:
                value = rule["maximum"]  # 上限截断（如 limit ≤ 20）
        elif ptype == "number":
            try:
                value = float(value)
            except (TypeError, ValueError):
                raise ToolError("INVALID_ARGUMENT", f"{key} 必须是数字") from None
        elif ptype == "boolean":
            if isinstance(value, bool):
                pass
            elif isinstance(value, (int, float)):
                value = bool(value)
            else:
                value = str(value).strip().lower() in ("1", "true", "yes", "y", "是")
        elif ptype in ("object", "array"):
            value = _check_node(key, rule, value)  # 递归粗检嵌套 properties / items
        elif ptype == "file":
            value = str(value).strip()
            if not value:
                if rule.get("required"):
                    raise ToolError("INVALID_ARGUMENT", f"缺少参数 {key}")
                continue
        else:
            value = str(value).strip()
            if rule.get("format") == "date":
                if not DATE_RE.match(value):
                    raise ToolError("INVALID_ARGUMENT", f"{key} 必须是 YYYY-MM-DD")
                try:
                    date.fromisoformat(value)
                except ValueError:
                    raise ToolError("INVALID_ARGUMENT", f"{key} 不是有效日期") from None
        if "enum" in rule and value not in rule["enum"]:
            raise ToolError("INVALID_ARGUMENT", f"{key} 取值无效")
        clean[key] = value
    if clean.get("date_gte") and clean.get("date_lte") and clean["date_gte"] > clean["date_lte"]:
        raise ToolError("INVALID_ARGUMENT", "开始日期晚于结束日期")
    return clean, dropped


def build_request(spec: ToolSpec, args: dict, identity: Identity) -> dict:
    """组装上游请求参数（query 形态为主；POST body 见 build_wired_request）。

    兼容旧 Tool：无 placement/encoding 时按 top_level_fields + query_params_field 推导。
    """
    from oa_agent.executor.param_wire import build_wired_parts

    bindings = _effective_identity_bindings(spec)
    identity_pairs: list[tuple[str, str]] = []
    for binding in bindings:
        param = binding.get("param")
        if param:
            identity_pairs.append(
                (str(param), resolve_identity_binding(identity, str(binding.get("from") or ""))),
            )
    # 有袋且存在 binding → 身份进袋；否则独立（再由 identity_params 覆盖）
    identity_into_bag = bool(spec.query_params_field) and bool(bindings)
    method = (spec.method or "GET").upper()
    content_type = (spec.content_type or "").strip() or None
    query, body, _ct = build_wired_parts(
        spec.model_params or {},
        args,
        method=method,
        content_type=content_type,
        bag_field=spec.query_params_field,
        top_level_fields=spec.top_level_fields or (),
        identity_pairs=identity_pairs,
        identity_into_bag=identity_into_bag,
    )
    # GET：只返回 query；POST：合并 query+body 供旧调用方（单 dict）——执行器应走 build_wired_request
    if method == "GET" or body is None:
        params = dict(query)
    else:
        params = {**query, **body}
    for name, field in spec.identity_params.items():  # 最后写入，覆盖任何同名参数
        params[name] = getattr(identity, field)
    return params


def build_wired_request(spec: ToolSpec, args: dict, identity: Identity) -> tuple[dict, dict | None, str | None]:
    """返回 (query, body|None, content_type|None)，供 HTTP 执行与测调使用。"""
    from oa_agent.executor.param_wire import build_wired_parts

    bindings = _effective_identity_bindings(spec)
    identity_pairs: list[tuple[str, str]] = []
    for binding in bindings:
        param = binding.get("param")
        if param:
            identity_pairs.append(
                (str(param), resolve_identity_binding(identity, str(binding.get("from") or ""))),
            )
    identity_into_bag = bool(spec.query_params_field) and bool(bindings)
    method = (spec.method or "GET").upper()
    content_type = (spec.content_type or "").strip() or None
    query, body, ct = build_wired_parts(
        spec.model_params or {},
        args,
        method=method,
        content_type=content_type,
        bag_field=spec.query_params_field,
        top_level_fields=spec.top_level_fields or (),
        identity_pairs=identity_pairs,
        identity_into_bag=identity_into_bag,
    )
    for name, field in spec.identity_params.items():
        # 独立身份：POST 一律进 body（$_POST）；GET 进 query
        if body is not None:
            body[name] = getattr(identity, field)
        else:
            query[name] = getattr(identity, field)
    return query, body, ct


def _dig(row: dict, path: str):
    """按点路径取值：a.b.c → row['a']['b']['c']；中途非 dict 则失败。"""
    cur: object = row
    for seg in path.split("."):
        if not isinstance(cur, dict) or seg not in cur:
            return None, False
        cur = cur[seg]
    return cur, True


def _pick(row: dict, fields: tuple[str, ...], remark_limit: int = REMARK_LIMIT) -> dict:
    out: dict = {}
    for f in fields:
        if f in row:
            out[f] = row[f]
        elif "." in f:
            # 多级点路径：get.params1 → row["get"]["params1"]，输出键保留点号
            val, ok = _dig(row, f)
            if ok:
                out[f] = val
    if isinstance(out.get("remark"), str) and len(out["remark"]) > remark_limit:
        out["remark"] = out["remark"][:remark_limit] + "…"
    return out


def compact(spec: ToolSpec, data: object, args: dict, remark_limit: int = REMARK_LIMIT) -> dict:
    if spec.result_kind == "list":
        rows, total = _extract_list(data)
        return {"list": [_pick(r, spec.result_fields, remark_limit) for r in rows if isinstance(r, dict)],
                "total": total, "page": args.get("page", 1), "limit": args.get("limit", 10)}
    if isinstance(data, dict) and isinstance(data.get("info"), dict):
        data = data["info"]
    if not isinstance(data, dict) or not data:
        return {}
    return _pick(data, spec.result_fields, remark_limit)


def _extract_list(data: object) -> tuple[list, int]:
    if isinstance(data, list):
        return data, len(data)
    if isinstance(data, dict):
        for key in ("list", "data", "items", "rows"):
            if isinstance(data.get(key), list):
                rows = data[key]
                total = data.get("total", data.get("count", len(rows)))
                try:
                    return rows, int(total)
                except (TypeError, ValueError):
                    return rows, len(rows)
    raise ToolError("UPSTREAM_BAD_RESPONSE", "业务上游列表响应结构无法识别")


class ToolExecutor:
    def __init__(self, registry: ToolRegistry, clients: dict[str, OfficeApiClient], remark_limit: int = REMARK_LIMIT,
                 *, mcp_client: object | None = None, builtin_runtime: object | None = None,
                 hub: ConnectorHub | None = None, gateway_secret: str | None = None,
                 assertion_hmac_secret: str | None = None):
        """clients：地址标识 → office-api 客户端（见 office_api.upstream_clients）；mcp_client：出站 MCP 客户端；
        builtin_runtime：内置 Tool 运行时（None → 仅 time/calc 可用，export/memory 需注入带存储的运行时）；
        hub：可选 ConnectorHub；有对应 connector 时优先 invoke，否则回退 clients；
        gateway_secret：open-oa / OA Web invoke 双鉴权用的 Agent 网关密钥；
        assertion_hmac_secret：OA Web 写确认断言（与登录 assertion 同密钥，iss/aud 不同）。"""
        self.registry = registry
        self.clients = clients
        self.remark_limit = remark_limit
        self.mcp_client = mcp_client  # None → 未配置出站连接器（调用即「未对你开放」）
        self.builtin_runtime = builtin_runtime
        self.hub = hub
        self.gateway_secret = (gateway_secret or "").strip() or None
        self.assertion_hmac_secret = (assertion_hmac_secret or "").strip() or None

    def _execute_builtin(self, spec: ToolSpec, args: dict, identity: Identity, rec: RunRecorder,
                         node_name: str) -> dict:
        """kind=builtin：由 BuiltinRuntime 执行；结果一律作为不可信数据围栏后回图（结构化结果不直接进模型）。"""
        from oa_agent.executor.builtin_runtime import BuiltinRuntime
        from oa_agent.security.prompt_guard import scan_flags, wrap_untrusted

        name = spec.name
        clean = {k: v for k, v in (args or {}).items() if k not in MCP_DROPPED_ARGS}
        rec.tool_call_count += 1
        rec.event("tool_call_start", node_name=node_name, tool_name=name, tool_version=spec.version,
                  input_summary={"arg_names": sorted(clean)},
                  metadata={"kind": "builtin", "builtin_id": spec.builtin_id})
        started = time.perf_counter()
        try:
            runtime = self.builtin_runtime or BuiltinRuntime()
            raw = runtime.call(spec, clean, identity=identity)
        except ToolError as exc:
            rec.event("tool_call_end", node_name=node_name, tool_name=name, tool_version=spec.version,
                      status="error", duration_ms=int((time.perf_counter() - started) * 1000),
                      error_code=exc.code, error_summary=exc.message,
                      metadata={"kind": "builtin", "builtin_id": spec.builtin_id})
            raise
        raw = dict(raw)
        flags = {str(f) for f in (raw.pop("guard_flags", None) or [])}  # 运行时清洗阶段的标志；不回给模型
        # Skill 确认卡：结构化字段留给回复层渲染；围栏文本仍给模型看
        pending = bool(raw.get("pending_confirmation") and raw.get("confirm_kind") == "skill_pack")
        body = json.dumps(raw, ensure_ascii=False, default=str)
        flags |= scan_flags(body)
        text = wrap_untrusted(body, source="builtin", name=name)
        data: dict = {"text": text}
        if pending:
            data.update({
                "pending_confirmation": True,
                "confirm_kind": "skill_pack",
                "task_id": raw.get("task_id"),
                "token": raw.get("token"),
                "expire_at": raw.get("expire_at"),
                "preview": raw.get("preview") or {},
            })
        rec.event("tool_call_end", node_name=node_name, tool_name=name, tool_version=spec.version, status="ok",
                  duration_ms=int((time.perf_counter() - started) * 1000), output_summary={"result_count": 1},
                  metadata={"kind": "builtin", "builtin_id": spec.builtin_id,
                            **({"guard_flags": sorted(flags)} if flags else {})})
        return {"ok": True, "capability": name, "data": data, "message": ""}

    def _execute_mcp(self, spec: ToolSpec, args: dict, identity: Identity, rec: RunRecorder, node_name: str) -> dict:
        """kind=mcp：默认由 MCP 服务端校验参数，这里丢弃身份字段；spec.model_params 非空时先本地校验；结果一律作为不可信数据围栏后回图。"""
        from oa_agent.executor.outbound import MAX_RESULT_BYTES, NoopOutboundMcpClient
        from oa_agent.security.prompt_guard import scan_flags, wrap_untrusted

        name = spec.name
        clean = {k: v for k, v in (args or {}).items() if k not in MCP_DROPPED_ARGS}
        rec.tool_call_count += 1
        rec.event("tool_call_start", node_name=node_name, tool_name=name, tool_version=spec.version,
                  input_summary={"arg_names": sorted(clean)}, metadata={"kind": "mcp"})
        started = time.perf_counter()
        try:
            if not spec.mcp_server_id or not spec.mcp_tool_name:
                raise ToolError("TOOL_NOT_AVAILABLE", f"MCP 工具未绑定连接：{name}", user_message=MSG_NOT_AVAILABLE)
            if spec.model_params:  # 仅声明了 model_params 才本地校验；同步来的 MCP Tool 为空（远端 input_schema 未映射）
                clean, _ = validate_args(spec, clean)
            client = self.mcp_client or NoopOutboundMcpClient()
            raw = client.call_tool(spec.mcp_tool_name, clean, identity=identity, server_id=spec.mcp_server_id)
        except ToolError as exc:
            rec.event("tool_call_end", node_name=node_name, tool_name=name, tool_version=spec.version,
                      status="error", duration_ms=int((time.perf_counter() - started) * 1000),
                      error_code=exc.code, error_summary=exc.message, metadata={"kind": "mcp"})
            raise
        raw_text = str(raw.get("text") or "")
        flags = scan_flags(raw_text)
        text = wrap_untrusted(raw_text, source="mcp", name=name, max_chars=MAX_RESULT_BYTES)
        rec.event("tool_call_end", node_name=node_name, tool_name=name, tool_version=spec.version, status="ok",
                  duration_ms=int((time.perf_counter() - started) * 1000),
                  output_summary={"result_count": 1, "truncated": bool(raw.get("truncated"))},
                  metadata={"kind": "mcp", **({"guard_flags": sorted(flags)} if flags else {})})
        # structured 不回图：它不经围栏，直接进模型会绕过不可信数据边界
        return {"ok": True, "capability": name, "data": {"text": text, "truncated": bool(raw.get("truncated"))},
                "message": ""}

    def _resolve_client(self, upstream: str | None):
        connector = self.hub.get(upstream) if self.hub is not None else None
        client = None if connector is not None else self.clients.get(upstream or "")
        if client is None and connector is None:
            alt = LEGACY_UPSTREAM if (upstream or "") == DEFAULT_UPSTREAM else (
                DEFAULT_UPSTREAM if (upstream or "") == LEGACY_UPSTREAM else None
            )
            if alt:
                client = self.clients.get(alt)
        return connector, client

    def _execute_open_oa_invoke(self, spec: ToolSpec, args: dict, identity: Identity, rec: RunRecorder,
                                node_name: str) -> dict:
        """kind=open_oa_invoke：POST /agent/invoke，body 含固定 service/method + 已校验 args。"""
        clean, dropped = validate_args(spec, args)
        bound = _bound_param_names(spec)
        for key in list(clean):
            if key in MCP_DROPPED_ARGS or key in bound:
                clean.pop(key, None)
        # 按配置写入参数名收集身份；经 identity_args 交给桥接强制覆盖（不写死 oa/userId）
        identity_args = collect_open_oa_identity_args(spec, identity)
        connector_id = spec.upstream or DEFAULT_UPSTREAM
        service = (spec.invoke_service or "").strip()
        method = (spec.invoke_method or "").strip()
        call = _resolve_invoke_call(spec)
        # 兼容旧契约仍带 params|data 袋：整包 call 摊平后再发给 Service
        clean = unwrap_bag_args(call, clean)
        op = (spec.invoke_op or "read").strip() or "read"
        if not service or not method:
            raise ToolError("TOOL_NOT_AVAILABLE", f"open_oa_invoke 未配置 service/method：{spec.name}",
                            user_message=MSG_NOT_AVAILABLE)
        if not self.gateway_secret:
            raise ToolError("UPSTREAM_NOT_CONFIGURED", "未配置 AGENT_GATEWAY_SECRET，无法调用 open-oa invoke",
                            user_message=MSG_NOT_AVAILABLE)
        rec.tool_call_count += 1
        rec.event(
            "tool_call_start", node_name=node_name, tool_name=spec.name, tool_version=spec.version,
            input_summary={**clean, **identity_args},
            metadata={
                "path": spec.path or INVOKE_PATH, "upstream": spec.upstream, "connector_id": connector_id,
                "kind": "open_oa_invoke", "invoke_service": service, "invoke_method": method,
                "invoke_call": call, "invoke_op": op,
                "identity_arg_keys": sorted(identity_args.keys()),
                **({"dropped_fields": dropped} if dropped else {}),
            },
        )
        started = time.perf_counter()
        body = {
            "service": service, "method": method, "args": clean, "call": call, "op": op,
            "identity_args": identity_args,
        }
        try:
            connector, client = self._resolve_client(spec.upstream)
            if connector is None and client is None:
                raise ToolError("UPSTREAM_NOT_CONFIGURED", f"未配置 open-oa 地址：{spec.upstream}")
            share_office = client is not None or bool(getattr(connector, "shares_employee_token", False))
            auth = authorization_for(identity, connector_id, allow_office_fallback=share_office)
            path = (spec.path or INVOKE_PATH).strip() or INVOKE_PATH
            idem = None
            if (spec.risk_level or "low") != "low" or spec.requires_confirmation or op == "write":
                # 写路径幂等键由上层确认流注入
                idem = (args or {}).get("_idempotency_key") or None
                if isinstance(idem, str):
                    idem = idem.strip() or None
                else:
                    idem = None
            from oa_agent.integrations.open_oa import GATEWAY_SECRET_HEADER
            gw_headers = {GATEWAY_SECRET_HEADER: self.gateway_secret}
            if connector is not None:
                resp = connector.invoke(
                    "POST", path, params=None, json_body=body, authorization=auth,
                    timeout=spec.timeout_seconds, idempotency_key=idem, extra_headers=gw_headers,
                )
            else:
                resp = client.post(
                    path, body, auth, timeout=spec.timeout_seconds, idempotency_key=idem,
                    extra_headers=gw_headers,
                )
            result = compact(spec, resp.data, clean, self.remark_limit)
        except (OfficeApiError, ConnectorError, ToolError) as exc:
            rec.event(
                "tool_call_end", node_name=node_name, tool_name=spec.name, tool_version=spec.version,
                status="error", duration_ms=int((time.perf_counter() - started) * 1000),
                error_code=exc.code, error_summary=exc.message,
                metadata={"http_status": getattr(exc, "http_status", None), "connector_id": connector_id,
                          "kind": "open_oa_invoke"},
            )
            raise ToolError(exc.code, exc.message, getattr(exc, "http_status", None),
                            getattr(exc, "user_message", "")) from exc
        count = len(result.get("list", [])) if spec.result_kind == "list" else (1 if result else 0)
        summary = {"result_count": count, "total": result.get("total")}
        rec.event(
            "tool_call_end", node_name=node_name, tool_name=spec.name, tool_version=spec.version, status="ok",
            duration_ms=resp.duration_ms,
            output_summary={**summary, "message": resp.message} if resp.message else summary,
            metadata={"http_status": resp.http_status, "connector_id": connector_id, "kind": "open_oa_invoke"},
        )
        out: dict = {"ok": True, "capability": spec.name, "data": result, "message": resp.message}
        if spec.result_kind == "object" and result:
            from oa_agent.executor.display_format import record_human_summary

            title = (spec.summary or spec.name or "").strip() or spec.name
            out["human_summary"] = record_human_summary(spec, title, result)
        return out

    def _oa_web_extra_headers(self, spec: ToolSpec, identity: Identity, *, is_write: bool) -> dict:
        """OA Web invoke：网关密钥 + target；写再加确认断言。"""
        if not self.gateway_secret:
            raise ToolError("UPSTREAM_NOT_CONFIGURED", "未配置 AGENT_GATEWAY_SECRET，无法调用 OA Web invoke",
                            user_message=MSG_NOT_AVAILABLE)
        target = resolve_oa_web_target(invoke_target=spec.invoke_target or "", path=spec.path or "")
        if not target:
            raise ToolError(
                "TOOL_NOT_AVAILABLE",
                f"OA Web invoke 缺少目标接口路径（upstream=oa 时 path 应为旧 php 文件）：{spec.name}",
                user_message=MSG_NOT_AVAILABLE,
            )
        headers = {
            GATEWAY_SECRET_HEADER: self.gateway_secret,
            OA_WEB_TARGET_HEADER: target,
        }
        if is_write:
            if not self.assertion_hmac_secret:
                raise ToolError("OA_NOT_CONFIGURED", "未配置 assertion HMAC，无法签发写确认断言",
                                user_message=MSG_NOT_AVAILABLE)
            assertion = sign_confirm_assertion(
                oa=identity.oa,
                action=spec.name,
                secret=self.assertion_hmac_secret,
            )
            headers[OA_WEB_CONFIRM_HEADER] = assertion
        return headers

    def _execute_oa_web_invoke(self, spec: ToolSpec, args: dict, identity: Identity, rec: RunRecorder,
                               node_name: str) -> dict:
        """upstream=oa 或显式 invoke_target：HTTP 打 invoke.php，再 include 接口 path。"""
        clean, dropped = validate_args(spec, args)
        for key in list(clean):
            if key in MCP_DROPPED_ARGS or key in _bound_param_names(spec):
                clean.pop(key, None)
        method = (spec.method or "GET").upper()
        is_write = method != "GET" or bool(spec.requires_confirmation) or (spec.risk_level or "low") != "low"
        # 读口强制 GET；写口用 POST（body=参数）
        if is_write:
            method = "POST"
        else:
            method = "GET"
        connector_id = spec.upstream or DEFAULT_UPSTREAM
        # 出站 URL 固定走统一鉴权入口；业务文件在 X-Agent-Target
        path = OA_WEB_INVOKE_PATH
        target = resolve_oa_web_target(invoke_target=spec.invoke_target or "", path=spec.path or "")
        rec.tool_call_count += 1
        rec.event(
            "tool_call_start", node_name=node_name, tool_name=spec.name, tool_version=spec.version,
            input_summary=clean,
            metadata={
                "path": path, "upstream": spec.upstream, "connector_id": connector_id,
                "kind": "oa_web_invoke", "invoke_target": target, "method": method,
                **({"dropped_fields": dropped} if dropped else {}),
            },
        )
        started = time.perf_counter()
        try:
            from oa_agent.executor.param_wire import normalize_request_charset

            query, body, content_type = build_wired_request(spec, clean, identity)
            # 身份字段仍注入到 params/body，OA invoke 会再次覆盖
            if method == "POST":
                target = body if body is not None else query
                for binding in _effective_identity_bindings(spec):
                    param = str(binding.get("param") or "")
                    source = str(binding.get("from") or "")
                    if param and source == "identity.oa":
                        target[param] = identity.oa
            # OA Web：未声明 content_type 时写口默认 form-urlencoded（$_POST）
            if method == "POST" and not (content_type or "").strip():
                content_type = "application/x-www-form-urlencoded"
            charset = normalize_request_charset(
                spec.request_charset or "gbk", content_type,
            )
            connector, client = self._resolve_client(spec.upstream)
            if connector is None and client is None:
                raise ToolError("UPSTREAM_NOT_CONFIGURED", f"未配置 OA Web 上游：{spec.upstream}")
            share_office = client is not None or bool(getattr(connector, "shares_employee_token", False))
            auth = authorization_for(identity, connector_id, allow_office_fallback=share_office)
            extra = self._oa_web_extra_headers(spec, identity, is_write=is_write)
            form_body = None
            json_body = None
            if method == "POST":
                if (content_type or "").startswith("application/x-www-form-urlencoded"):
                    form_body = body or {}
                else:
                    json_body = body or {}
            if connector is not None:
                resp = connector.invoke(
                    method, path,
                    params=query if query else None,
                    json_body=json_body,
                    form_body=form_body,
                    authorization=auth, timeout=spec.timeout_seconds, extra_headers=extra,
                    request_charset=charset,
                )
            elif method == "GET":
                resp = client.get(
                    path, query, auth, timeout=spec.timeout_seconds, extra_headers=extra,
                    request_charset=charset,
                )
            else:
                resp = client.post(
                    path, body or {}, auth, timeout=spec.timeout_seconds, extra_headers=extra,
                    content_type=content_type, params=query or None, request_charset=charset,
                )
            result = compact(spec, resp.data, clean, self.remark_limit)
        except (OfficeApiError, ConnectorError, ToolError) as exc:
            rec.event(
                "tool_call_end", node_name=node_name, tool_name=spec.name, tool_version=spec.version,
                status="error", duration_ms=int((time.perf_counter() - started) * 1000),
                error_code=exc.code, error_summary=exc.message,
                metadata={"http_status": getattr(exc, "http_status", None), "connector_id": connector_id,
                          "kind": "oa_web_invoke"},
            )
            raise ToolError(exc.code, exc.message, getattr(exc, "http_status", None),
                            getattr(exc, "user_message", "")) from exc
        count = len(result.get("list", [])) if spec.result_kind == "list" else (1 if result else 0)
        summary = {"result_count": count, "total": result.get("total")}
        rec.event(
            "tool_call_end", node_name=node_name, tool_name=spec.name, tool_version=spec.version, status="ok",
            duration_ms=resp.duration_ms,
            output_summary={**summary, "message": resp.message} if resp.message else summary,
            metadata={"http_status": resp.http_status, "connector_id": connector_id, "kind": "oa_web_invoke"},
        )
        out: dict = {"ok": True, "capability": spec.name, "data": result, "message": resp.message}
        if spec.result_kind == "object" and result:
            from oa_agent.executor.display_format import record_human_summary

            title = (spec.summary or spec.name or "").strip() or spec.name
            out["human_summary"] = record_human_summary(spec, title, result)
        return out

    def execute(self, name: str, args: dict, identity: Identity, rec: RunRecorder, node_name: str) -> dict:
        spec = self.registry.get(name)
        if spec is None:
            raise ToolError("TOOL_NOT_AVAILABLE", f"Tool 未注册或未启用：{name}")
        if spec.kind == "mcp":
            return self._execute_mcp(spec, args, identity, rec, node_name)
        if spec.kind == "builtin":
            return self._execute_builtin(spec, args, identity, rec, node_name)
        if spec.kind == "open_oa_invoke":
            return self._execute_open_oa_invoke(spec, args, identity, rec, node_name)
        # 上游标识 oa：一律经 invoke.php 鉴权后 include 接口 path
        if (
            is_oa_web_upstream(spec.upstream)
            or (spec.invoke_target or "").strip()
            or (spec.path or "").rstrip("/") == OA_WEB_INVOKE_PATH.rstrip("/")
        ):
            return self._execute_oa_web_invoke(spec, args, identity, rec, node_name)
        clean, dropped = validate_args(spec, args)
        connector_id = spec.upstream or DEFAULT_UPSTREAM
        rec.tool_call_count += 1
        rec.event("tool_call_start", node_name=node_name, tool_name=name, tool_version=spec.version,
                  input_summary=clean,
                  metadata={"path": spec.path, "upstream": spec.upstream, "connector_id": connector_id,
                            **({"dropped_fields": dropped} if dropped else {})})
        started = time.perf_counter()
        from oa_agent.observability.upstream_trace import bind_upstream

        try:
            with bind_upstream(rec, tool_name=name, connector=connector_id):
                method = (spec.method or "GET").upper()
                query, body, content_type = build_wired_request(spec, clean, identity)
                from oa_agent.executor.param_wire import normalize_request_charset

                charset = normalize_request_charset(spec.request_charset, content_type)
                connector, client = self._resolve_client(spec.upstream)
                if connector is None and client is None:
                    raise ToolError("UPSTREAM_NOT_CONFIGURED", f"未配置 open-oa 地址：{spec.upstream}")
                # OA upstreams 目录 peer 共享 mint 员工票；其它 connector（如 raw_json demo）须显式凭证
                share_office = client is not None or bool(
                    getattr(connector, "shares_employee_token", False)
                )
                auth = authorization_for(identity, connector_id, allow_office_fallback=share_office)
                form_body = None
                json_body = None
                if method == "POST":
                    if (content_type or "").startswith("application/x-www-form-urlencoded"):
                        form_body = body or {}
                    else:
                        json_body = body or {}
                if connector is not None:
                    resp = connector.invoke(
                        method,
                        spec.path,
                        params=query if query else None,
                        json_body=json_body,
                        form_body=form_body,
                        authorization=auth,
                        timeout=spec.timeout_seconds,
                        request_charset=charset,
                    )
                elif method == "GET":
                    resp = client.get(
                        spec.path, query, auth, timeout=spec.timeout_seconds, request_charset=charset,
                    )
                else:
                    resp = client.post(
                        spec.path, body or {}, auth, timeout=spec.timeout_seconds,
                        content_type=content_type, params=query or None, request_charset=charset,
                    )
                result = compact(spec, resp.data, clean, self.remark_limit)
        except (OfficeApiError, ConnectorError, ToolError) as exc:
            rec.event("tool_call_end", node_name=node_name, tool_name=name, tool_version=spec.version,
                      status="error", duration_ms=int((time.perf_counter() - started) * 1000),
                      error_code=exc.code, error_summary=exc.message,
                      metadata={"http_status": getattr(exc, "http_status", None), "connector_id": connector_id})
            raise ToolError(exc.code, exc.message, getattr(exc, "http_status", None),
                            getattr(exc, "user_message", "")) from exc
        count = len(result.get("list", [])) if spec.result_kind == "list" else (1 if result else 0)
        summary = {"result_count": count, "total": result.get("total")}
        rec.event("tool_call_end", node_name=node_name, tool_name=name, tool_version=spec.version, status="ok",
                  duration_ms=resp.duration_ms, output_summary={**summary, "message": resp.message} if resp.message
                  else summary, metadata={"http_status": resp.http_status, "connector_id": connector_id})
        out: dict = {"ok": True, "capability": name, "data": result, "message": resp.message}
        if spec.result_kind == "object" and result:
            from oa_agent.executor.display_format import record_human_summary

            title = (spec.summary or name or "").strip() or name
            out["human_summary"] = record_human_summary(spec, title, result)
        return out
