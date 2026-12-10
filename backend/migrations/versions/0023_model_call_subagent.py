"""agent_model_call_log 标记子 Agent 调用方。

Revision ID: 0023_model_call_subagent
Revises: 0022_model_call_ttft
Create Date: 2026-12-10
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0023_model_call_subagent"
down_revision = "0022_model_call_ttft"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("agent_model_call_log", sa.Column("call_kind", sa.String(16), nullable=True))
    op.add_column("agent_model_call_log", sa.Column("subagent_label", sa.String(64), nullable=True))
    op.add_column("agent_model_call_log", sa.Column("subagent_type", sa.String(32), nullable=True))
    op.add_column("agent_model_call_log", sa.Column("subagent_id", sa.String(64), nullable=True))


def downgrade() -> None:
    op.drop_column("agent_model_call_log", "subagent_id")
    op.drop_column("agent_model_call_log", "subagent_type")
    op.drop_column("agent_model_call_log", "subagent_label")
    op.drop_column("agent_model_call_log", "call_kind")
