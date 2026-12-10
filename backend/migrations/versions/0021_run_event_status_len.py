"""加宽 agent_run_event.status，容纳 waiting_confirmation。

Revision ID: 0021_run_event_status_len
Revises: 0020_sheet_index
Create Date: 2026-12-09

根因：run 状态 waiting_confirmation 为 21 字符，事件表 status 原为 String(16)，
补写/直写时报 Data too long for column 'status'。与 agent_run.run_status(24) 对齐。
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0021_run_event_status_len"
down_revision = "0020_sheet_index"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # SQLite 不支持 ALTER COLUMN TYPE；batch 在 MySQL 上仍是 MODIFY，在 SQLite 上重建表。
    with op.batch_alter_table("agent_run_event") as batch_op:
        batch_op.alter_column(
            "status",
            existing_type=sa.String(16),
            type_=sa.String(24),
            existing_nullable=True,
        )


def downgrade() -> None:
    with op.batch_alter_table("agent_run_event") as batch_op:
        batch_op.alter_column(
            "status",
            existing_type=sa.String(24),
            type_=sa.String(16),
            existing_nullable=True,
        )
