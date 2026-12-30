"""会话导出纯函数：载荷过滤 / Markdown 渲染 / 来源行。"""

from __future__ import annotations

import json
from datetime import datetime
from types import SimpleNamespace

from app import exporting


def _conv() -> SimpleNamespace:
    return SimpleNamespace(
        id=7,
        title="测试会话",
        project_dir="D:/work",
        created_at=datetime(2026, 11, 20, 10, 0, 0),
        updated_at=datetime(2026, 11, 21, 11, 30, 0),
    )


def _messages() -> list[dict]:
    return [
        {
            "id": 1,
            "role": "user",
            "content": "太傻天书讲了什么？",
            "sources": None,
            "tool_trace": None,
            "created_at": datetime(2026, 11, 20, 10, 1, 0),
        },
        {
            "id": 2,
            "role": "tool",
            "content": '{"tool": "kb"}',
            "sources": None,
            "tool_trace": json.dumps([{"tool": "kb_search", "duration_ms": 12}]),
            "created_at": datetime(2026, 11, 20, 10, 1, 1),
        },
        {
            "id": 3,
            "role": "assistant",
            "content": "核心观点是……",
            "sources": json.dumps([{"source": "太傻天书.pdf", "page": 12}]),
            "tool_trace": None,
            "created_at": datetime(2026, 11, 20, 10, 1, 5),
        },
    ]


def test_payload_filters_tool_by_default():
    payload = exporting.conversation_payload(_conv(), _messages())
    assert payload["conversation"]["id"] == 7
    roles = [m["role"] for m in payload["messages"]]
    assert roles == ["user", "assistant"]
    assert payload["messages"][1]["sources"][0]["page"] == 12

    with_tool = exporting.conversation_payload(_conv(), _messages(), include_tool=True)
    assert [m["role"] for m in with_tool["messages"]] == ["user", "tool", "assistant"]
    assert with_tool["messages"][1]["tool_trace"][0]["tool"] == "kb_search"


def test_markdown_contains_title_and_sources():
    payload = exporting.conversation_payload(_conv(), _messages())
    text = exporting.conversation_markdown(payload)
    assert text.startswith("# 测试会话")
    assert "## 用户" in text and "## 助手" in text
    assert "核心观点是" in text
    assert "来源：太傻天书.pdf（第 12 页）" in text
    assert "kb_search" not in text
