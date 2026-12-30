"""MCP「模型提示」：只汇总已启用服务器的 hint，拼成 D 块注入文本。"""

from __future__ import annotations

from app import runtime_config
from app.agent.langgraph_agent import LangGraphAgentService
from app.config import Settings


class _Dummy:
    settings = Settings()

    @staticmethod
    def _load_mcp_servers(db):
        return [
            {
                "id": "pw",
                "name": "playwright",
                "enabled": True,
                "hint": "ref 会失效，失败先重新快照",
            },
            {"id": "off", "name": "停用", "enabled": False, "hint": "不应出现"},
            {"id": "empty", "name": "空", "enabled": True, "hint": "   "},
        ]


def test_mcp_hints_only_enabled(monkeypatch):
    monkeypatch.setattr(runtime_config, "_overrides", {})
    text = LangGraphAgentService.mcp_hints(_Dummy(), object())
    assert "[MCP: playwright]" in text
    assert "ref 会失效" in text
    assert "不应出现" not in text


def test_mcp_hints_respects_global_switch(monkeypatch):
    monkeypatch.setattr(runtime_config, "_overrides", {"mcp_enabled": False})
    assert LangGraphAgentService.mcp_hints(_Dummy(), object()) == ""


def test_mcp_hints_without_db():
    assert LangGraphAgentService.mcp_hints(_Dummy(), None) == ""
