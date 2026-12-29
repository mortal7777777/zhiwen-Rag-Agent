"""learning loop v2 tables

Revision ID: a7c9d1e3f5b2
Revises: f2b7c4d8e9a1
Create Date: 2026-12-25

认知库与学习闭环 V2 的新增数据表（learning_records / learning_actions /
conversation_learning_state / practice_events）。旧 memories 表本轮冻结只读
不删除（N8）。全新库 create_all 已建表，这里按 has_table 守卫。
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = "a7c9d1e3f5b2"
down_revision: Union[str, Sequence[str], None] = "f2b7c4d8e9a1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_BIGINT_PK = sa.BigInteger().with_variant(sa.Integer(), "sqlite")


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("learning_records"):
        op.create_table(
            "learning_records",
            sa.Column("id", _BIGINT_PK, primary_key=True, autoincrement=True),
            sa.Column("conversation_id", sa.BigInteger(), nullable=False),
            sa.Column("message_id", sa.BigInteger(), nullable=True),
            sa.Column("feedback_id", sa.BigInteger(), nullable=True),
            sa.Column("trigger", sa.String(length=24), nullable=False, server_default="feedback"),
            sa.Column("status", sa.String(length=16), nullable=False, server_default="pending"),
            sa.Column("idem_key", sa.String(length=64), nullable=True, unique=True),
            sa.Column("input_payload", sa.Text(), nullable=True),
            sa.Column("question", sa.String(length=1000), nullable=True),
            sa.Column("answer", sa.Text(), nullable=True),
            sa.Column("summary", sa.Text(), nullable=True),
            sa.Column("skip_reason", sa.Text(), nullable=True),
            sa.Column("rating", sa.Integer(), nullable=True),
            sa.Column("reason", sa.String(length=500), nullable=True),
            sa.Column("epoch", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("last_error", sa.String(length=500), nullable=True),
            sa.Column("cooldown_until", sa.DateTime(), nullable=True),
            sa.Column("practice_event_ids", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.Column("finished_at", sa.DateTime(), nullable=True),
        )
        op.create_index("ix_learning_records_conversation_id", "learning_records", ["conversation_id"])
        op.create_index("ix_learning_records_message_id", "learning_records", ["message_id"])
        op.create_index("ix_learning_records_status", "learning_records", ["status"])
        op.create_index("ix_learning_records_created_at", "learning_records", ["created_at"])
        op.create_index("ix_learning_records_conv_status", "learning_records", ["conversation_id", "status"])
        op.create_index("ix_learning_records_conv_message", "learning_records", ["conversation_id", "message_id"])
    if not inspector.has_table("learning_actions"):
        op.create_table(
            "learning_actions",
            sa.Column("id", _BIGINT_PK, primary_key=True, autoincrement=True),
            sa.Column("record_id", sa.BigInteger(), nullable=True),
            sa.Column("trigger", sa.String(length=16), nullable=False, server_default="learning"),
            sa.Column("conversation_id", sa.BigInteger(), nullable=True),
            sa.Column("action_type", sa.String(length=32), nullable=False),
            sa.Column("status", sa.String(length=16), nullable=False, server_default="proposed"),
            sa.Column("target_id", sa.String(length=100), nullable=True),
            sa.Column("payload_after", sa.Text(), nullable=True),
            sa.Column("before_snapshot", sa.Text(), nullable=True),
            sa.Column("error", sa.String(length=500), nullable=True),
            sa.Column("reason", sa.String(length=500), nullable=True),
            sa.Column("orphaned_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("applied_at", sa.DateTime(), nullable=True),
            sa.Column("reverted_at", sa.DateTime(), nullable=True),
        )
        op.create_index("ix_learning_actions_record_id", "learning_actions", ["record_id"])
        op.create_index("ix_learning_actions_conversation_id", "learning_actions", ["conversation_id"])
        op.create_index("ix_learning_actions_status", "learning_actions", ["status"])
        op.create_index("ix_learning_actions_target_id", "learning_actions", ["target_id"])
        op.create_index("ix_learning_actions_created_at", "learning_actions", ["created_at"])
        op.create_index("ix_learning_actions_record", "learning_actions", ["record_id"])
    if not inspector.has_table("conversation_learning_state"):
        op.create_table(
            "conversation_learning_state",
            sa.Column("conversation_id", sa.BigInteger(), primary_key=True, autoincrement=False),
            sa.Column("last_message_id", sa.BigInteger(), nullable=True),
            sa.Column("last_activity_at", sa.DateTime(), nullable=True),
            sa.Column("last_reviewed_message_id", sa.BigInteger(), nullable=False, server_default="0"),
            sa.Column("last_reviewed_at", sa.DateTime(), nullable=True),
            sa.Column("last_learned_at", sa.DateTime(), nullable=True),
            sa.Column("last_failure_at", sa.DateTime(), nullable=True),
            sa.Column("failure_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
        )
    if not inspector.has_table("practice_events"):
        op.create_table(
            "practice_events",
            sa.Column("id", _BIGINT_PK, primary_key=True, autoincrement=True),
            sa.Column("conversation_id", sa.BigInteger(), nullable=True),
            sa.Column("run_id", sa.BigInteger(), nullable=True, unique=True),
            sa.Column("ts", sa.DateTime(), nullable=False),
            sa.Column("task_class", sa.String(length=64), nullable=False, server_default=""),
            sa.Column("scope", sa.String(length=120), nullable=False, server_default="global"),
            sa.Column("outcome", sa.String(length=16), nullable=False, server_default="ok"),
            sa.Column("failure_kind", sa.String(length=16), nullable=False, server_default="none"),
            sa.Column("signals", sa.Text(), nullable=True),
            sa.Column("injected_ids", sa.Text(), nullable=True),
            sa.Column("read_ids", sa.Text(), nullable=True),
            sa.Column("applied_ids", sa.Text(), nullable=True),
            sa.Column("ref_ids", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
        )
        op.create_index("ix_practice_events_conversation_id", "practice_events", ["conversation_id"])
        op.create_index("ix_practice_events_ts", "practice_events", ["ts"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    for table in (
        "practice_events",
        "conversation_learning_state",
        "learning_actions",
        "learning_records",
    ):
        if inspector.has_table(table):
            op.drop_table(table)
