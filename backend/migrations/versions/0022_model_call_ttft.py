"""agent_model_call_log 增加 ttft_ms（首 token 耗时，毫秒）。

Revision ID: 0022_model_call_ttft
Revises: 0021_run_event_status_len
Create Date: 2026-12-09
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0022_model_call_ttft"
down_revision = "0021_run_event_status_len"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("agent_model_call_log", sa.Column("ttft_ms", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("agent_model_call_log", "ttft_ms")
