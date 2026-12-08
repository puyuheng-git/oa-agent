"""上游 HTTP 调用埋点：contextvar 绑定当前 RunRecorder，无 recorder 时静默。"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Iterator
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from oa_agent.observability.redact import redact_secrets

_recorder: ContextVar[Any] = ContextVar("upstream_recorder", default=None)
_tool_name: ContextVar[str | None] = ContextVar("upstream_tool_name", default=None)
_connector: ContextVar[str | None] = ContextVar("upstream_connector", default=None)

_SENSITIVE_QUERY = frozenset({
    "token", "access_token", "authorization", "password", "secret", "gateway_secret", "key",
})


@contextmanager
def bind_upstream(
    recorder: Any | None,
    *,
    tool_name: str | None = None,
    connector: str | None = None,
) -> Iterator[None]:
    t_rec = _recorder.set(recorder)
    t_tool = _tool_name.set(tool_name)
    t_conn = _connector.set(connector)
    try:
        yield
    finally:
        _recorder.reset(t_rec)
        _tool_name.reset(t_tool)
        _connector.reset(t_conn)


def sanitize_path(path: str) -> str:
    """去掉 query 中的敏感参数，保留 path + 安全 query。"""
    if not path:
        return ""
    parts = urlsplit(path if "://" not in path else path)
    # path 可能是 "/x?a=1" 相对形式
    if "://" not in path and "?" in path:
        base, _, qs = path.partition("?")
        pairs = [(k, v) for k, v in parse_qsl(qs, keep_blank_values=True) if k.lower() not in _SENSITIVE_QUERY]
        return base + (("?" + urlencode(pairs)) if pairs else "")
    query_pairs = [
        (k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if k.lower() not in _SENSITIVE_QUERY
    ]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query_pairs), ""))


def emit_upstream_http(
    *,
    method: str,
    path: str,
    duration_ms: int,
    http_status: int | None = None,
    biz_code: str | None = None,
    error_code: str | None = None,
    error_summary: str | None = None,
    attempt: int = 1,
    timeout_seconds: float | None = None,
    connector: str | None = None,
) -> None:
    rec = _recorder.get()
    if rec is None or not hasattr(rec, "event"):
        return
    meta = {
        "method": method.upper(),
        "path": sanitize_path(path)[:500],
        "http_status": http_status,
        "biz_code": biz_code,
        "connector": connector or _connector.get() or "open_oa",
        "attempt": attempt,
        "timeout_seconds": timeout_seconds,
    }
    summary = redact_secrets(error_summary, 200) if error_summary else None
    rec.event(
        "upstream_http",
        status="error" if error_code else "ok",
        duration_ms=duration_ms,
        tool_name=_tool_name.get(),
        error_code=error_code,
        error_summary=summary,
        metadata=meta,
    )
