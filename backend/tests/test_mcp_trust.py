"""权限模型 v2 · Phase 0 §5.5（C6）：MCP 默认 ask / mcp_trust 只读信任 / Playwright 挡板。"""

from __future__ import annotations

import queue
from types import SimpleNamespace

import pytest
from langchain_core.messages import ToolMessage

from app.agent.nodes import tools as tools_mod
from app.agent.nodes.tools import _tools_node
from app.agent.state import EventBus
from app import mcp_manager
from app.permission import mcp_trust

PW_ID = "pw"
PW_NAME = "Playwright"
CTX_ID = "ctx"
CTX_NAME = "Context7"


@pytest.fixture(autouse=True)
def _clean_mcp_trust(monkeypatch):
    store: dict = {}

    def _load():
        return mcp_trust._parse(store.get(mcp_trust.META_KEY))

    monkeypatch.setattr(mcp_trust, "_load_from_db", _load)
    monkeypatch.setattr(
        mcp_trust.repo, "set_meta", lambda db, key, value: store.__setitem__(key, value)
    )
    mcp_trust.reset_mcp_trust_cache()
    yield store
    mcp_trust.reset_mcp_trust_cache()


# ---------------- 只读分类 ----------------

def test_playwright_readonly_classification():
    eligible = {
        "browser_navigate",
        "browser_navigate_back",
        "browser_snapshot",
        "browser_console_messages",
        "browser_network_requests",
        "browser_wait_for",
    }
    for tool in eligible:
        assert mcp_trust.mcp_tool_readonly_eligible(PW_ID, PW_NAME, tool), tool
    never = [
        "browser_click",
        "browser_type",
        "browser_file_upload",
        "browser_evaluate",
        "browser_run_code_unsafe",
        "browser_run_code",
        "browser_fill_form",
        "browser_select_option",
        "browser_press_key",
        "browser_drag",
        "browser_hover",
        "browser_handle_dialog",
        "browser_tabs",
        "browser_take_screenshot",
        "browser_install",
    ]
    for tool in never:
        assert not mcp_trust.mcp_tool_readonly_eligible(PW_ID, PW_NAME, tool), tool


def test_context7_and_generic_classification():
    assert mcp_trust.mcp_tool_readonly_eligible(CTX_ID, CTX_NAME, "resolve-library-id")
    assert mcp_trust.mcp_tool_readonly_eligible(CTX_ID, CTX_NAME, "get-library-docs")
    assert not mcp_trust.mcp_tool_readonly_eligible(CTX_ID, CTX_NAME, "create_snippet")

    assert mcp_trust.mcp_tool_readonly_eligible("fs", "Generic", "list_files")
    assert mcp_trust.mcp_tool_readonly_eligible("fs", "Generic", "readFile")
    assert mcp_trust.mcp_tool_readonly_eligible("fs", "Generic", "search_docs")
    assert not mcp_trust.mcp_tool_readonly_eligible("fs", "Generic", "write_file")
    assert not mcp_trust.mcp_tool_readonly_eligible("fs", "Generic", "delete_file")
    assert not mcp_trust.mcp_tool_readonly_eligible("fs", "Generic", "execute_sql")
    assert not mcp_trust.mcp_tool_readonly_eligible("fs", "Generic", "create_issue")
    # 含糊/未知动词一律不进入信任候选
    assert not mcp_trust.mcp_tool_readonly_eligible("fs", "Generic", "something_new")


# ---------------- 信任清单读写 ----------------

def test_trust_filters_non_readonly_and_roundtrips(_clean_mcp_trust):
    with pytest.raises(ValueError):
        mcp_trust.trust_mcp_server_tools(None, PW_ID, ["browser_click"])
    with pytest.raises(ValueError):
        mcp_trust.trust_mcp_server_tools(None, "", ["browser_snapshot"])

    entry = mcp_trust.trust_mcp_server_tools(
        object(),
        PW_ID,
        ["browser_click", "browser_snapshot", "browser_navigate", "browser_snapshot"],
        server_name=PW_NAME,
    )
    assert entry["tools"] == ["browser_snapshot", "browser_navigate"]
    assert mcp_trust.is_mcp_tool_trusted(PW_ID, "browser_snapshot", PW_NAME) is True
    assert mcp_trust.is_mcp_tool_trusted(PW_ID, "browser_click", PW_NAME) is False
    assert mcp_trust.is_mcp_tool_trusted("other", "browser_snapshot") is False
    assert mcp_trust.META_KEY in _clean_mcp_trust

    # 缓存重建后从“DB”加载仍生效
    mcp_trust.reset_mcp_trust_cache()
    assert mcp_trust.is_mcp_tool_trusted(PW_ID, "browser_navigate", PW_NAME) is True
    listed = mcp_trust.list_mcp_trust()
    assert listed and listed[0]["server_id"] == PW_ID
    assert listed[0]["declined"] is False

    assert mcp_trust.revoke_mcp_trust(object(), PW_ID) is True
    assert mcp_trust.is_mcp_tool_trusted(PW_ID, "browser_navigate", PW_NAME) is False
    assert mcp_trust.revoke_mcp_trust(object(), PW_ID) is False


def test_decline_prevents_reprompt_and_trust_can_replace():
    mcp_trust.decline_mcp_trust(None, PW_ID, PW_NAME)
    entry = mcp_trust.get_mcp_trust_entry(PW_ID)
    assert entry and entry["declined"] is True
    assert mcp_trust.is_mcp_tool_trusted(PW_ID, "browser_snapshot", PW_NAME) is False
    # 已拒绝再次调用不会覆盖
    assert mcp_trust.decline_mcp_trust(None, PW_ID, PW_NAME) is True
    # 之后显式信任可覆盖拒绝状态
    mcp_trust.trust_mcp_server_tools(None, PW_ID, ["browser_snapshot"], server_name=PW_NAME)
    entry = mcp_trust.get_mcp_trust_entry(PW_ID)
    assert entry.get("declined") is not True
    assert mcp_trust.is_mcp_tool_trusted(PW_ID, "browser_snapshot", PW_NAME) is True


# ---------------- Playwright blocked-origins 挡板 ----------------

def test_playwright_blocked_origins_injected_and_ports_from_settings():
    settings = SimpleNamespace(
        opensearch_url="http://127.0.0.1:9201",
        searxng_base_url="http://localhost:8889",
        paddle_ocr_url="http://127.0.0.1:8091",
    )
    origins = mcp_manager.playwright_blocked_origins(settings)
    joined = ";".join(origins)
    for port in (8000, 9201, 8889, 8091):
        assert f"http://127.0.0.1:{port}" in joined
        assert f"http://localhost:{port}" in joined
    assert "8123" not in joined

    cfg = {
        "id": "playwright",
        "name": "Playwright",
        "command": "npx",
        "args": ["-y", "@playwright/mcp@latest", "--headless"],
    }
    args = mcp_manager.apply_playwright_guard(cfg)
    assert args[:3] == ["-y", "@playwright/mcp@latest", "--headless"]
    assert "--blocked-origins" in args
    idx = args.index("--blocked-origins")
    blocked = args[idx + 1]
    assert "http://127.0.0.1:8000" in blocked and "http://127.0.0.1:9200" in blocked
    # 已有 --blocked-origins（含 --x= 形式）被替换而不是重复追加
    cfg2 = {**cfg, "args": cfg["args"] + ["--blocked-origins", "http://example.com", "--blocked-origins=http://x"]}
    args2 = mcp_manager.apply_playwright_guard(cfg2)
    assert args2.count("--blocked-origins") == 1
    assert "example.com" not in args2
    # 非 Playwright 服务器原样返回
    other = {"id": "ctx", "name": "Context7", "command": "npx", "args": ["-y", "@upstash/context7-mcp"]}
    assert mcp_manager.apply_playwright_guard(other) == other["args"]


# ---------------- tools 节点：MCP 默认 ask / 信任后放行 / 交互类永远 ask ----------------

class _FakeInterrupt(Exception):
    def __init__(self, payload):
        super().__init__("interrupted")
        self.payload = payload


class _RecordingTool:
    def __init__(self, name):
        self.name = name
        self.calls: list[dict] = []

    def invoke(self, args):
        self.calls.append(dict(args))
        return {"summary": "已执行"}


def _settings(tmp_path, **overrides):
    base = dict(
        reasoning_summary_enabled=False,
        verify_auto_detect=False,
        verify_command="",
        tool_permission_mode="ask",
        permission_timeout=0,
        command_allowlist="",
        agent_max_iterations=12,
        agent_max_failures=3,
        task_mode_detect=True,
        agent_task_max_failures=6,
        agent_task_max_iterations=50,
        tool_workspace=str(tmp_path / "ws"),
        data_dir=tmp_path / "data",
        meta_dir=tmp_path / "meta",
    )
    base.update(overrides)
    (tmp_path / "ws").mkdir(exist_ok=True)
    (tmp_path / "data").mkdir(exist_ok=True)
    return SimpleNamespace(**base)


def _register_tools(monkeypatch):
    """注册 Playwright 服务器的一组工具元数据（模拟 MCPManager.configure 的产物）。"""
    reg = {}
    for tool in (
        "browser_navigate",
        "browser_snapshot",
        "browser_console_messages",
        "browser_network_requests",
        "browser_wait_for",
        "browser_click",
        "browser_evaluate",
    ):
        lc = f"mcp_{PW_NAME}_{tool}"
        reg[lc] = {"server_id": PW_ID, "server_name": PW_NAME, "tool": tool}
    monkeypatch.setattr(mcp_manager, "_MCP_TOOL_REGISTRY", reg)
    return list(reg)


def _make_env(tool_names, settings, *, plan_only=False, all_tools=None):
    registered = list(dict.fromkeys([*(all_tools or []), *tool_names]))
    by_name = {name: _RecordingTool(name) for name in registered}
    tool_calls = [
        {"name": name, "id": f"c{i}", "args": {"url": "https://example.com"}}
        for i, name in enumerate(tool_names, 1)
    ]
    bus = EventBus(queue.Queue())
    state = {
        "runtime": {"conv_id": None},
        "messages": [],
        "pending_tool_calls": tool_calls,
        "tool_trace": [],
        "sources": [],
        "tool_calls_used": 0,
        "forced_final": False,
        "last_call_warned": False,
        "todos": [],
        "plan_map": [],
        "plan_steps": [],
        "plan_done_count": 0,
        "plan_push_count": 0,
        "plan_only": plan_only,
    }
    deps = SimpleNamespace(
        service=SimpleNamespace(settings=settings),
        bus=bus,
        db=None,
        stop_event=None,
        tools=list(by_name.values()),
        title_holder=[],
        title_thread=None,
    )
    return state, SimpleNamespace(context=deps), by_name, bus


def _interrupt_spy(monkeypatch, resume=None):
    seen: list[dict] = []

    def fake(payload):
        seen.append(payload)
        if len(seen) == 1:
            raise _FakeInterrupt(payload)
        return dict(resume or {})

    monkeypatch.setattr(tools_mod, "interrupt", fake)
    return seen


def test_untrusted_readonly_mcp_asks_and_offers_trust_card(tmp_path, monkeypatch):
    all_tools = _register_tools(monkeypatch)
    settings = _settings(tmp_path, tool_permission_mode="allow")
    state, runtime, tools, _ = _make_env(
        ["mcp_Playwright_browser_snapshot"], settings, all_tools=all_tools
    )
    seen = _interrupt_spy(monkeypatch, {"decisions": {"c1": {"approve": False}}})
    with pytest.raises(_FakeInterrupt):
        _tools_node(state, runtime)
    payload = seen[0]
    op = payload["ops"][0]
    assert op["policy_source"] == "mcp_untrusted"
    assert op["rememberable"] is False
    assert op["risk"] == ""
    # 首次调用：配置卡列出只读工具（不含 click/evaluate）
    assert len(payload["mcp_trust"]) == 1
    req = payload["mcp_trust"][0]
    assert req["server_id"] == PW_ID
    assert "browser_snapshot" in req["tools"]
    assert "browser_navigate" in req["tools"]
    assert "browser_click" not in req["tools"]
    assert "browser_evaluate" not in req["tools"]
    assert tools["mcp_Playwright_browser_snapshot"].calls == []


def test_grant_trust_persists_and_subsequent_readonly_call_auto(tmp_path, monkeypatch):
    _register_tools(monkeypatch)
    # C2：readonly 下未受信任 MCP 直接拒绝（不弹卡）；首次信任在 manual 模式下完成
    settings = _settings(tmp_path, tool_permission_mode="manual")
    state, runtime, tools, _ = _make_env(["mcp_Playwright_browser_snapshot"], settings)
    seen = _interrupt_spy(
        monkeypatch,
        {
            "decisions": {"c1": {"approve": True}},
            "mcp_trust": {PW_ID: True},
        },
    )
    with pytest.raises(_FakeInterrupt):
        _tools_node(state, runtime)
    out = pathlib_interrupt_run(state, runtime, _tools_node, _FakeInterrupt)
    assert len(seen) == 2
    assert len(tools["mcp_Playwright_browser_snapshot"].calls) == 1
    assert mcp_trust.is_mcp_tool_trusted(PW_ID, "browser_snapshot", PW_NAME) is True
    # 返回结果仍是正常 ToolMessage
    rows = [m for m in out["messages"] if isinstance(m, ToolMessage)]
    assert len(rows) == 1

    # 之后的只读调用：任何模式都直接放行，不再挂起/不再弹信任卡
    for mode in ("ask", "readonly", "acceptedits", "allow"):
        settings2 = _settings(tmp_path, tool_permission_mode=mode)
        state2, runtime2, tools2, _ = _make_env(
            ["mcp_Playwright_browser_snapshot"], settings2
        )

        def _boom(payload):
            raise AssertionError("已信任只读工具不应再挂起")

        monkeypatch.setattr(tools_mod, "interrupt", _boom)
        _tools_node(state2, runtime2)
        assert len(tools2["mcp_Playwright_browser_snapshot"].calls) == 1

    # C2：readonly 下未受信任 MCP 直接拒绝（不进审批卡）
    mcp_trust.revoke_mcp_trust(None, PW_ID)
    settings3 = _settings(tmp_path, tool_permission_mode="readonly")
    state3, runtime3, tools3, _ = _make_env(
        ["mcp_Playwright_browser_snapshot"], settings3
    )
    out3 = _tools_node(state3, runtime3)
    assert tools3["mcp_Playwright_browser_snapshot"].calls == []
    rows3 = [m for m in out3["messages"] if isinstance(m, ToolMessage)]
    assert rows3 and "只读模式" in str(rows3[0].content)


def test_interactive_mcp_always_asks_even_trusted_or_allow(tmp_path, monkeypatch):
    _register_tools(monkeypatch)
    mcp_trust.trust_mcp_server_tools(None, PW_ID, ["browser_snapshot"], server_name=PW_NAME)
    settings = _settings(tmp_path, tool_permission_mode="allow")
    state, runtime, tools, _ = _make_env(["mcp_Playwright_browser_click"], settings)
    seen = _interrupt_spy(monkeypatch, {"decisions": {"c1": {"approve": False}}})
    with pytest.raises(_FakeInterrupt):
        _tools_node(state, runtime)
    payload = seen[0]
    op = payload["ops"][0]
    assert op["policy_source"] == "mcp_interactive"
    assert op["risk"] == "high"
    assert "永远" in op["risk_reason"] or "任何" in op["risk_reason"]
    # 服务器已有信任条目：不再重复弹配置卡
    assert "mcp_trust" not in payload
    assert tools["mcp_Playwright_browser_click"].calls == []


def test_decline_records_declined_and_no_reprompt(tmp_path, monkeypatch):
    _register_tools(monkeypatch)
    settings = _settings(tmp_path, tool_permission_mode="ask")
    state, runtime, tools, _ = _make_env(["mcp_Playwright_browser_snapshot"], settings)
    seen = _interrupt_spy(
        monkeypatch,
        {"decisions": {"c1": {"approve": False}}, "mcp_trust": {PW_ID: False}},
    )
    with pytest.raises(_FakeInterrupt):
        _tools_node(state, runtime)
    pathlib_interrupt_run(state, runtime, _tools_node, _FakeInterrupt)
    entry = mcp_trust.get_mcp_trust_entry(PW_ID)
    assert entry and entry["declined"] is True
    assert mcp_trust.is_mcp_tool_trusted(PW_ID, "browser_snapshot", PW_NAME) is False

    # 再次调用：仍然 ask（默认不信任），但不再弹配置卡
    state2, runtime2, _, _ = _make_env(["mcp_Playwright_browser_snapshot"], settings)
    seen.clear()
    with pytest.raises(_FakeInterrupt):
        _tools_node(state2, runtime2)
    assert "mcp_trust" not in seen[0]
    assert see_first_op(seen)["policy_source"] == "mcp_untrusted"


def see_first_op(seen):
    return seen[0]["ops"][0]


def pathlib_interrupt_run(state, runtime, node_fn, interrupt_exc):
    """模拟 LangGraph 原生挂起恢复：node 重跑一次，interrupt 这次返回 resume 值。"""
    try:
        return node_fn(state, runtime)
    except interrupt_exc:
        raise AssertionError("预期第二次运行不再挂起（interrupt 应返回 resume 值）")


def test_plan_only_blocks_untrusted_and_allows_trusted_readonly(tmp_path, monkeypatch):
    _register_tools(monkeypatch)
    settings = _settings(tmp_path, tool_permission_mode="ask")

    # 未信任只读工具：计划模式直接拦截（不挂起）
    state, runtime, tools, _ = _make_env(
        ["mcp_Playwright_browser_snapshot"], settings, plan_only=True
    )
    monkeypatch.setattr(tools_mod, "interrupt", lambda payload: (_ for _ in ()).throw(AssertionError("不应挂起")))
    out = _tools_node(state, runtime)
    assert tools["mcp_Playwright_browser_snapshot"].calls == []
    rows = [m for m in out["messages"] if isinstance(m, ToolMessage)]
    assert rows and "plan_only" in str(rows[0].content)

    # 已信任只读工具：计划模式放行（net_read）
    mcp_trust.trust_mcp_server_tools(None, PW_ID, ["browser_snapshot"], server_name=PW_NAME)
    state2, runtime2, tools2, _ = _make_env(
        ["mcp_Playwright_browser_snapshot"], settings, plan_only=True
    )
    _tools_node(state2, runtime2)
    assert len(tools2["mcp_Playwright_browser_snapshot"].calls) == 1

    # 交互类：计划模式始终拦截
    state3, runtime3, tools3, _ = _make_env(
        ["mcp_Playwright_browser_click"], settings, plan_only=True
    )
    out3 = _tools_node(state3, runtime3)
    assert tools3["mcp_Playwright_browser_click"].calls == []
    rows3 = [m for m in out3["messages"] if isinstance(m, ToolMessage)]
    assert rows3 and "plan_only" in str(rows3[0].content)


# ---------------- 子代理闸门 ----------------

def test_subagent_gate_denies_untrusted_and_allows_trusted_readonly(tmp_path, monkeypatch):
    from app.agent.nodes.subagent import _subagent_sensitive_gate

    _register_tools(monkeypatch)
    settings = _settings(tmp_path, tool_permission_mode="allow")
    service = SimpleNamespace(settings=settings)
    invoked = []
    invoke = lambda tool, args: invoked.append((tool, args)) or {"summary": "ok"}

    out = _subagent_sensitive_gate(
        service,
        "mcp_Playwright_browser_snapshot",
        {"url": "https://example.com"},
        invoke,
        object(),
        None,
        {"conv_id": 1},
    )
    assert out["permission"] == "subagent_denied"
    assert invoked == []

    out2 = _subagent_sensitive_gate(
        service,
        "mcp_Playwright_browser_click",
        {},
        invoke,
        object(),
        None,
        {"conv_id": 1},
    )
    assert out2["permission"] == "subagent_denied"

    mcp_trust.trust_mcp_server_tools(None, PW_ID, ["browser_snapshot"], server_name=PW_NAME)
    res = _subagent_sensitive_gate(
        service,
        "mcp_Playwright_browser_snapshot",
        {"url": "https://example.com"},
        invoke,
        object(),
        None,
        {"conv_id": 1},
    )
    assert res == {"summary": "ok"}
    assert len(invoked) == 1


# ---------------- API /api/mcp/trust ----------------

def test_mcp_trust_api_endpoints():
    from fastapi import HTTPException

    from app.api import advanced as adv_api
    from app.api_auth import get_active_token
    from app import mcp_manager as mm

    req = SimpleNamespace(
        client=SimpleNamespace(host="127.0.0.1"),
        headers={"Authorization": f"Bearer {get_active_token()}"},
    )
    old = dict(mm._MCP_TOOL_REGISTRY)
    try:
        mm._MCP_TOOL_REGISTRY.clear()
        mm._MCP_TOOL_REGISTRY.update(
            {
                "mcp_Playwright_browser_snapshot": {
                    "server_id": PW_ID,
                    "server_name": PW_NAME,
                    "tool": "browser_snapshot",
                },
                "mcp_Playwright_browser_click": {
                    "server_id": PW_ID,
                    "server_name": PW_NAME,
                    "tool": "browser_click",
                },
            }
        )
        out = adv_api.trust_mcp_endpoint(
            {"server_id": PW_ID, "server_name": PW_NAME}, request=req, db=None
        )
        assert out["ok"] is True and out["tools"] == ["browser_snapshot"]
        listed = adv_api.list_mcp_trust_endpoint()
        assert any(item["server_id"] == PW_ID for item in listed["items"])

        with pytest.raises(HTTPException) as exc:
            adv_api.trust_mcp_endpoint(
                {"server_id": PW_ID, "tools": ["browser_click"]}, request=req, db=None
            )
        assert exc.value.status_code == 400

        out = adv_api.revoke_mcp_trust_endpoint(request=req, server_id=PW_ID, db=None)
        assert out["removed"] is True
        assert adv_api.list_mcp_trust_endpoint()["items"] == []

        # 无令牌/错误令牌直调 → 401
        bad = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"), headers={})
        with pytest.raises(HTTPException) as exc:
            adv_api.trust_mcp_endpoint(
                {"server_id": PW_ID, "tools": ["browser_snapshot"]}, request=bad, db=None
            )
        assert exc.value.status_code == 401
    finally:
        mm._MCP_TOOL_REGISTRY.clear()
        mm._MCP_TOOL_REGISTRY.update(old)
