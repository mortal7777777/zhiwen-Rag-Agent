"""MCP 工具 schema 缓存与降级单测：连接失败不丢工具、定义字节稳定。

核心不变量：断连时用缓存 schema 生成的工具定义，其前缀哈希必须与
连通时完全一致——否则工具数组变化会让 provider 前缀缓存整段失效。
"""

from __future__ import annotations

import json
import time

from app.agent.utils import _tools_prefix_hash
from app.mcp_manager import (
    MCPManager,
    MCPServerSession,
    _server_signature,
    _tool_name,
    make_mcp_tool,
)

CFG = {
    "id": "demo",
    "name": "演示服务",
    "type": "stdio",
    "command": "noop",
    "args": ["--x"],
    "enabled": True,
}
SCHEMA = [
    {
        "name": "browser_navigate",
        "description": "打开网页",
        "inputSchema": {
            "type": "object",
            "properties": {"url": {"type": "string", "description": "地址"}},
            "required": ["url"],
        },
    },
    {
        "name": "browser_snapshot",
        "description": "页面快照",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def _build_tools(session: MCPServerSession, tools: list[dict]):
    return [
        make_mcp_tool(session, session.config, t["name"], t["description"], t["inputSchema"])
        for t in tools
    ]


def test_schema_cache_roundtrip(tmp_path):
    live = MCPServerSession(CFG, cache_dir=tmp_path)
    live.tools = SCHEMA
    live._save_cached_tools()

    path = tmp_path / "demo.json"
    assert path.exists()
    assert json.loads(path.read_text(encoding="utf-8"))["tools"] == SCHEMA

    reborn = MCPServerSession(CFG, cache_dir=tmp_path)
    assert reborn.cached_tools == SCHEMA
    assert reborn.connected is False


def test_cached_tools_keep_prefix_hash_identical(tmp_path):
    """断连（用缓存 schema）与连通（用实时 schema）的工具定义哈希必须一致。"""
    live = MCPServerSession(CFG, cache_dir=tmp_path)
    live.tools = SCHEMA
    live.connected = True
    live._save_cached_tools()
    hash_live = _tools_prefix_hash(_build_tools(live, live.tools))

    dead = MCPServerSession(CFG, cache_dir=tmp_path)  # 读缓存，未连接
    assert dead.connected is False
    hash_cached = _tools_prefix_hash(_build_tools(dead, dead.available_tools()))

    assert hash_live == hash_cached


def test_disconnected_tool_call_returns_error(tmp_path):
    dead = MCPServerSession(CFG, cache_dir=tmp_path)
    dead.cached_tools = SCHEMA
    tool = _build_tools(dead, dead.available_tools())[0]
    result = tool.invoke({"url": "https://example.com"})
    assert "未连接" in result["error"]
    assert "暂不可用" in result["summary"]


def test_configure_uses_cache_without_blocking(tmp_path, monkeypatch):
    """连接不阻塞：configure 立即返回缓存工具，连接交给后台。"""
    live = MCPServerSession(CFG, cache_dir=tmp_path)
    live.tools = SCHEMA
    live._save_cached_tools()

    spawned: list[str] = []
    monkeypatch.setattr(
        MCPServerSession,
        "start_background",
        lambda self, timeout=120.0: spawned.append(self.id) or True,
    )

    mgr = MCPManager(cache_dir=tmp_path)
    t0 = time.time()
    tools = mgr.configure([CFG])
    assert time.time() - t0 < 1.0  # 不等待连接
    assert spawned == ["demo"]
    assert [t.name for t in tools] == ["mcp_demo_browser_navigate", "mcp_demo_browser_snapshot"]

    # 冷却期内不重复触发连接
    mgr._servers["demo"]._last_attempt = time.time()
    assert mgr._servers["demo"].should_connect() is False
    mgr.configure([CFG])
    assert spawned == ["demo"]


def test_configure_rebuilds_on_config_change(tmp_path, monkeypatch):
    """同 id 但命令/参数变了 → 重建会话（旧连接不再复用）。"""
    monkeypatch.setattr(
        MCPServerSession,
        "start_background",
        lambda self, timeout=120.0: True,
    )
    mgr = MCPManager(cache_dir=tmp_path)
    mgr.configure([CFG])
    first = mgr._servers["demo"]

    changed = dict(CFG, args=["--y"])
    assert _server_signature(changed) != _server_signature(CFG)
    mgr.configure([changed])
    second = mgr._servers["demo"]
    assert second is not first
    assert second.config["args"] == ["--y"]


def test_disabled_server_has_no_tools(tmp_path, monkeypatch):
    monkeypatch.setattr(
        MCPServerSession, "start_background", lambda self, timeout=120.0: True
    )
    mgr = MCPManager(cache_dir=tmp_path)
    assert mgr.configure([dict(CFG, enabled=False)]) == []


def test_server_signature_covers_env_and_headers():
    """env/headers 参与签名：改了 env（如换 Key）必须重建会话。"""
    base = dict(CFG)
    with_env = dict(CFG, env={"FIRECRAWL_API_KEY": "fc-1"})
    assert _server_signature(base) != _server_signature(with_env)

    # 字典顺序无关（sort_keys）
    a = dict(CFG, env={"A": "1", "B": "2"})
    b = dict(CFG, env={"B": "2", "A": "1"})
    assert _server_signature(a) == _server_signature(b)

    h1 = dict(CFG, type="http", url="https://x/mcp", headers={"Authorization": "Bearer t1"})
    h2 = dict(CFG, type="http", url="https://x/mcp", headers={"Authorization": "Bearer t2"})
    assert _server_signature(h1) != _server_signature(h2)


def test_manager_status_reports_sessions():
    """status() 输出连接/缓存/工具信息，供设置页展示（不触发连接）。"""
    mgr = MCPManager(cache_dir=None)
    live = MCPServerSession(dict(CFG), cache_dir=None)
    live.tools = [{"name": "a"}, {"name": "b"}]
    live.connected = True
    mgr._servers["demo"] = live

    st = mgr.status()
    assert st["demo"]["connected"] is True
    assert st["demo"]["cached"] is False
    assert st["demo"]["tool_count"] == 2
    assert st["demo"]["tools"] == ["a", "b"]

    dead = MCPServerSession(dict(CFG, id="demo2", name="缓存件"), cache_dir=None)
    dead.cached_tools = [{"name": "c"}]
    mgr._servers["demo2"] = dead

    st = mgr.status()
    assert st["demo2"]["connected"] is False
    assert st["demo2"]["cached"] is True
    assert st["demo2"]["tool_count"] == 1


def test_tool_names_carry_server_prefix_and_dedupe(tmp_path, monkeypatch):
    """跨服务器同名工具不能互相覆盖：前缀取自服务器名，冲突再按顺序加后缀。"""
    monkeypatch.setattr(
        MCPServerSession, "start_background", lambda self, timeout=120.0: True
    )
    cfg_a = dict(CFG, id="a", name="GitHub")
    cfg_b = dict(CFG, id="b", name="GitHub")  # 同名服务器：sanitize 后仍会撞
    for cfg in (cfg_a, cfg_b):
        cached = MCPServerSession(cfg, cache_dir=tmp_path)
        cached.tools = SCHEMA
        cached._save_cached_tools()

    mgr = MCPManager(cache_dir=tmp_path)
    names = [t.name for t in mgr.configure([cfg_a, cfg_b])]
    assert names == [
        "mcp_GitHub_browser_navigate",
        "mcp_GitHub_browser_snapshot",
        "mcp_GitHub_browser_navigate_2",
        "mcp_GitHub_browser_snapshot_2",
    ]


def test_server_slug_prefers_ascii_brand_then_id():
    cfg = dict(CFG, id="demo", name="Firecrawl 抓取")
    assert _tool_name(cfg, "scrape") == "mcp_Firecrawl_scrape"
    # 纯中文名 → 回退 id，仍能生成合法工具名
    assert _tool_name(dict(CFG, id="demo", name="演示服务"), "scrape") == "mcp_demo_scrape"


def test_mcp_tool_surfaces_is_error_as_error():
    """服务端 isError=true 时必须走错误分支（不进工具缓存、状态标红）。"""

    class _FakeServer:
        name = "演示"

        def __init__(self, is_error: bool) -> None:
            self.connected = True
            self._is_error = is_error

        def call_tool(self, name, arguments):
            return "服务端报错", self._is_error

    cfg = {"id": "demo", "name": "演示"}
    failed = make_mcp_tool(_FakeServer(True), cfg, "demo_tool", "", None)
    result = failed.invoke({})
    assert result["summary"].endswith("调用失败")
    assert "服务端报错" in result["error"]

    ok = make_mcp_tool(_FakeServer(False), cfg, "demo_tool", "", None)
    result = ok.invoke({})
    assert "error" not in result
    assert result["output"] == "服务端报错"


def test_mcp_tool_returns_raw_output_with_tiered_limit():
    """工具层不再硬截 1500：返回原文 + `_output_limit`，由节点统一截断/落盘。"""

    class _LongServer:
        name = "演示"
        connected = True

        def call_tool(self, name, arguments):
            return "长" * 6000, False

    raw = make_mcp_tool(_LongServer(), CFG, "web_search", "", None)
    result = raw.invoke({})
    assert len(result["output"]) == 6000
    assert result["_output_limit"] == 4500  # 检索类分级

    snap = make_mcp_tool(_LongServer(), CFG, "browser_snapshot", "", None)
    assert snap.invoke({})["_output_limit"] == 3500

    plain = make_mcp_tool(_LongServer(), CFG, "demo_tool", "", None)
    assert plain.invoke({})["_output_limit"] == 2500

    # 全局上限来自设置（由 MCPManager.configure(output_limit=...) 传入）
    higher = make_mcp_tool(
        _LongServer(), CFG, "demo_tool", "", None, default_output_limit=6000
    )
    assert higher.invoke({})["_output_limit"] == 6000

    # 单服务器 max_output_chars 覆盖优先于工具分级
    override_cfg = dict(CFG, max_output_chars=1200)
    override = make_mcp_tool(_LongServer(), override_cfg, "web_search", "", None)
    assert override.invoke({})["_output_limit"] == 1200


def test_manager_configure_passes_output_limit(tmp_path, monkeypatch):
    """MCPManager.configure 把全局上限传给工具（设置页 mcp_output_max_chars）。"""
    monkeypatch.setattr(
        MCPServerSession, "start_background", lambda self, timeout=120.0: True
    )
    cached = MCPServerSession(CFG, cache_dir=tmp_path)
    cached.tools = SCHEMA
    cached._save_cached_tools()
    mgr = MCPManager(cache_dir=tmp_path)
    tools = mgr.configure([CFG], output_limit=6000)
    session = mgr._servers["demo"]
    session.connected = True
    monkeypatch.setattr(session, "call_tool", lambda name, args: ("短输出", False))
    result = tools[0].invoke({"url": "https://example.com"})
    assert result["output"] == "短输出"
    assert result["_output_limit"] == 6000


def test_manager_warm_starts_disconnected_only(tmp_path, monkeypatch):
    """warm()：只对未连接的服务器发起后台连接（面板「启动」按钮）。"""
    spawned: list[str] = []
    monkeypatch.setattr(
        MCPServerSession,
        "start_background",
        lambda self, timeout=120.0: spawned.append(self.id) or True,
    )
    mgr = MCPManager(cache_dir=tmp_path)
    mgr.configure([CFG, dict(CFG, id="b", name="B")])
    spawned.clear()  # configure 阶段的连接不算

    mgr._servers["demo"].connected = True
    started = mgr.warm()
    assert started == ["b"]
    assert spawned == ["b"]

    # ids 过滤 + 已连接跳过
    assert mgr.warm(["demo"]) == []

    # 指定未连接项：正常触发
    mgr._servers["demo"].connected = False
    assert mgr.warm(["demo"]) == ["demo"]


