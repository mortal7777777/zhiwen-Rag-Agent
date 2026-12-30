"""document_meta: AI 元数据字段（2026-12-09）

Revision ID: e8a1c3d5f7b9
Revises: d1e2f3a4b5c6
Create Date: 2026-12-09

入库后由聊天模型生成文档简介/标签/分类建议。全部 nullable：
- 旧库升级后既有行 ai_status 为空 = 从未生成，可由「AI 补全」批量补；
- 启动流程先 create_all 再 upgrade，全新库的列已由模型建出，
  这里逐列检查存在性再 add（与 c4d8e2f1a6b3 同款守卫）。
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "e8a1c3d5f7b9"
down_revision: Union[str, Sequence[str], None] = "d1e2f3a4b5c6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLE = "document_meta"

_COLUMNS: tuple[tuple[str, sa.types.TypeEngine], ...] = (
    ("description", sa.Text()),
    ("auto_tags", sa.String(500)),
    ("ai_category", sa.String(100)),
    ("ai_status", sa.String(16)),
    ("ai_error", sa.String(500)),
    ("ai_model", sa.String(120)),
    ("ai_updated_at", sa.DateTime()),
)


def _columns(table: str) -> set[str] | None:
    """表存在时返回列名集合；表不存在返回 None（旧库收编测试只建了部分表）。"""
    bind = op.get_bind()
    if not sa.inspect(bind).has_table(table):
        return None
    return {col["name"] for col in sa.inspect(bind).get_columns(table)}


def upgrade() -> None:
    existing = _columns(_TABLE)
    if existing is None:
        return
    for name, column_type in _COLUMNS:
        if name not in existing:
            op.add_column(_TABLE, sa.Column(name, column_type, nullable=True))


def downgrade() -> None:
    existing = _columns(_TABLE)
    if existing is None:
        return
    for name, _ in reversed(_COLUMNS):
        if name in existing:
            op.drop_column(_TABLE, name)
