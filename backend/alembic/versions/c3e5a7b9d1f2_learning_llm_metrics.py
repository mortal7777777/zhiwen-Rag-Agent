"""learning llm metrics

Revision ID: c3e5a7b9d1f2
Revises: a7c9d1e3f5b2
Create Date: 2026-12-29

P2-13：learning_records 增加 llm_ms / llm_tokens（学习调用耗时与 token 观测）。
全新库 create_all 已含列，这里按列存在性守卫幂等。
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = "c3e5a7b9d1f2"
down_revision: Union[str, Sequence[str], None] = "a7c9d1e3f5b2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _columns(table: str) -> set[str]:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table(table):
        return set()
    return {str(c.get("name")) for c in inspector.get_columns(table)}


def upgrade() -> None:
    cols = _columns("learning_records")
    if not cols:
        return
    if "llm_ms" not in cols:
        op.add_column("learning_records", sa.Column("llm_ms", sa.Integer(), nullable=True))
    if "llm_tokens" not in cols:
        op.add_column("learning_records", sa.Column("llm_tokens", sa.Integer(), nullable=True))


def downgrade() -> None:
    cols = _columns("learning_records")
    if "llm_tokens" in cols:
        op.drop_column("learning_records", "llm_tokens")
    if "llm_ms" in cols:
        op.drop_column("learning_records", "llm_ms")
