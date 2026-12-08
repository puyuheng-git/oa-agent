"""上游 HTTP（upstream_http 事件）聚合统计。"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Session

from oa_agent.db.models import Run, RunEvent
from oa_agent.observability.run_stats import percentile


def compute_upstream_stats(
    db: Session, tenant_id: str, start: datetime, end: datetime, *, top_n: int = 10, p95_min: int = 20,
) -> dict:
    run_ids = list(db.scalars(
        sa.select(Run.run_id).where(
            Run.tenant_id == tenant_id,
            Run.started_at >= start,
            Run.started_at < end,
        )
    ).all())
    if not run_ids:
        return _empty()

    rows = db.execute(
        sa.select(
            RunEvent.duration_ms, RunEvent.error_code, RunEvent.status, RunEvent.tool_name, RunEvent.metadata_json,
        ).where(
            RunEvent.run_id.in_(run_ids),
            RunEvent.event_type == "upstream_http",
            RunEvent.occurred_at >= start,
            RunEvent.occurred_at < end,
        )
    ).all()

    total = len(rows)
    if total == 0:
        return _empty()

    errors = 0
    durations: list[int] = []
    by_path: dict[str, list[int]] = defaultdict(list)
    err_paths: Counter[str] = Counter()
    by_connector: Counter[str] = Counter()

    for duration_ms, error_code, status, tool_name, meta in rows:
        meta = meta if isinstance(meta, dict) else {}
        path = str(meta.get("path") or tool_name or "(unknown)")
        connector = str(meta.get("connector") or "open_oa")
        by_connector[connector] += 1
        if error_code or status == "error":
            errors += 1
            err_paths[path] += 1
        if isinstance(duration_ms, int):
            durations.append(duration_ms)
            by_path[path].append(duration_ms)

    durations.sort()
    slowest = sorted(
        (
            {"path": p, "p95_ms": percentile(sorted(vs), 0.95), "samples": len(vs), "avg_ms": int(sum(vs) / len(vs))}
            for p, vs in by_path.items() if vs
        ),
        key=lambda x: (x["p95_ms"] is None, -(x["p95_ms"] or 0)),
    )[:top_n]
    error_paths = [{"path": p, "count": c} for p, c in err_paths.most_common(top_n)]

    return {
        "total": total,
        "error_count": errors,
        "error_rate": round(errors / total, 4) if total else 0.0,
        "duration_ms": {
            "samples": len(durations),
            "p50": percentile(durations, 0.50),
            "p95": percentile(durations, 0.95) if len(durations) >= p95_min else None,
            "p95_insufficient": len(durations) < p95_min,
        },
        "slowest_paths": slowest,
        "error_paths": error_paths,
        "by_connector": dict(by_connector),
    }


def _empty() -> dict:
    return {
        "total": 0,
        "error_count": 0,
        "error_rate": 0.0,
        "duration_ms": {"samples": 0, "p50": None, "p95": None, "p95_insufficient": True},
        "slowest_paths": [],
        "error_paths": [],
        "by_connector": {},
    }
