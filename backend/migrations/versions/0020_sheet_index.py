"""ExportFile 表格异步索引字段。

Revision ID: 0020_sheet_index
Revises: 0019_employee_profile
Create Date: 2026-12-04
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0020_sheet_index"
down_revision = "0019_employee_profile"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "agent_export_file",
        sa.Column("index_status", sa.String(16), nullable=True),
    )
    op.add_column(
        "agent_export_file",
        sa.Column("index_error", sa.String(512), nullable=True),
    )
    op.add_column(
        "agent_export_file",
        sa.Column("row_count", sa.BigInteger(), nullable=True),
    )
    op.add_column(
        "agent_export_file",
        sa.Column("sheet_names_json", sa.JSON(), nullable=True),
    )
    op.add_column(
        "agent_export_file",
        sa.Column("dataset_path", sa.String(512), nullable=True),
    )
    op.create_index(
        "ix_export_index_status",
        "agent_export_file",
        ["tenant_id", "index_status", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_export_index_status", table_name="agent_export_file")
    op.drop_column("agent_export_file", "dataset_path")
    op.drop_column("agent_export_file", "sheet_names_json")
    op.drop_column("agent_export_file", "row_count")
    op.drop_column("agent_export_file", "index_error")
    op.drop_column("agent_export_file", "index_status")
