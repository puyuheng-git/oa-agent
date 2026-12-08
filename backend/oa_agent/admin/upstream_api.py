"""/v1/admin/upstream：上游 HTTP 健康聚合。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, Query

from oa_agent.auth.rbac import AdminCtx, admin_read
from oa_agent.db.types import utcnow
from oa_agent.errors import AppError
from oa_agent.observability.upstream_stats import compute_upstream_stats

router = APIRouter(prefix="/v1/admin/upstream", tags=["admin-upstream"])
VIEW = "ops.run.view"
MAX_RANGE = timedelta(days=92)
DEFAULT_RANGE = timedelta(hours=24)


def _aware(value: datetime | None) -> datetime | None:
    return value if value is None or value.tzinfo else value.replace(tzinfo=UTC)


def _range(start: datetime | None, end: datetime | None) -> tuple[datetime, datetime]:
    end = _aware(end) or utcnow()
    start = _aware(start) or end - DEFAULT_RANGE
    if start >= end:
        raise AppError(422, "VALIDATION_ERROR", "开始时间必须早于结束时间")
    if end - start > MAX_RANGE:
        raise AppError(422, "VALIDATION_ERROR", "时间范围不能超过 92 天")
    return start, end


@router.get("/stats")
def upstream_stats(
    start: datetime | None = None,
    end: datetime | None = None,
    top_n: int = Query(10, ge=1, le=50),
    ctx: AdminCtx = Depends(admin_read(VIEW)),
):
    start, end = _range(start, end)
    cfg = ctx.runtime.settings_svc.effective(ctx.db, "runtime")
    p95_min = int(cfg.get("p95_min_samples") or 20)
    data = compute_upstream_stats(ctx.db, ctx.runtime.tenant_id, start, end, top_n=top_n, p95_min=p95_min)
    return {**data, "range": {"start": start, "end": end}, "generated_at": utcnow()}
