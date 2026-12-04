"""表格附件异步索引：xlsx/xls/csv → Parquet + profile（DuckDB 可查询）。"""

from __future__ import annotations

import csv
import io
import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

INDEXABLE_EXT = frozenset({"xlsx", "xls", "csv"})
STATUS_PENDING = "pending"
STATUS_RUNNING = "running"
STATUS_READY = "ready"
STATUS_FAILED = "failed"
STATUS_SKIPPED = "skipped"

MAX_ROWS_HARD = 500_000
SAMPLE_ROWS = 30
SMALL_ROW_FASTPATH = 3_000


_SAFE = re.compile(r"[^0-9A-Za-z_\u4e00-\u9fff]+")


def is_indexable_filename(filename: str) -> bool:
    base = (filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    if "." not in base:
        return False
    return base.rsplit(".", 1)[-1].lower() in INDEXABLE_EXT


def dataset_dir(data_dir: Path, tenant_id: str, file_id: str) -> Path:
    tenant = _SAFE.sub("_", tenant_id or "default").strip("._") or "default"
    fid = _SAFE.sub("_", file_id or "file").strip("._") or "file"
    return Path(data_dir) / "datasets" / tenant / fid


def _ext(filename: str) -> str:
    base = (filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    return base.rsplit(".", 1)[-1].lower() if "." in base else ""


def _safe_sheet(name: str, index: int) -> str:
    raw = _SAFE.sub("_", (name or "").strip()).strip("._") or f"sheet{index}"
    return raw[:64]


@dataclass(frozen=True)
class IndexResult:
    status: str
    row_count: int
    sheet_names: list[str]
    dataset_rel: str
    profile: dict[str, Any]
    error: str | None = None


def build_index(
    *,
    data_dir: Path,
    tenant_id: str,
    file_id: str,
    filename: str,
    raw: bytes,
) -> IndexResult:
    """同步构建索引；调用方负责更新 DB 状态。"""
    root = dataset_dir(data_dir, tenant_id, file_id)
    root.mkdir(parents=True, exist_ok=True)
    try:
        sheets = _load_sheets(filename, raw)
        if not sheets:
            return IndexResult(STATUS_FAILED, 0, [], "", {}, error="未解析到任何工作表")
        total = 0
        names: list[str] = []
        profile_sheets: list[dict[str, Any]] = []
        import duckdb

        con = duckdb.connect(str(root / "dataset.duckdb"))
        try:
            for i, (sheet_name, headers, rows) in enumerate(sheets):
                safe = _safe_sheet(sheet_name, i + 1)
                names.append(safe)
                if total + len(rows) > MAX_ROWS_HARD:
                    rows = rows[: max(0, MAX_ROWS_HARD - total)]
                total += len(rows)
                path = root / f"{safe}.parquet"
                _write_parquet(con, path, headers, rows)
                view = f"s_{safe}"
                # DuckDB 不允许在 CREATE VIEW 里用 prepared parameter
                lit = str(path).replace("\\", "/").replace("'", "''")
                con.execute(f'CREATE OR REPLACE VIEW "{view}" AS SELECT * FROM read_parquet(\'{lit}\')')
                profile_sheets.append(_sheet_profile(safe, headers, rows))
                if total >= MAX_ROWS_HARD:
                    break
            meta = {
                "file_id": file_id,
                "filename": filename,
                "sheets": profile_sheets,
                "row_count": total,
            }
            (root / "profile.json").write_text(
                json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8",
            )
        finally:
            con.close()
        rel = str(Path("datasets") / _SAFE.sub("_", tenant_id or "default").strip("._") / _SAFE.sub("_", file_id).strip("._"))
        return IndexResult(STATUS_READY, total, names, rel.replace("\\", "/"), meta)
    except Exception as exc:  # noqa: BLE001
        log.exception("sheet index failed file_id=%s", file_id)
        return IndexResult(STATUS_FAILED, 0, [], "", {}, error=f"{type(exc).__name__}: {exc}"[:500])


def load_profile(data_dir: Path, tenant_id: str, file_id: str) -> dict[str, Any] | None:
    path = dataset_dir(data_dir, tenant_id, file_id) / "profile.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _load_sheets(filename: str, raw: bytes) -> list[tuple[str, list[str], list[list[Any]]]]:
    ext = _ext(filename)
    if ext == "csv":
        return [_load_csv(raw)]
    if ext == "xlsx":
        return _load_xlsx(raw)
    if ext == "xls":
        return _load_xls(raw)
    return []


def _load_csv(raw: bytes) -> tuple[str, list[str], list[list[Any]]]:
    text = raw.decode("utf-8-sig", errors="replace")
    rows = list(csv.reader(io.StringIO(text)))
    rows = [r for r in rows if any(str(c).strip() for c in r)]
    if not rows:
        return "Sheet1", ["col1"], []
    headers = [str(c).strip() or f"col{i+1}" for i, c in enumerate(rows[0])]
    body = [[_cell(c) for c in row] for row in rows[1:MAX_ROWS_HARD + 1]]
    return "Sheet1", _uniq_headers(headers), body


def _load_xlsx(raw: bytes) -> list[tuple[str, list[str], list[list[Any]]]]:
    import openpyxl

    wb = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    out: list[tuple[str, list[str], list[list[Any]]]] = []
    try:
        for ws in wb.worksheets:
            rows_iter = ws.iter_rows(values_only=True)
            try:
                first = next(rows_iter)
            except StopIteration:
                continue
            headers = [str(c).strip() if c is not None else "" for c in first]
            if not any(headers):
                headers = [f"col{i+1}" for i in range(len(first) or 1)]
            headers = _uniq_headers([h or f"col{i+1}" for i, h in enumerate(headers)])
            body: list[list[Any]] = []
            for row in rows_iter:
                if len(body) >= MAX_ROWS_HARD:
                    break
                vals = [_cell(c) for c in row]
                if any(str(v).strip() for v in vals):
                    body.append(vals)
            out.append((ws.title or f"Sheet{len(out)+1}", headers, body))
    finally:
        wb.close()
    return out


def _load_xls(raw: bytes) -> list[tuple[str, list[str], list[list[Any]]]]:
    import xlrd

    book = xlrd.open_workbook(file_contents=raw)
    out: list[tuple[str, list[str], list[list[Any]]]] = []
    for sheet in book.sheets():
        if sheet.nrows < 1:
            continue
        headers = [str(sheet.cell_value(0, c)).strip() or f"col{c+1}" for c in range(sheet.ncols)]
        headers = _uniq_headers(headers)
        body: list[list[Any]] = []
        for r in range(1, min(sheet.nrows, MAX_ROWS_HARD + 1)):
            vals = [_cell(sheet.cell_value(r, c)) for c in range(sheet.ncols)]
            if any(str(v).strip() for v in vals):
                body.append(vals)
        out.append((sheet.name or f"Sheet{len(out)+1}", headers, body))
    return out


def _uniq_headers(headers: list[str]) -> list[str]:
    seen: dict[str, int] = {}
    out: list[str] = []
    for h in headers:
        base = _SAFE.sub("_", h).strip("._") or "col"
        base = base[:64]
        n = seen.get(base, 0)
        seen[base] = n + 1
        out.append(base if n == 0 else f"{base}_{n+1}")
    return out


def _cell(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, (int, float, bool)):
        return value
    return str(value)


def _write_parquet(con: Any, path: Path, headers: list[str], rows: list[list[Any]]) -> None:
    """先写 CSV 再 COPY 为 parquet，避免逐行 INSERT 过慢。"""
    cols = headers or ["col1"]
    width = len(cols)
    csv_path = path.with_suffix(".csv")
    with csv_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(cols)
        if not rows:
            writer.writerow([""] * width)
        for row in rows:
            padded = list(row[:width]) + [None] * max(0, width - len(row))
            writer.writerow(["" if c is None else c for c in padded[:width]])
    # 路径经 Path 生成，禁止外部拼接
    csv_lit = str(csv_path).replace("\\", "/").replace("'", "''")
    out_lit = str(path).replace("\\", "/").replace("'", "''")
    con.execute(
        f"COPY (SELECT * FROM read_csv_auto('{csv_lit}', HEADER=true, ALL_VARCHAR=true)) "
        f"TO '{out_lit}' (FORMAT PARQUET)"
    )
    try:
        csv_path.unlink(missing_ok=True)
    except OSError:
        pass


def _sheet_profile(name: str, headers: list[str], rows: list[list[Any]]) -> dict[str, Any]:
    sample = rows[:SAMPLE_ROWS]
    cols = []
    for i, h in enumerate(headers):
        vals = [r[i] if i < len(r) else None for r in rows]
        non_null = [v for v in vals if v is not None and str(v).strip() != ""]
        cols.append({
            "name": h,
            "non_null": len(non_null),
            "nulls": len(vals) - len(non_null),
            "sample": [str(v)[:80] for v in non_null[:5]],
        })
    return {
        "name": name,
        "rows": len(rows),
        "columns": cols,
        "sample_rows": [
            {headers[i]: ("" if i >= len(row) or row[i] is None else str(row[i])[:120]) for i in range(len(headers))}
            for row in sample
        ],
    }
