"""会话导出 API：全部/单个、Markdown/JSON、工具行过滤与附件头。"""

from __future__ import annotations

import json
from datetime import datetime

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.conversations import router
from app.db import get_db
from app.db.models import Base, Conversation, Message


def _client():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    conv = Conversation(
        title="导出测试",
        created_at=datetime(2026, 11, 20, 10, 0, 0),
        updated_at=datetime(2026, 11, 21, 11, 0, 0),
    )
    db.add(conv)
    db.commit()
    db.add_all(
        [
            Message(conversation_id=conv.id, role="user", content="问题一"),
            Message(
                conversation_id=conv.id,
                role="assistant",
                content="回答一",
                sources=json.dumps([{"source": "book.pdf", "page": 3}]),
            ),
            Message(conversation_id=conv.id, role="tool", content="{}"),
        ]
    )
    db.commit()
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app), db, conv.id


def test_export_all_conversations():
    client, db, conv_id = _client()
    resp = client.get("/conversations/export")
    assert resp.status_code == 200
    assert "attachment" in resp.headers["content-disposition"]
    payload = resp.json()
    assert payload["conversations"][0]["conversation"]["id"] == conv_id
    roles = [m["role"] for m in payload["conversations"][0]["messages"]]
    assert roles == ["user", "assistant"]
    db.close()


def test_export_single_markdown_and_json():
    client, db, conv_id = _client()
    md = client.get(f"/conversations/{conv_id}/export", params={"format": "md"})
    assert md.status_code == 200
    assert "attachment" in md.headers["content-disposition"]
    assert "# 导出测试" in md.text
    assert "回答一" in md.text
    assert "来源：book.pdf（第 3 页）" in md.text
    assert "tool" not in md.text

    data = client.get(
        f"/conversations/{conv_id}/export", params={"format": "json", "include_tool": 1}
    )
    assert data.status_code == 200
    payload = data.json()
    assert [m["role"] for m in payload["messages"]] == ["user", "assistant", "tool"]

    assert client.get("/conversations/999/export").status_code == 404
    assert (
        client.get(f"/conversations/{conv_id}/export", params={"format": "xml"}).status_code
        == 400
    )
    db.close()
