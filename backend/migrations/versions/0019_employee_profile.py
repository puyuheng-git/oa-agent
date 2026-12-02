"""员工档案 agent_employee_profile（姓名 / 部门）。

Revision ID: 0019_employee_profile
Revises: 0018_mcp_employee_open
Create Date: 2026-12-02
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

revision = "0019_employee_profile"
down_revision = "0018_mcp_employee_open"
branch_labels = None
depends_on = None

BIGINT = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
DT = sa.DateTime().with_variant(mysql.DATETIME(fsp=3), "mysql")
MYSQL_OPTS = {"mysql_charset": "utf8mb4", "mysql_collate": "utf8mb4_unicode_ci", "mysql_engine": "InnoDB"}


def upgrade() -> None:
    op.create_table(
        "agent_employee_profile",
        sa.Column("id", BIGINT, primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.String(32), nullable=False, server_default="dscpa"),
        sa.Column("oa", sa.String(64), nullable=False),
        sa.Column("display_name", sa.String(128), nullable=False, server_default=""),
        sa.Column("department", sa.String(128), nullable=False, server_default=""),
        sa.Column("updated_at", DT, nullable=False),
        sa.UniqueConstraint("tenant_id", "oa", name="uk_employee_profile_oa"),
        **MYSQL_OPTS,
    )


def downgrade() -> None:
    op.drop_table("agent_employee_profile")