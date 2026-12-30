"""会话列表消息数口径：只统计用户/助手可见消息。

回归背景：list_conversations / search_conversations 之前直接
count(Message.id)，把 system（上下文注入）、tool 行与 assistant 的
{"__tool_calls__"...} 工具调用标记也算进去，左侧会话列表的消息数明显偏大。
口径必须与 list_messages 的展示过滤一致。
"""

from __future__ import annotations

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import models  # noqa: F401 - 注册全部表
from app.db import repository as repo
from app.db.database import Base


def _session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _seed_conversation(db, title: str, *, with_tool_round: bool = True):
    conv = repo.create_conversation(db, title=title)
    repo.add_message(db, conv.id, "user", "你好，帮我看看这个文件")
    repo.add_message(db, conv.id, "system", "当前时间：2026-12-15 10:00")
    if with_tool_round:
        repo.add_message(db, conv.id, "assistant", '{"__tool_calls__": [{"id": "1"}]}')
        repo.add_message(db, conv.id, "tool", '{"ok": true}')
        # 前导空白也应被 ltrim 后的 like 过滤掉
        repo.add_message(db, conv.id, "assistant", '  {"__tool_calls__": []}')
    repo.add_message(db, conv.id, "assistant", "好的，这是文件内容。")
    return conv


def test_list_conversations_counts_visible_messages_only():
    db = _session()
    conv = _seed_conversation(db, "带工具轮")
    empty = repo.create_conversation(db, title="空会话")

    items = {c["id"]: c for c in repo.list_conversations(db)}

    assert items[conv.id]["message_count"] == 2  # user + assistant 正文
    assert items[empty.id]["message_count"] == 0


def test_list_conversations_message_count_matches_list_messages():
    db = _session()
    conv = _seed_conversation(db, "口径一致")

    listed = {c["id"]: c for c in repo.list_conversations(db)}
    visible = repo.list_messages(db, conv.id, limit=500)

    assert listed[conv.id]["message_count"] == len(visible) == 2


def test_search_conversations_counts_visible_messages_only():
    db = _session()
    conv = _seed_conversation(db, "搜索会话")

    hits = repo.search_conversations(db, "你好")

    assert [h["id"] for h in hits] == [conv.id]
    assert hits[0]["message_count"] == 2
    assert hits[0]["match_count"] == 1
