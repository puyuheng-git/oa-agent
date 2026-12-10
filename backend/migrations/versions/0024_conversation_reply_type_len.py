"""加宽 agent_conversation_message.reply_type，容纳 confirmation_pending。

Revision ID: 0024_conversation_reply_type_len
Revises: 0023_model_call_subagent
Create Date: 2026-12-10

根因：confirmation_pending 为 20 字符，reply_type 原为 String(16)；
MySQL 写入截断后历史回读不再渲染确认卡（离开会话再回来确认窗消失）。
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0024_conversation_reply_type_len"
down_revision = "0023_model_call_subagent"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("agent_conversation_message") as batch_op:
        batch_op.alter_column(
            "reply_type",
            existing_type=sa.String(16),
            type_=sa.String(32),
            existing_nullable=True,
        )


def downgrade() -> None:
    with op.batch_alter_table("agent_conversation_message") as batch_op:
        batch_op.alter_column(
            "reply_type",
            existing_type=sa.String(32),
            type_=sa.String(16),
            existing_nullable=True,
        )
