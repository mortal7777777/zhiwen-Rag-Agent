"""ux improvements archive runs feedback

Revision ID: c1d5c3ff3b1f
Revises: e8a1c3d5f7b9
Create Date: 2026-12-18

体验改进（2026-12-18）：
- conversations.archived / archived_at：会话归档（软隐藏，可恢复）；
- agent_runs.message_id：运行记录与助手消息一一对应（每轮用量折叠行、
  回答质量反馈在运行回放里可见）；
- message_feedback：回答质量反馈（👍/👎 + 简短原因），每条消息一条。

启动流程先 create_all 再 upgrade：全新库的表/列已由模型建出；旧库收编
测试可能只建了部分表，这里按 has_table/column 守卫逐项添加。
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = "c1d5c3ff3b1f"
down_revision: Union[str, Sequence[str], None] = "e8a1c3d5f7b9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _columns(table: str) -> set[str] | None:
    bind = op.get_bind()
    if not sa.inspect(bind).has_table(table):
        return None
    return {col["name"] for col in sa.inspect(bind).get_columns(table)}


def _indexes(table: str) -> set[str]:
    bind = op.get_bind()
    if not sa.inspect(bind).has_table(table):
        return set()
    return {idx["name"] for idx in sa.inspect(bind).get_indexes(table)}


def upgrade() -> None:
    conv_cols = _columns("conversations")
    if conv_cols is not None:
        if "archived" not in conv_cols:
            op.add_column(
                "conversations",
                sa.Column(
                    "archived",
                    sa.Boolean(),
                    nullable=False,
                    server_default=sa.false(),
                ),
            )
        if "archived_at" not in conv_cols:
            op.add_column(
                "conversations",
                sa.Column("archived_at", sa.DateTime(), nullable=True),
            )

    run_cols = _columns("agent_runs")
    if run_cols is not None and "message_id" not in run_cols:
        op.add_column(
            "agent_runs", sa.Column("message_id", sa.BigInteger(), nullable=True)
        )
        if "ix_agent_runs_message_id" not in _indexes("agent_runs"):
            op.create_index("ix_agent_runs_message_id", "agent_runs", ["message_id"])

    bind = op.get_bind()
    if not sa.inspect(bind).has_table("message_feedback"):
        op.create_table(
            "message_feedback",
            sa.Column(
                "id",
                sa.BigInteger().with_variant(sa.Integer(), "sqlite"),
                autoincrement=True,
                nullable=False,
            ),
            sa.Column("conversation_id", sa.BigInteger(), nullable=False),
            sa.Column("message_id", sa.BigInteger(), nullable=False),
            sa.Column("run_id", sa.BigInteger(), nullable=True),
            sa.Column("rating", sa.Integer(), nullable=False),
            sa.Column("reason", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(
            "ix_message_feedback_message_id",
            "message_feedback",
            ["message_id"],
            unique=True,
        )
        op.create_index(
            "ix_message_feedback_conversation_id",
            "message_feedback",
            ["conversation_id"],
        )


def downgrade() -> None:
    bind = op.get_bind()
    if sa.inspect(bind).has_table("message_feedback"):
        op.drop_index(
            "ix_message_feedback_conversation_id", table_name="message_feedback"
        )
        op.drop_index(
            "ix_message_feedback_message_id", table_name="message_feedback"
        )
        op.drop_table("message_feedback")
    run_cols = _columns("agent_runs")
    if run_cols is not None and "message_id" in run_cols:
        if "ix_agent_runs_message_id" in _indexes("agent_runs"):
            op.drop_index("ix_agent_runs_message_id", table_name="agent_runs")
        with op.batch_alter_table("agent_runs") as batch_op:
            batch_op.drop_column("message_id")
    conv_cols = _columns("conversations")
    if conv_cols is not None:
        with op.batch_alter_table("conversations") as batch_op:
            if "archived_at" in conv_cols:
                batch_op.drop_column("archived_at")
            if "archived" in conv_cols:
                batch_op.drop_column("archived")
