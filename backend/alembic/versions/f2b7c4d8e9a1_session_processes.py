"""session processes registry

Revision ID: f2b7c4d8e9a1
Revises: c1d5c3ff3b1f
Create Date: 2026-12-21

会话级进程登记（桌面本地终端 + 后端 bash_background）：统一记录命令、状态、
日志路径与待回传通知状态（session_processes）。启动先 create_all 再 upgrade，
全新库表已存在，这里按 has_table 守卫。
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = "f2b7c4d8e9a1"
down_revision: Union[str, Sequence[str], None] = "c1d5c3ff3b1f"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    if not sa.inspect(bind).has_table("session_processes"):
        op.create_table(
            "session_processes",
            sa.Column("id", sa.String(length=64), nullable=False),
            sa.Column(
                "conv_id",
                sa.BigInteger().with_variant(sa.Integer(), "sqlite"),
                nullable=False,
            ),
            sa.Column("kind", sa.String(length=16), nullable=False),
            sa.Column("origin", sa.String(length=16), nullable=False),
            sa.Column("command", sa.Text(), nullable=False),
            sa.Column("cwd", sa.String(length=1000), nullable=True),
            sa.Column("pid", sa.Integer(), nullable=True),
            sa.Column("status", sa.String(length=16), nullable=False),
            sa.Column("exit_code", sa.Integer(), nullable=True),
            sa.Column("reason", sa.String(length=32), nullable=True),
            sa.Column("error", sa.Text(), nullable=True),
            sa.Column("log_path", sa.String(length=1000), nullable=True),
            sa.Column(
                "output_bytes",
                sa.Integer(),
                nullable=False,
                server_default="0",
            ),
            sa.Column("owner_instance", sa.String(length=64), nullable=True),
            sa.Column("tab_id", sa.String(length=64), nullable=True),
            sa.Column("started_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.Column("finished_at", sa.DateTime(), nullable=True),
            sa.Column(
                "notify_status",
                sa.String(length=16),
                nullable=False,
                server_default="none",
            ),
            sa.Column("notified_at", sa.DateTime(), nullable=True),
            sa.Column("meta", sa.Text(), nullable=True),
            sa.ForeignKeyConstraint(
                ["conv_id"], ["conversations.id"], ondelete="CASCADE"
            ),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(
            "ix_session_processes_conv_id", "session_processes", ["conv_id"]
        )
        op.create_index(
            "ix_session_processes_status", "session_processes", ["status"]
        )
        op.create_index(
            "ix_session_processes_conv_status",
            "session_processes",
            ["conv_id", "status"],
        )
        op.create_index(
            "ix_session_processes_notify",
            "session_processes",
            ["notify_status", "conv_id"],
        )
        op.create_index(
            "ix_session_processes_kind_owner",
            "session_processes",
            ["kind", "owner_instance", "status"],
        )


def downgrade() -> None:
    bind = op.get_bind()
    if sa.inspect(bind).has_table("session_processes"):
        for name in (
            "ix_session_processes_kind_owner",
            "ix_session_processes_notify",
            "ix_session_processes_conv_status",
            "ix_session_processes_status",
            "ix_session_processes_conv_id",
        ):
            op.drop_index(name, table_name="session_processes")
        op.drop_table("session_processes")
