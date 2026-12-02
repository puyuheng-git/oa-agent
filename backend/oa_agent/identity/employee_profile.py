"""员工档案 upsert：换票 / launch 时写入 oa、姓名、部门。"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.orm import Session

from oa_agent.db.models import EmployeeProfile
from oa_agent.db.types import utcnow


def upsert_employee_profile(
    db: Session,
    tenant_id: str,
    oa: str,
    *,
    display_name: str | None = None,
    department: str | None = None,
) -> None:
    clean = (oa or "").strip()
    if not clean:
        return
    row = db.execute(
        sa.select(EmployeeProfile).where(EmployeeProfile.tenant_id == tenant_id, EmployeeProfile.oa == clean)
    ).scalar_one_or_none()
    dn = (display_name or "").strip() if display_name is not None else None
    dept = (department or "").strip() if department is not None else None
    now = utcnow()
    if row is None:
        db.add(
            EmployeeProfile(
                tenant_id=tenant_id,
                oa=clean,
                display_name=(dn or clean)[:128],
                department=(dept or "")[:128],
                updated_at=now,
            )
        )
        return
    if dn:
        # 勿用纯账号覆盖已有真实姓名；mint / assertion 补全时会写入非 oa 的 display_name
        if dn != clean or not row.display_name or row.display_name == clean:
            row.display_name = dn[:128]
    if dept:
        row.department = dept[:128]
    row.updated_at = now


def load_employee_profiles(db: Session, tenant_id: str, oas: set[str] | list[str]) -> dict[str, dict[str, str]]:
    keys = {str(o).strip() for o in oas if str(o).strip()}
    if not keys:
        return {}
    rows = db.execute(
        sa.select(EmployeeProfile.oa, EmployeeProfile.display_name, EmployeeProfile.department).where(
            EmployeeProfile.tenant_id == tenant_id, EmployeeProfile.oa.in_(keys)
        )
    ).all()
    out: dict[str, dict[str, str]] = {}
    for row in rows:
        out[row.oa] = {
            "display_name": row.display_name or row.oa,
            "department": row.department or "",
        }
    return out