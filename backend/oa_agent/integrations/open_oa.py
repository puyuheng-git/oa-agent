"""open-oa 客户端：mint 员工 token、以员工 token 调业务接口（含 POST /agent/invoke）。

响应信封以 {code, msg|message, data} 解析；成功码在后台「业务上游」配置。
"""

from __future__ import annotations

import html
import re
import time
from dataclasses import dataclass

import httpx

from oa_agent.observability.redact import redact, redact_secrets

MINT_PATH = "/agent/token/mint"
INVOKE_PATH = "/agent/invoke"
# OA Webroot 统一反代（general/ds/agent/invoke.php）
OA_WEB_INVOKE_PATH = "/general/ds/agent/invoke.php"
# 业务上游标识为此值时，一律经 invoke.php 鉴权再 include Tool.path / invoke_target
OA_WEB_UPSTREAM_KEY = "oa"
EXPORT_DISCOVER_PATH = "/agent/export/discover"
EXPORT_DESCRIBE_PATH = "/agent/export/describe"
EXPORT_PROBE_PATH = "/agent/export/probe"
DEFAULT_SUCCESS_CODES = ("0", "200")
GATEWAY_SECRET_HEADER = "X-Agent-Gateway-Secret"
OA_WEB_TARGET_HEADER = "X-Agent-Target"
OA_WEB_CONFIRM_HEADER = "X-Agent-Confirm-Assertion"
# 写确认断言 iss/aud（与登录 oa-host/oa-langgraph 区分；复用 assertion_hmac_secret）
CONFIRM_ISS = "oa-langgraph"
CONFIRM_AUD = "oa-general-write"
DEFAULT_UPSTREAM = "open_oa"
# 旧会话 / 旧 Tool 上游标识兼容
LEGACY_UPSTREAM = "office"
UPSTREAM_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{1,31}$")
MESSAGE_KEYS = ("msg", "message", "errMsg", "err_msg", "errmsg")
MAX_HINT = 200
_TAG_RE = re.compile(r"<[^>]+>")
_GENERIC_RE = re.compile(r"(?i)^(ok|success|succeed|successful|成功|操作成功|请求成功|获取成功|查询成功|"
                         r"获取数据成功|数据获取成功|加载成功)[!！。.]*$")
_VAGUE_FAILURE_RE = re.compile(
    r"(?i)^(请求失败|操作失败|处理失败|系统错误|系统异常|失败|error|failed)[!！。.…]*$"
)
_NOT_FOUND_HINT_RE = re.compile(r"不存在|未找到|找不到|无此|没有该|无数据|not\s*found", re.I)
_FORBIDDEN_HINT_RE = re.compile(r"权限|无权|不允许|禁止|forbidden|permission|denied", re.I)
# 含 open-oa Error::USER_INVALID_LOGIN_AUTHORIZATION「登录授权失效，请切换tab页重新拉去授权！」
_LOGIN_HINT_RE = re.compile(
    r"请登录|未登录|请重新从\s*OA|登录已过期|重新打开|"
    r"登录授权失效|授权失效|重新拉[取去]授权|重新拉取授权",
    re.I,
)


def looks_like_login_hint(text: str) -> bool:
    """上游/业务提示是否像登录失效（用于升码与企微续期）。"""
    return bool(text and _LOGIN_HINT_RE.search(text))


def employee_facing_error(
    code: str,
    *,
    hint: str = "",
    http_status: int | None = None,
) -> str | None:
    """将上游错误转为员工可读文案。返回 None 表示沿用 hint 或配置项默认逻辑。"""
    if code not in ("UPSTREAM_BIZ_ERROR", "UPSTREAM_HTTP_ERROR", "UPSTREAM_BAD_RESPONSE"):
        return None
    text = (hint or "").strip()
    if _NOT_FOUND_HINT_RE.search(text) or http_status == 404:
        # 通用未找到：勿写死报销单（部门/档案类 Tool 也会 404）
        if "报销" in text:
            return "未找到该报销单，请核对单号是否正确。"
        return "未找到对应数据，请核对查询条件或联系管理员检查接口配置。"
    if _FORBIDDEN_HINT_RE.search(text) or http_status == 403:
        if "报销" in text:
            return "你没有权限查看该报销单。"
        return "你没有权限查看该数据。"
    if code == "OFFICE_TOKEN_EXPIRED" or looks_like_login_hint(text) or http_status == 401:
        return None  # 交由 messages.office_token_expired / 企微续期重试
    if text and not _VAGUE_FAILURE_RE.match(text):
        return None
    if code == "UPSTREAM_HTTP_ERROR" and http_status is not None and http_status >= 500:
        return None
    if text or code == "UPSTREAM_BIZ_ERROR":
        return "查询失败，请稍后再试。"
    return None


def business_hint(body: object, max_len: int = MAX_HINT) -> str:
    """open-oa 返回给员工看的提示语：去 HTML、去密钥、限长；通用的「成功/ok」视为无提示。"""
    if not isinstance(body, dict):
        return ""
    raw = next((body[k] for k in MESSAGE_KEYS if isinstance(body.get(k), str) and body[k].strip()), "")
    text = " ".join(html.unescape(_TAG_RE.sub(" ", raw)).split())
    if not text or _GENERIC_RE.match(text):
        return ""
    return redact_secrets(text, max_len)


_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_H12_RE = re.compile(r"<h[12][^>]*>(.*?)</h[12]>", re.I | re.S)
# ThinkPHP / 常见 PHP 错误页：SQLSTATE… 或 Exception: …
_HTML_EXC_RE = re.compile(
    r"(SQLSTATE\[[^\]]+\]:[^<\n]+|(?:PDOException|ErrorException|Error|Exception)\s*:\s*[^<\n]+)",
    re.I,
)
# open-oa ViewHandle 通用标题，正文 h1/h2 才有业务原因（如「网关密钥无效」）
_GENERIC_HTML_TITLE_RE = re.compile(
    r"(?i)^(500\s*)?页面错误|internal server error|error|ok|success$",
)


def _extract_html_error(raw: str, max_len: int = 400) -> str:
    """从 HTML 错误页抽出可读原因（异常摘要 / h1h2 业务文案 / title）。"""
    if not raw or "<" not in raw:
        return ""
    text = html.unescape(raw)
    m = _HTML_EXC_RE.search(text)
    if m:
        return redact_secrets(" ".join(m.group(1).split()), max_len)
    # 优先取非数字、非通用标题的 h1/h2（ThinkPHP 业务异常页）
    for hm in _H12_RE.finditer(text):
        piece = " ".join(_TAG_RE.sub(" ", hm.group(1)).split()).strip()
        if not piece or piece.isdigit() or _GENERIC_HTML_TITLE_RE.match(piece):
            continue
        return redact_secrets(piece, max_len)
    t = _TITLE_RE.search(text)
    if t:
        title = " ".join(_TAG_RE.sub(" ", t.group(1)).split())
        if title and not _GENERIC_HTML_TITLE_RE.match(title):
            return redact_secrets(title, max_len)
        if title:
            return redact_secrets(title, max_len)
    return ""


class OpenOaError(Exception):
    """code: OFFICE_API_NOT_CONFIGURED | UPSTREAM_TIMEOUT | UPSTREAM_UNAVAILABLE | UPSTREAM_HTTP_ERROR |
    UPSTREAM_BIZ_ERROR | UPSTREAM_BAD_RESPONSE | OFFICE_TOKEN_EXPIRED | MINT_FAILED

    user_message：open-oa 给员工的提示语（已清洗），可直接展示。"""

    def __init__(self, code: str, message: str, http_status: int | None = None, user_message: str = ""):
        super().__init__(message)
        self.code = code
        self.message = redact(message, 500)
        self.http_status = http_status
        self.user_message = user_message


# 兼容旧 import 名
OfficeApiError = OpenOaError


@dataclass
class MintResult:
    authorization: str
    uid: int | None
    oa: str
    ttl_seconds: int
    display_name: str = ""


@dataclass
class OpenOaResponse:
    data: object
    http_status: int
    duration_ms: int
    message: str = ""


OfficeResponse = OpenOaResponse


class OpenOaClient:
    def __init__(self, base_url: str | None, success_codes: list[str] | tuple[str, ...] | None = None,
                 timeout: float = 10.0, transport: httpx.BaseTransport | None = None, hint_max: int = MAX_HINT):
        if not base_url:
            raise OpenOaError("OFFICE_API_NOT_CONFIGURED", "未配置 open-oa 地址")
        self.base_url = base_url.rstrip("/")
        self.success_codes = {str(c) for c in (success_codes or DEFAULT_SUCCESS_CODES)}
        self.timeout = timeout
        self._transport = transport
        self.hint_max = hint_max

    def _client(self, timeout: float | None) -> httpx.Client:
        return httpx.Client(base_url=self.base_url, timeout=timeout or self.timeout, transport=self._transport)

    def _send(self, method: str, path: str, *, timeout: float | None = None, **kw) -> tuple[httpx.Response, int]:
        from oa_agent.observability.upstream_trace import emit_upstream_http

        started = time.perf_counter()
        to = timeout if timeout is not None else self.timeout
        try:
            with self._client(timeout) as client:
                resp = client.request(method, path, **kw)
        except httpx.TimeoutException as exc:
            ms = int((time.perf_counter() - started) * 1000)
            emit_upstream_http(
                method=method, path=path, duration_ms=ms, error_code="UPSTREAM_TIMEOUT",
                error_summary=type(exc).__name__, timeout_seconds=float(to or 0),
            )
            raise OpenOaError("UPSTREAM_TIMEOUT", f"open-oa 超时：{type(exc).__name__}") from exc
        except httpx.HTTPError as exc:
            ms = int((time.perf_counter() - started) * 1000)
            emit_upstream_http(
                method=method, path=path, duration_ms=ms, error_code="UPSTREAM_UNAVAILABLE",
                error_summary=f"{type(exc).__name__}: {exc}", timeout_seconds=float(to or 0),
            )
            raise OpenOaError("UPSTREAM_UNAVAILABLE", f"open-oa 不可用：{type(exc).__name__}: {exc}") from exc
        ms = int((time.perf_counter() - started) * 1000)
        emit_upstream_http(
            method=method, path=path, duration_ms=ms, http_status=resp.status_code,
            timeout_seconds=float(to or 0),
        )
        return resp, ms

    def _unwrap(self, resp: httpx.Response) -> tuple[object, str]:
        from oa_agent.connectors.base import ConnectorError
        from oa_agent.connectors.envelope import parse_envelope

        if resp.status_code >= 400:
            body: object = _json_or_none(resp)
            json_decode_ok = True
        else:
            try:
                body = resp.json()
                json_decode_ok = True
            except ValueError:
                body = None
                json_decode_ok = False
        try:
            return parse_envelope(
                "oa_office",
                resp.status_code,
                body,
                success_codes=self.success_codes,
                hint_max=self.hint_max,
                json_decode_ok=json_decode_ok,
            )
        except ConnectorError as exc:
            message = exc.message
            user_message = exc.user_message or ""
            if not json_decode_ok and resp.status_code < 400:
                # HTTP 200 却是 HTML（如 ThinkPHP 未捕获异常页）：抽出标题/异常摘要，便于测调看见真实原因
                extracted = _extract_html_error(resp.text or "")
                ct = (resp.headers.get("content-type") or "").split(";")[0].strip()
                if extracted:
                    message = extracted
                    user_message = extracted
                else:
                    snippet = " ".join((resp.text or "").split())[:180]
                    message = (
                        f"open-oa 返回非 JSON（HTTP {resp.status_code}，"
                        f"Content-Type={ct or '未知'}，URL={resp.url}，正文摘要：{snippet or '（空）'}）"
                    )
            raise OpenOaError(
                exc.code,
                message,
                exc.http_status,
                user_message=user_message,
            ) from exc

    def mint(self, oa: str, gateway_secret: str | None) -> MintResult:
        data = self._mint_request({"oa": oa}, gateway_secret)
        if str(data.get("oa", oa)) != oa:
            raise OpenOaError("MINT_FAILED", "签发员工令牌失败：返回账号与请求不一致")
        return self._mint_result(data, oa)

    def mint_by_wework(self, wework_user_id: str, gateway_secret: str | None) -> MintResult:
        data = self._mint_request({"wework_user_id": wework_user_id}, gateway_secret)
        oa = str(data.get("oa") or "").strip()
        if not oa:
            raise OpenOaError("MINT_FAILED", "签发员工令牌失败：响应缺少 oa")
        return self._mint_result(data, oa)

    def _mint_request(self, who: dict, gateway_secret: str | None) -> dict:
        if not gateway_secret:
            raise OpenOaError("OFFICE_API_NOT_CONFIGURED", "未配置 AGENT_GATEWAY_SECRET")
        resp, _ = self._send("POST", MINT_PATH, data={**who, "gateway_secret": gateway_secret}, timeout=5.0)
        try:
            data, _ = self._unwrap(resp)
        except OpenOaError as exc:
            raise OpenOaError("MINT_FAILED", f"签发员工令牌失败：{exc.message}", exc.http_status,
                             user_message=exc.user_message) from exc
        if not isinstance(data, dict) or not data.get("authorization"):
            raise OpenOaError("MINT_FAILED", "签发员工令牌失败：响应缺少 authorization")
        return data

    @staticmethod
    def _mint_result(data: dict, oa: str) -> MintResult:
        expire = int(data.get("expire") or 1800)
        ttl = expire - int(time.time()) if expire > 1_000_000_000 else expire
        uid = data.get("uid")
        return MintResult(str(data["authorization"]), int(uid) if uid is not None else None, oa, max(0, ttl),
                          str(data.get("display_name") or oa))

    def get(self, path: str, params: dict, authorization: str, timeout: float | None = None,
            extra_headers: dict | None = None, request_charset: str | None = None) -> OpenOaResponse:
        from oa_agent.executor.param_wire import encode_query_string

        headers = {"Authorization": authorization}
        if extra_headers:
            headers.update({k: v for k, v in extra_headers.items() if v})
        # 按字符集手写 query，避免默认 UTF-8 导致 OA GBK 乱码
        charset = (request_charset or "utf-8").strip() or "utf-8"
        qs = encode_query_string(params or {}, charset)
        url = f"{path}?{qs}" if qs else path
        resp, ms = self._send("GET", url, headers=headers, timeout=timeout)
        data, hint = self._unwrap(resp)
        return OpenOaResponse(data, resp.status_code, ms, hint)

    def post(self, path: str, body: dict, authorization: str, *, timeout: float | None = None,
             idempotency_key: str | None = None, extra_headers: dict | None = None,
             content_type: str | None = None, params: dict | None = None,
             request_charset: str | None = None) -> OpenOaResponse:
        """POST：默认 JSON body；content_type=form-urlencoded 时按 request_charset 编码。"""
        from oa_agent.executor.param_wire import encode_query_string, encode_www_form

        headers = {"Authorization": authorization}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        if extra_headers:
            headers.update({k: v for k, v in extra_headers.items() if v})
        charset = (request_charset or "utf-8").strip() or "utf-8"
        qs = encode_query_string(params, charset)
        url = f"{path}?{qs}" if qs else path
        ct = (content_type or "").strip().lower()
        if ct.startswith("application/x-www-form-urlencoded") or ct.endswith("form-urlencoded"):
            raw, form_ct = encode_www_form(body or {}, charset)
            headers = {**headers, "Content-Type": form_ct}
            resp, ms = self._send("POST", url, content=raw, headers=headers, timeout=timeout)
        else:
            resp, ms = self._send(
                "POST", url, json=body or {}, headers=headers, timeout=timeout,
            )
        data, hint = self._unwrap(resp)
        return OpenOaResponse(data, resp.status_code, ms, hint)

    def _gateway_headers(self, gateway_secret: str) -> dict:
        if not gateway_secret:
            raise OpenOaError("OFFICE_API_NOT_CONFIGURED", "未配置 AGENT_GATEWAY_SECRET")
        return {GATEWAY_SECRET_HEADER: gateway_secret}

    def discover_exports(self, service: str, *, gateway_secret: str, timeout: float | None = None) -> list:
        """向导：列 Export public 方法（仅网关密钥）。"""
        headers = self._gateway_headers(gateway_secret)
        resp, _ = self._send(
            "POST", EXPORT_DISCOVER_PATH,
            json={"service": service},
            headers=headers,
            params={"gateway_secret": gateway_secret},
            timeout=timeout or 15.0,
        )
        data, _ = self._unwrap(resp)
        if isinstance(data, dict) and isinstance(data.get("methods"), list):
            return data["methods"]
        if isinstance(data, list):
            return data
        raise OpenOaError("UPSTREAM_BAD_RESPONSE", "export/discover 响应缺少 methods")

    def describe_export(
        self, service: str, method: str, *, gateway_secret: str, timeout: float | None = None,
    ) -> dict:
        """向导：单方法参数/call 草稿。"""
        headers = self._gateway_headers(gateway_secret)
        resp, _ = self._send(
            "POST", EXPORT_DESCRIBE_PATH,
            json={"service": service, "method": method},
            headers=headers,
            params={"gateway_secret": gateway_secret},
            timeout=timeout or 15.0,
        )
        data, _ = self._unwrap(resp)
        if not isinstance(data, dict):
            raise OpenOaError("UPSTREAM_BAD_RESPONSE", "export/describe 响应无效")
        return data

    def probe_export(
        self,
        *,
        service: str,
        method: str,
        oa: str,
        args: dict,
        call: str = "named_args",
        op: str = "read",
        gateway_secret: str,
        idempotency_key: str = "",
        timeout: float | None = None,
        identity_args: dict | None = None,
    ):
        """向导：指定测试员工真调一次。"""
        headers = self._gateway_headers(gateway_secret)
        body = {
            "service": service,
            "method": method,
            "oa": oa,
            "args": args or {},
            "call": call or "named_args",
            "op": op or "read",
            "identity_args": dict(identity_args or {}),
        }
        if idempotency_key:
            body["idempotency_key"] = idempotency_key
        resp, _ = self._send(
            "POST", EXPORT_PROBE_PATH,
            json=body,
            headers=headers,
            params={"gateway_secret": gateway_secret},
            timeout=timeout or 30.0,
        )
        data, _ = self._unwrap(resp)
        return data


def is_oa_web_upstream(upstream: str | None) -> bool:
    """业务上游标识是否为 OA Web（须走 invoke.php）。"""
    return (upstream or "").strip() == OA_WEB_UPSTREAM_KEY


def resolve_oa_web_target(*, invoke_target: str = "", path: str = "") -> str:
    """解析 include 目标：优先 invoke_target，否则用接口 path（排除 invoke.php 自身）。"""
    target = (invoke_target or "").strip().replace("\\", "/").lstrip("/")
    if target:
        return target
    raw = (path or "").strip().replace("\\", "/").lstrip("/")
    if not raw:
        return ""
    if raw.rstrip("/") == OA_WEB_INVOKE_PATH.strip("/").lstrip("/"):
        return ""
    return raw


def sign_confirm_assertion(
    *,
    oa: str,
    action: str,
    secret: str,
    uid: int | None = None,
    ttl_seconds: int = 120,
) -> str:
    """签发 OA Web invoke 写确认 HMAC（复用 assertion 密钥；iss/aud 与登录断言区分）。"""
    import base64
    import hashlib
    import hmac
    import json
    import secrets
    import time

    if not secret:
        raise OpenOaError("OA_NOT_CONFIGURED", "未配置 OA assertion HMAC 密钥")
    clean_oa = (oa or "").strip()
    clean_action = (action or "").strip()
    if not clean_oa or not clean_action:
        raise OpenOaError("INVALID_ARGUMENT", "确认断言缺少 oa 或 action")
    ttl = max(30, min(int(ttl_seconds or 120), 300))
    payload = {
        "oa": clean_oa,
        "action": clean_action,
        "exp": int(time.time()) + ttl,
        "nonce": secrets.token_hex(16),
        "iss": CONFIRM_ISS,
        "aud": CONFIRM_AUD,
    }
    if uid is not None:
        payload["uid"] = int(uid)
    body = base64.urlsafe_b64encode(json.dumps(payload, ensure_ascii=False).encode()).decode().rstrip("=")
    sig = hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()
    return body + "." + sig


OfficeApiClient = OpenOaClient


def mint_base_url(oa_settings: dict) -> str | None:
    """签发入口基址；已由 SettingsService.apply_oa_compat 做过旧字段映射。"""
    url = oa_settings.get("mint_base_url") or oa_settings.get("office_api_base_url")
    return str(url).rstrip("/") if url else None


def upstream_clients(oa_settings: dict) -> dict[str, OpenOaClient]:
    """业务上游客户端：来自 upstreams 目录（peer）；都以员工 Authorization 调用。"""
    codes = oa_settings.get("success_codes")
    hint_max = int(oa_settings.get("business_hint_max_chars") or MAX_HINT)
    items = list(oa_settings.get("upstreams") or [])
    if not items:
        base = oa_settings.get("office_api_base_url") or oa_settings.get("mint_base_url")
        if base:
            items = [{"key": DEFAULT_UPSTREAM, "label": "open-oa", "base_url": base}]
        for extra in oa_settings.get("extra_upstreams") or []:
            items.append(extra)
    if not items:
        return {DEFAULT_UPSTREAM: OpenOaClient(None, codes, hint_max=hint_max)}
    clients: dict[str, OpenOaClient] = {}
    for item in items:
        key = item["key"]
        clients[key] = OpenOaClient(item.get("base_url"), codes, hint_max=hint_max)
    return clients


def upstream_connectors(oa_settings: dict):
    from oa_agent.connectors.hub import ConnectorHub

    return ConnectorHub.from_office_settings(oa_settings)


def _json_or_none(resp: httpx.Response) -> object:
    try:
        return resp.json()
    except ValueError:
        return None
