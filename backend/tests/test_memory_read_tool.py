"""memory_read 工具（V2 认知库重写）：id/path/query、分页、8000 上限与关闭说明。"""

from __future__ import annotations

from types import SimpleNamespace

from app.agent.tools import memory as memory_tool
from app.cognition.store import CognitionStore
from app.agent.utils import _TOOL_CONTENT_LIMITS


def _seed(tmp_path, monkeypatch, *, enabled=True, semantic=False):
    store = CognitionStore(tmp_path / "cognition")
    store.add_node(
        {
            "id": "fact-pref0001",
            "type": "fact",
            "title": "咖啡偏好",
            "content": "用户早上喜欢喝美式咖啡。",
            "scope": "global",
            "status": "active",
            "provenance": "self",
            "origin": "manual",
            "confidence": 0.9,
            "context": "早餐",
        }
    )
    monkeypatch.setattr(memory_tool, "get_store", lambda settings: store)
    settings = SimpleNamespace(
        cognition_enabled=enabled, cognition_semantic_fallback=semantic
    )
    tool = memory_tool.make_memory_read_tool(settings, rag=None)
    return tool, store


def test_memory_read_by_id_path_and_query(tmp_path, monkeypatch):
    tool, store = _seed(tmp_path, monkeypatch)
    by_id = tool.invoke({"id": "#fact-pref0001"})
    assert "美式咖啡" in by_id["content"]
    assert by_id["ids"] == ["fact-pref0001"]
    assert "历史信息" in by_id["content"]
    by_path = tool.invoke({"path": "user/facts.md"})
    assert "fact-pref0001" in by_path["ids"]
    query = tool.invoke({"query": "咖啡"})
    assert query["ids"] == ["fact-pref0001"]
    assert "关键词检索结果" in query["content"]
    # 未知节点仍返回可读说明
    missing = tool.invoke({"id": "fact-nope0000"})
    assert "未找到节点" in missing["content"]
    # 越界路径拒绝
    bad = tool.invoke({"path": "../secret.md"})
    assert bad["ids"] == []


def test_memory_read_8000_limit_offset_and_disabled(tmp_path, monkeypatch):
    tool, store = _seed(tmp_path, monkeypatch)
    page = store.root / "user" / "long_page.md"
    page.parent.mkdir(parents=True, exist_ok=True)
    page.write_text("# 长页面\n\n" + "长" * 10000, encoding="utf-8")
    first = tool.invoke({"path": "user/long_page.md"})
    assert len(first["content"]) <= memory_tool.MAX_CHARS
    assert first["truncated"] is True
    second = tool.invoke({"path": "user/long_page.md", "offset": len(first["content"]) - 30})
    assert second["content"] and second["content"] != first["content"]
    assert _TOOL_CONTENT_LIMITS["memory_read"] == 8000
    # 分页参数
    res = tool.invoke({"query": "咖啡", "limit": 1, "offset": 0})
    assert len(res["ids"]) == 1
    # 关闭认知库：不报错、返回说明
    off_tool = memory_tool.make_memory_read_tool(
        SimpleNamespace(cognition_enabled=False, cognition_semantic_fallback=False), rag=None
    )
    off = off_tool.invoke({"query": "咖啡"})
    assert "关闭" in off["content"]
    assert off["ids"] == []
    # 缺参数提示
    assert "请提供" in tool.invoke({})["content"]
