"""只读 DuckDB 查询守卫：单语句 SELECT，限行限字节。"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from oa_agent.chat.sheet_index import dataset_dir, load_profile
from oa_agent.executor.executor import ToolError

MSG_NOT_READY = "表格索引尚未就绪，请稍后再查询或换用已读片段继续分析"
MSG_BAD_SQL = "仅允许单条只读 SELECT/WITH 查询"
MAX_ROWS = 200
MAX_CHARS = 80_000

_FORBIDDEN = re.compile(
    r"\b(insert|update|delete|drop|alter|create|attach|copy|export|pragma|call|execute|load|install|update|replace|merge|truncate|grant|revoke)\b",
    re.I,
)
_MULTI = re.compile(r";\s*\S")


def open_connection(data_dir: Path, tenant_id: str, file_id: str):
    import duckdb

    root = dataset_dir(data_dir, tenant_id, file_id)
    profile = load_profile(data_dir, tenant_id, file_id)
    if profile is None:
        raise ToolError("SHEET_NOT_READY", MSG_NOT_READY, user_message=MSG_NOT_READY)
    # 内存库 + 按 profile 挂 parquet 视图，避免只读库无法建视图、路径漂移问题
    con = duckdb.connect(":memory:")
    for sheet in profile.get("sheets") or []:
        name = str((sheet or {}).get("name") or "").strip()
        if not name:
            continue
        parquet = root / f"{name}.parquet"
        if not parquet.is_file():
            continue
        view = f"s_{name}"
        lit = str(parquet).replace("\\", "/").replace("'", "''")
        con.execute(f'CREATE OR REPLACE VIEW "{view}" AS SELECT * FROM read_parquet(\'{lit}\')')
    return con


def validate_sql(sql: str) -> str:
    text = (sql or "").strip().rstrip(";").strip()
    if not text or len(text) > 4000:
        raise ToolError("INVALID_ARGUMENT", "SQL 不能为空且不超过 4000 字")
    if _MULTI.search(text + " "):
        raise ToolError("INVALID_ARGUMENT", MSG_BAD_SQL)
    lowered = text.lstrip().lower()
    if not (lowered.startswith("select") or lowered.startswith("with")):
        raise ToolError("INVALID_ARGUMENT", MSG_BAD_SQL)
    if _FORBIDDEN.search(text):
        raise ToolError("INVALID_ARGUMENT", MSG_BAD_SQL)
    return text


def run_query(
    *,
    data_dir: Path,
    tenant_id: str,
    file_id: str,
    sql: str,
    max_rows: int = MAX_ROWS,
) -> dict[str, Any]:
    clean = validate_sql(sql)
    limit = max(1, min(int(max_rows or MAX_ROWS), MAX_ROWS))
    wrapped = f"SELECT * FROM ({clean}) AS _q LIMIT {limit}"
    con = open_connection(data_dir, tenant_id, file_id)
    try:
        cur = con.execute(wrapped)
        cols = [d[0] for d in (cur.description or [])]
        rows = cur.fetchall()
    except ToolError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ToolError(
            "SHEET_QUERY_FAILED",
            f"查询失败：{type(exc).__name__}: {exc}",
            user_message="表格查询失败，请改写 SQL 或缩小范围后重试",
        ) from exc
    finally:
        con.close()
    items = []
    size = 0
    for row in rows:
        item = {cols[i]: _jsonable(row[i]) for i in range(len(cols))}
        chunk = str(item)
        size += len(chunk)
        if size > MAX_CHARS:
            break
        items.append(item)
    return {
        "file_id": file_id,
        "columns": cols,
        "rows": items,
        "shown": len(items),
        "truncated": len(items) < len(rows) or size > MAX_CHARS,
        "sql": clean,
        "note": "仅返回有限行供推理；需要完整结果请 export。除身份证/手机号/银行卡外字段原样可见。",
    }


def _jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)
