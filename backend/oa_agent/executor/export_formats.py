"""多格式导出编码：xlsx/csv/html/md/json/txt + zip bundle。"""

from __future__ import annotations

import csv
import html
import io
import json
import re
import zipfile
from typing import Any

from oa_agent.executor.xlsx_export import content_to_xlsx, table_from_content

_UNSAFE = re.compile(r"[^0-9A-Za-z_.\-\u4e00-\u9fff]+")

FORMATS = frozenset({"xlsx", "csv", "html", "md", "json", "txt"})
CONTENT_TYPES = {
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "csv": "text/csv; charset=utf-8",
    "html": "text/html; charset=utf-8",
    "md": "text/markdown; charset=utf-8",
    "json": "application/json; charset=utf-8",
    "txt": "text/plain; charset=utf-8",
    "zip": "application/zip",
}


def normalize_format(value: object, filename: str = "") -> str:
    raw = str(value or "").strip().lower().lstrip(".")
    if raw in FORMATS:
        return raw
    lower = (filename or "").lower()
    for fmt in FORMATS:
        if lower.endswith("." + fmt):
            return fmt
    if lower.endswith(".zip"):
        return "zip"
    return "txt"


def safe_filename(raw: object, *, default: str = "导出", ext: str = "txt") -> str:
    text = str(raw or "").replace("\\", "/").split("/")[-1].strip()
    stem = re.sub(r"\.[A-Za-z0-9]+$", "", text)
    stem = _UNSAFE.sub("_", stem).strip("._") or default
    stem = stem[:60].rstrip("._")
    ext = (ext or "txt").lstrip(".").lower()
    name = f"{stem}.{ext}"
    return name[:80]


def sanitize_export_content(content: str | None) -> str:
    """剥模型思考包裹后的可见正文（与对话路径同一套 peel，无业务关键词黑名单）。"""
    from oa_agent.runtime.llm import _strip_think_blocks, peel_think_wrap

    text = _strip_think_blocks(content or "").strip()
    if not text:
        return ""
    _, body = peel_think_wrap(text)
    return (body or text).strip()


def _looks_like_authored_html(text: str) -> bool:
    """模型已写出的网页，不能再按逗号拆成表格（CSS 的 font-family 等会被切碎）。"""
    sample = (text or "").lstrip()[:4000].lower()
    if not sample.startswith("<"):
        return False
    if sample.startswith("<!doctype") or sample.startswith("<html"):
        return True
    return any(mark in sample for mark in ("<style", "<svg", "<body", "<head", "<canvas"))


def encode_export(
    *,
    fmt: str,
    content: str | None = None,
    headers: list[str] | None = None,
    rows: list[list[Any]] | None = None,
) -> bytes:
    fmt = normalize_format(fmt)
    if headers is not None or rows is not None:
        head = [str(h) for h in (headers or [])]
        body = [[("" if c is None else c) for c in row] for row in (rows or [])]
        if not head and body:
            head = [f"col{i+1}" for i in range(len(body[0]))]
        if fmt == "xlsx":
            from oa_agent.executor.xlsx_export import build_xlsx
            return build_xlsx(head or ["内容"], body)
        if fmt == "csv":
            return _csv_bytes(head, body)
        if fmt == "html":
            return _html_table(head, body).encode("utf-8")
        if fmt == "md":
            return _md_table(head, body).encode("utf-8")
        if fmt == "json":
            payload = {"headers": head, "rows": body}
            return json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        # txt
        buf = io.StringIO()
        if head:
            buf.write("\t".join(head) + "\n")
        for row in body:
            buf.write("\t".join("" if c is None else str(c) for c in row) + "\n")
        return buf.getvalue().encode("utf-8")

    text = content if isinstance(content, str) else ""
    if fmt == "html" and _looks_like_authored_html(text):
        return text.encode("utf-8")
    if fmt == "xlsx":
        return content_to_xlsx(text)
    if fmt == "csv":
        head, body = table_from_content(text)
        return _csv_bytes(head, body)
    if fmt == "html":
        head, body = table_from_content(text)
        if head != ["内容"] or (body and len(body[0]) > 1):
            return _html_table(head, body).encode("utf-8")
        return _html_pre(text).encode("utf-8")
    if fmt == "md":
        head, body = table_from_content(text)
        if head != ["内容"] or (body and len(body[0]) > 1):
            return _md_table(head, body).encode("utf-8")
        return text.encode("utf-8")
    if fmt == "json":
        raw = text.strip()
        if raw.startswith("{") or raw.startswith("["):
            try:
                json.loads(raw)
                return raw.encode("utf-8")
            except json.JSONDecodeError:
                pass
        head, body = table_from_content(text)
        return json.dumps({"headers": head, "rows": body}, ensure_ascii=False, indent=2).encode("utf-8")
    return text.encode("utf-8")


def encode_zip(files: list[dict[str, Any]]) -> bytes:
    buf = io.BytesIO()
    used: set[str] = set()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for i, item in enumerate(files):
            if not isinstance(item, dict):
                continue
            fmt = normalize_format(item.get("format"), str(item.get("filename") or ""))
            if fmt == "zip":
                fmt = "txt"
            name = safe_filename(item.get("filename") or f"file{i+1}", ext=fmt)
            if name in used:
                stem = name.rsplit(".", 1)[0]
                name = safe_filename(f"{stem}_{i+1}", ext=fmt)
            used.add(name)
            data = encode_export(
                fmt=fmt,
                content=item.get("content") if isinstance(item.get("content"), str) else None,
                headers=item.get("headers") if isinstance(item.get("headers"), list) else None,
                rows=item.get("rows") if isinstance(item.get("rows"), list) else None,
            )
            zf.writestr(name, data)
    return buf.getvalue()


def _csv_bytes(headers: list[str], rows: list[list[Any]]) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf)
    if headers:
        writer.writerow(headers)
    for row in rows:
        writer.writerow(["" if c is None else c for c in row])
    return buf.getvalue().encode("utf-8-sig")


def _html_table(headers: list[str], rows: list[list[Any]]) -> str:
    th = "".join(f"<th>{html.escape(str(h))}</th>" for h in headers)
    body = []
    for row in rows:
        tds = "".join(f"<td>{html.escape('' if c is None else str(c))}</td>" for c in row)
        body.append(f"<tr>{tds}</tr>")
    return (
        "<!DOCTYPE html><html><head><meta charset=\"utf-8\"/>"
        "<title>导出</title></head><body>"
        f"<table border=\"1\" cellpadding=\"4\" cellspacing=\"0\"><thead><tr>{th}</tr></thead>"
        f"<tbody>{''.join(body)}</tbody></table></body></html>"
    )


def _html_pre(text: str) -> str:
    return (
        "<!DOCTYPE html><html><head><meta charset=\"utf-8\"/></head><body>"
        f"<pre>{html.escape(text)}</pre></body></html>"
    )


def _md_table(headers: list[str], rows: list[list[Any]]) -> str:
    if not headers:
        return ""
    lines = [
        "| " + " | ".join(str(h).replace("|", "\\|") for h in headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
    ]
    for row in rows:
        cells = [("" if i >= len(row) or row[i] is None else str(row[i])).replace("|", "\\|") for i in range(len(headers))]
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"
