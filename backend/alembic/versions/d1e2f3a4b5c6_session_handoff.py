"""conversations: 会话交接字段（2026-11-26）

Revision ID: d1e2f3a4b5c6
Revises: c4d8e2f1a6b3
Create Date: 2026-11-26

会话交接层（docs/SESSION_HANDOFF_PLAN.md）：
- parent_conversation_id / handoff_kind 构成会话树（fork 与 task 共用）；
- status/brief/recap/depth/run_id 支撑异步交接与回传；
- 存量 fork 回填 parent/handoff_kind，前端统一按父子关系展示。

启动流程先 create_all 再 upgrade：全新库的列已由模型建出，
这里按 has_table/column 守卫逐列添加（同 c4d8e2f1a6b3）。
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "d1e2f3a4b5c6"
down_revision: Union[str, Sequence[str], None] = "c4d8e2f1a6b3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _columns(table: str) -> set[str]:
    bind = op.get_bind()
    if not sa.inspect(bind).has_table(table):
        return set()
    return {col["name"] for col in sa.inspect(bind).get_columns(table)}


_NEW_COLUMNS = [
    ("parent_conversation_id", sa.BigInteger(), True, None),
    ("handoff_kind", sa.String(16), True, None),
    ("handoff_status", sa.String(16), True, None),
    ("handoff_brief", sa.Text(), True, None),
    ("handoff_recap", sa.Text(), True, None),
    ("handoff_depth", sa.Integer(), False, "0"),
    ("handoff_call_id", sa.String(64), True, None),
    ("handoff_run_id", sa.BigInteger(), True, None),
    ("handoff_completed_at", sa.DateTime(), True, None),
    ("handoff_collected_at", sa.DateTime(), True, None),
]


def upgrade() -> None:
    existing = _columns("conversations")
    if not existing:
        return
    for name, type_, nullable, server_default in _NEW_COLUMNS:
        if name in existing:
            continue
        kwargs = {"nullable": nullable}
        if server_default is not None:
            kwargs["server_default"] = server_default
        op.add_column("conversations", sa.Column(name, type_, **kwargs))
    # 存量 fork 回填：统一按 parent_conversation_id 建树（不覆盖已有值）
    op.execute(
        sa.text(
            "UPDATE conversations SET parent_conversation_id = forked_from_conversation_id, "
            "handoff_kind = 'fork' "
            "WHERE forked_from_conversation_id IS NOT NULL "
            "AND parent_conversation_id IS NULL"
        )
    )


def downgrade() -> None:
    existing = _columns("conversations")
    for name, *_ in reversed(_NEW_COLUMNS):
        if name in existing:
            op.drop_column("conversations", name)
